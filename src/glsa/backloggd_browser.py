"""Backloggd browser automation for adding games to wishlist.

Uses Playwright with a persistent browser context so the user only
needs to log in once.
"""

import asyncio
import logging
from pathlib import Path

from bs4 import BeautifulSoup
from playwright.async_api import BrowserContext, Page, async_playwright
from rapidfuzz import fuzz

from .backloggd import _find_next_page_href
from .matcher import _normalize

log = logging.getLogger(__name__)

BASE_URL = "https://backloggd.com"
LOGIN_URL = f"{BASE_URL}/users/sign_in"
LOGIN_TIMEOUT_MS = 300_000  # 5 minutes for manual login
PAGE_TIMEOUT_MS = 30_000

# Minimum fuzzy score (token_sort_ratio over normalized names) for a Backloggd
# search result's slug to be accepted as "the game we searched for". Backloggd
# search returns loosely-related games too; without this gate, an unrelated
# result that happens to be on the wishlist would short-circuit the add to
# "already on wishlist". 80 keeps legit variants (e.g. a remake's "-2005"
# slug scores 86) while rejecting subset/unrelated hits (≤58).
SLUG_MATCH_THRESHOLD = 80


async def _launch_context(
    browser_data_dir: str, headless: bool = True
) -> tuple:
    """Launch a persistent browser context. Returns (playwright, context)."""
    Path(browser_data_dir).mkdir(parents=True, exist_ok=True)
    pw = await async_playwright().start()
    context = await pw.chromium.launch_persistent_context(
        user_data_dir=browser_data_dir,
        headless=headless,
        viewport={"width": 1280, "height": 720},
    )
    return pw, context


async def _is_logged_in(page: Page) -> bool:
    """Check if the user is logged into Backloggd by checking the current page."""
    sign_in_link = await page.query_selector("a[href='/users/sign_in']")
    return sign_in_link is None


async def _login(
    page: Page, username: str, password: str, manual: bool = False
) -> None:
    """Log into Backloggd on the given page."""
    await page.goto(LOGIN_URL, timeout=PAGE_TIMEOUT_MS)
    await page.wait_for_load_state("domcontentloaded")

    if not manual and username and password:
        log.info("Logging into Backloggd automatically...")
        await page.fill("#user_login", username)
        await page.fill("#user_password", password)
        remember = await page.query_selector("#user_remember_me")
        if remember and not await remember.is_checked():
            await remember.check()
        await page.click("button[type='submit'][name='commit']")

        try:
            await page.wait_for_url(
                lambda url: "/users/sign_in" not in url,
                timeout=PAGE_TIMEOUT_MS,
            )
        except Exception:
            alert = await page.query_selector(".alert")
            msg = await alert.inner_text() if alert else "Unknown error"
            raise RuntimeError(f"Backloggd login failed: {msg.strip()}")
        log.info("Backloggd login successful!")
    else:
        log.info("Please log into Backloggd in the browser window...")
        await page.wait_for_url(
            lambda url: "/users/sign_in" not in url,
            timeout=LOGIN_TIMEOUT_MS,
        )
        log.info("Backloggd login successful!")


async def ensure_backloggd_login(
    browser_data_dir: str,
    username: str = "",
    password: str = "",
) -> None:
    """Log into Backloggd. Used by `glsa login backloggd`."""
    pw, context = await _launch_context(
        browser_data_dir, headless=bool(username and password)
    )
    try:
        page = await context.new_page()
        await page.goto(BASE_URL, timeout=PAGE_TIMEOUT_MS)
        await page.wait_for_load_state("domcontentloaded")

        if await _is_logged_in(page):
            log.info("Already logged into Backloggd")
        else:
            await _login(page, username, password)

        await page.close()
    finally:
        await context.close()
        await pw.stop()


CHALLENGE_TIMEOUT_MS = 45_000  # anti-bot proof-of-work takes a few seconds


async def _wait_for_challenge_clear(page: Page) -> None:
    """Block until an anti-bot challenge page navigates to real content.

    Backloggd has been observed running both Bunny Shield (title
    "Establishing a secure connection ...") and Anubis (title "Making sure
    you're not a bot!", identified by an #anubis_version element). Once the
    JS proof-of-work completes, either reloads into the real Backloggd HTML.
    Safe no-op if the page wasn't challenged (condition is already true).
    """
    await page.wait_for_function(
        """() => !document.title.includes('secure connection')
            && !document.title.includes("not a bot")
            && !document.getElementById('anubis_version')""",
        timeout=CHALLENGE_TIMEOUT_MS,
    )


async def scrape_games(
    browser_data_dir: str,
    username: str,
    password: str,
    statuses: list[str],
) -> dict[str, list[str]]:
    """Scrape a Backloggd user's game lists via Playwright.

    Backloggd uses Bunny Shield (a Cloudflare-style JS challenge) which:
      - blocks httpx entirely (no JS to solve the PoW)
      - blocks headless Chromium (fingerprint-detected; challenge never clears)
      - lets headful Chromium through (PoW clears in ~5s)

    So this runs headful. A browser window briefly appears for each sync.
    The `--headless=new` Chromium mode and Playwright's `context.request`
    HTTP client were both tested and still get challenge-blocked.

    Returns {status: [game_name, ...]} for each requested status.
    """
    if not statuses:
        return {}

    # Headful required — see docstring.
    pw, context = await _launch_context(browser_data_dir, headless=False)
    results: dict[str, list[str]] = {s: [] for s in statuses}
    try:
        page = await context.new_page()

        # Log in first so we have a session cookie + Bunny Shield clearance.
        await page.goto(BASE_URL, timeout=PAGE_TIMEOUT_MS)
        await _wait_for_challenge_clear(page)
        await page.wait_for_load_state("domcontentloaded")
        if not await _is_logged_in(page):
            await _login(page, username, password)

        for status in statuses:
            page_num = 1
            seen_titles: set[str] = set()
            while True:
                url = f"{BASE_URL}/u/{username}/games/added:desc/type:{status}/"
                if page_num > 1:
                    url += f"?page={page_num}"
                await page.goto(url, timeout=PAGE_TIMEOUT_MS)
                await _wait_for_challenge_clear(page)
                await page.wait_for_load_state("domcontentloaded")

                cards = await page.query_selector_all("div.rating-hover")
                if not cards:
                    break

                new_titles: list[str] = []
                for card in cards:
                    title_el = await card.query_selector("div.game-text-centered")
                    if not title_el:
                        continue
                    title = (await title_el.inner_text()).strip()
                    if title:
                        new_titles.append(title)

                # Backloggd clamps out-of-range page numbers to the last real
                # page (so ?page=999 returns the same cards as ?page=8).
                # Detect this by checking whether the current page contains
                # any titles we haven't already seen — if every title is a
                # duplicate, we've wrapped and should stop.
                fresh = [t for t in new_titles if t not in seen_titles]
                if not fresh:
                    break
                results[status].extend(fresh)
                seen_titles.update(fresh)

                # Primary termination: does the page expose a link to
                # page_num+1? The static HTTP scraper and Playwright fallback
                # share this parser so both old nav.pagy markup and the current
                # generic Next button keep working.
                html = await page.content()
                soup = BeautifulSoup(html, "lxml")
                if not _find_next_page_href(soup, page_num + 1):
                    break
                page_num += 1

            log.info(
                "Scraped %d %s games for '%s' via Playwright",
                len(results[status]), status, username,
            )

        await page.close()
    finally:
        await context.close()
        await pw.stop()

    return results


async def search_and_add_to_wishlist(
    browser_data_dir: str,
    game_names: list[str],
    username: str = "",
    password: str = "",
    delay: float = 3.0,
) -> list[str]:
    """Search Backloggd for each game and add it to wishlist.

    Handles login within the same browser context to avoid session issues.
    Returns list of game names that were successfully added.
    """
    if not game_names:
        return []

    # Headful required — Bunny Shield blocks headless Chromium. See scrape_games docstring.
    pw, context = await _launch_context(browser_data_dir, headless=False)
    succeeded: list[str] = []
    try:
        page = await context.new_page()

        # Check login and log in if needed (same context)
        await page.goto(BASE_URL, timeout=PAGE_TIMEOUT_MS)
        await _wait_for_challenge_clear(page)
        await page.wait_for_load_state("domcontentloaded")
        if not await _is_logged_in(page):
            await _login(page, username, password)

        # Dismiss cookie banner if present
        try:
            cookie_btn = await page.wait_for_selector(
                "#cookie-banner-accept", timeout=3000
            )
            if cookie_btn:
                await cookie_btn.click(force=True)
                await asyncio.sleep(1)
        except Exception:
            pass

        csrf_token = await _read_csrf_token(page)

        for game_name in game_names:
            try:
                result = await _set_wishlist_state(
                    page, game_name, desired=True, csrf_token=csrf_token
                )
                if result == "added":
                    succeeded.append(game_name)
                    log.info("Added '%s' to Backloggd wishlist", game_name)
                elif result == "already":
                    log.info("'%s' already on Backloggd wishlist", game_name)
                elif result == "not_found":
                    log.warning("Game not found on Backloggd: '%s'", game_name)
                else:
                    log.warning(
                        "Could not add '%s' to Backloggd wishlist (%s)",
                        game_name, result,
                    )
            except Exception:
                log.warning(
                    "Failed to add '%s' to Backloggd", game_name, exc_info=True
                )

            await asyncio.sleep(delay)

        await page.close()
    finally:
        await context.close()
        await pw.stop()

    return succeeded


async def remove_from_wishlist(
    browser_data_dir: str,
    game_names: list[str],
    username: str = "",
    password: str = "",
    delay: float = 3.0,
) -> list[str]:
    """Search Backloggd for each game and remove it from wishlist.

    Returns list of game names that were successfully removed.
    """
    if not game_names:
        return []

    # Headful required — Bunny Shield blocks headless Chromium. See scrape_games docstring.
    pw, context = await _launch_context(browser_data_dir, headless=False)
    succeeded: list[str] = []
    try:
        page = await context.new_page()

        await page.goto(BASE_URL, timeout=PAGE_TIMEOUT_MS)
        await _wait_for_challenge_clear(page)
        await page.wait_for_load_state("domcontentloaded")
        if not await _is_logged_in(page):
            await _login(page, username, password)

        # Dismiss cookie banner if present
        try:
            cookie_btn = await page.wait_for_selector(
                "#cookie-banner-accept", timeout=3000
            )
            if cookie_btn:
                await cookie_btn.click(force=True)
                await asyncio.sleep(1)
        except Exception:
            pass

        csrf_token = await _read_csrf_token(page)

        for game_name in game_names:
            try:
                result = await _set_wishlist_state(
                    page, game_name, desired=False, csrf_token=csrf_token
                )
                if result == "removed":
                    succeeded.append(game_name)
                    log.info("Removed '%s' from Backloggd wishlist", game_name)
                elif result == "not_on_wishlist":
                    log.info("'%s' not on Backloggd wishlist (already removed)", game_name)
                elif result == "not_found":
                    log.warning("Game not found on Backloggd: '%s'", game_name)
                else:
                    log.warning(
                        "Could not remove '%s' from Backloggd wishlist (%s)",
                        game_name, result,
                    )
            except Exception:
                log.warning(
                    "Failed to remove '%s' from Backloggd", game_name, exc_info=True
                )

            await asyncio.sleep(delay)

        await page.close()
    finally:
        await context.close()
        await pw.stop()

    return succeeded


async def _read_csrf_token(page: Page) -> str:
    """Read Rails' CSRF token from the current page's <meta name=csrf-token>."""
    token = await page.evaluate(
        "() => document.querySelector('meta[name=\"csrf-token\"]')?.content || ''"
    )
    if not token:
        raise RuntimeError("Could not find csrf-token meta tag on Backloggd page")
    return token


def _slug_to_name(href: str) -> str:
    """Turn a Backloggd game href into a comparable name.

    "/games/banquet-for-fools/" -> "banquet for fools".
    """
    slug = href.strip("/").split("/")[-1]
    return slug.replace("-", " ")


def _href_matches_name(href: str, game_name: str) -> bool:
    """Whether a search-result href's slug is plausibly the searched game.

    Compares the slug against the game name via the same normalization the
    matcher uses, so edition suffixes etc. are handled consistently.
    """
    score = fuzz.token_sort_ratio(
        _normalize(_slug_to_name(href)), _normalize(game_name)
    )
    return score >= SLUG_MATCH_THRESHOLD


async def _find_game_page_hrefs(page: Page, game_name: str) -> list[str]:
    """Search Backloggd for a game and return candidate game page hrefs.

    Only hrefs whose slug actually matches ``game_name`` are returned —
    Backloggd's search also surfaces loosely-related games, and acting on
    those produces false "already on wishlist" results (see SLUG_MATCH_THRESHOLD).
    """
    search_url = f"{BASE_URL}/search/games/{game_name}/"
    await page.goto(search_url, timeout=PAGE_TIMEOUT_MS)
    await _wait_for_challenge_clear(page)
    await page.wait_for_load_state("networkidle")

    game_links = await page.query_selector_all("a[href*='/games/']")
    game_hrefs: list[str] = []
    for link in game_links:
        href = await link.get_attribute("href") or ""
        if "/games/lib/" in href or "/search/" in href:
            continue
        if not href.startswith("/games/") or href in game_hrefs:
            continue
        if not _href_matches_name(href, game_name):
            log.debug(
                "Skipping unrelated Backloggd result %r for search %r",
                href, game_name,
            )
            continue
        game_hrefs.append(href)
    return game_hrefs


async def _set_wishlist_state(
    page: Page, game_name: str, desired: bool, csrf_token: str
) -> str:
    """Search for a game and set its wishlist state via Backloggd's /log/ endpoint.

    Returns one of:
        "added"          - game added to wishlist (desired=True, was off)
        "removed"        - game removed from wishlist (desired=False, was on)
        "already"        - already on wishlist (desired=True, was on)
        "not_on_wishlist"- already off wishlist (desired=False, was off)
        "not_found"      - game not found via search
        "no_state"       - couldn't read game_id or current wishlist state
        "post_failed"    - POST to /log/ did not return 200
    """
    game_hrefs = await _find_game_page_hrefs(page, game_name)
    if not game_hrefs:
        return "not_found"

    game_id_to_toggle = None
    saw_not_on_wishlist = False
    saw_missing_state = False
    for game_href in game_hrefs:
        await page.goto(f"{BASE_URL}{game_href}", timeout=PAGE_TIMEOUT_MS)
        await _wait_for_challenge_clear(page)
        await page.wait_for_load_state("networkidle")

        # game_id and current state both live on div.wishlist-btn-container:
        #   - `game_id` attribute holds the numeric id
        #   - `btn-play-fill` class is present iff the game is on the wishlist
        container = await page.query_selector("div.wishlist-btn-container")
        if not container:
            saw_missing_state = True
            continue

        game_id = await container.get_attribute("game_id")
        container_cls = await container.get_attribute("class") or ""
        if not game_id:
            saw_missing_state = True
            continue

        currently_on = "btn-play-fill" in container_cls
        if currently_on == desired:
            if desired:
                return "already"
            saw_not_on_wishlist = True
            continue

        if desired:
            game_id_to_toggle = game_id_to_toggle or game_id
        else:
            game_id_to_toggle = game_id
            break

    if not game_id_to_toggle:
        if saw_not_on_wishlist:
            return "not_on_wishlist"
        if saw_missing_state:
            return "no_state"
        return "no_state"

    # POST /log/ toggles the wishlist state. Browser context cookies (session,
    # remember_user_token, bunny_shield_id_*) are sent automatically.
    # Run the POST via fetch() inside the page's JS context. page.request.post
    # goes through Playwright's separate API client, which Bunny Shield/Backloggd
    # fingerprints differently and rejects with 403. fetch() from the page is
    # indistinguishable on the wire from what the real Wishlist button sends.
    result = await page.evaluate(
        """async ({ gameId, csrfToken }) => {
            const form = new URLSearchParams();
            form.set('type', 'wishlist');
            form.set('game_id', gameId);
            form.set('no_refresh', 'false');
            const r = await fetch('/log/', {
                method: 'POST',
                credentials: 'include',
                headers: {
                    'Accept': '*/*',
                    'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                    'X-CSRF-Token': csrfToken,
                    'X-Requested-With': 'XMLHttpRequest',
                },
                body: form.toString(),
            });
            let body = null;
            try { body = await r.json(); } catch (e) { body = await r.text(); }
            return { status: r.status, body };
        }""",
        {"gameId": game_id_to_toggle, "csrfToken": csrf_token},
    )

    http_status = result.get("status")
    body = result.get("body")
    body_status = body.get("status") if isinstance(body, dict) else None
    if http_status != 200 or body_status != "completed":
        log.warning(
            "POST /log/ for '%s' (game_id=%s) HTTP %s body=%r",
            game_name, game_id_to_toggle, http_status, body,
        )
        return "post_failed"

    return "added" if desired else "removed"

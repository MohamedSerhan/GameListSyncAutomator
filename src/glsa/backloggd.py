import logging
import time

import httpx
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

BASE_URL = "https://backloggd.com"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
PAGE_DELAY = 0.5  # seconds between page requests

# Backloggd's anti-bot layer serves a JS proof-of-work challenge page instead
# of the real HTML; httpx cannot solve it. It has been observed running both
# Bunny Shield (Cloudflare-style) and Anubis (Techaro's BotStopper) — these
# markers identify either so we fail loudly instead of silently treating the
# empty challenge page as "user has 0 games".
_CHALLENGE_MARKERS = (
    "bunny-shield",
    "Establishing a secure connection",
    "shield-challenge.js",
    "anubis_challenge",
    "Making sure you're not a bot",
    "id=\"anubis_version\"",
)


class BackloggdChallengeError(RuntimeError):
    """Raised when Backloggd returns an anti-bot challenge page instead of content."""


def _find_next_page_href(soup: BeautifulSoup, next_page: int) -> str | None:
    """Return the href for Backloggd's next page link, if one is present.

    Backloggd used to render pagination inside ``nav.pagy``. It now renders a
    generic Bootstrap-style ``Next`` button, e.g. ``<a ...?page=2>Next</a>``.
    Match by the target page number instead of by container markup so either
    version is followed.
    """
    target = f"page={next_page}"
    for link in soup.find_all("a", href=True):
        href = link.get("href", "")
        if target not in href:
            continue
        text = link.get_text(" ", strip=True).lower()
        if "next" in text or link.find_parent("nav", class_="pagy"):
            return href
    return None


def _is_challenge_page(html: str) -> bool:
    # Challenge pages are tiny (~1-2 KB) and contain the shield markers.
    # Real profile pages are 100+ KB.
    if len(html) > 10_000:
        return False
    return any(marker in html for marker in _CHALLENGE_MARKERS)


def get_backloggd_games(username: str, status: str) -> list[str]:
    """Return list of game titles for a given status type.

    Status can be: wishlist, played, playing, backlog
    """
    url = f"{BASE_URL}/u/{username}/games/added:desc/type:{status}/"
    games: list[str] = []
    seen_titles: set[str] = set()
    page = 1

    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
        timeout=30,
    ) as client:
        while True:
            params = {"page": page} if page > 1 else {}
            log.debug("Fetching %s page %d", status, page)

            resp = client.get(url, params=params)

            if resp.status_code == 404:
                if page == 1:
                    raise ValueError(
                        f"Backloggd user '{username}' not found or has no {status} games. "
                        f"Check the username and ensure your profile is public."
                    )
                break

            # Backloggd sometimes rejects the httpx user-agent outright (403)
            # or rate-limits (429) instead of serving the Bunny Shield challenge
            # page. Treat both as "httpx can't get through — try the browser."
            if resp.status_code in (403, 429):
                raise BackloggdChallengeError(
                    f"Backloggd returned HTTP {resp.status_code} for "
                    f"{status} page {page}. httpx is being blocked — "
                    f"use the Playwright-based scraper instead."
                )

            resp.raise_for_status()
            if _is_challenge_page(resp.text):
                raise BackloggdChallengeError(
                    f"Backloggd returned an anti-bot challenge page for "
                    f"{status} page {page}. httpx cannot solve it — "
                    f"use the Playwright-based scraper instead."
                )
            soup = BeautifulSoup(resp.text, "lxml")

            # Game cards are in div.rating-hover containers
            cards = soup.select("div.rating-hover")
            if not cards:
                if page == 1:
                    log.info("No %s games found for user '%s'", status, username)
                break

            new_titles: list[str] = []
            for card in cards:
                # Title is in div.game-text-centered
                title_el = card.select_one("div.game-text-centered")
                if title_el:
                    title = title_el.get_text(strip=True)
                    if title:
                        new_titles.append(title)

            # Backloggd can duplicate cards across page boundaries. Track fresh
            # titles both to avoid duplicate sync work and to stop safely if an
            # out-of-range page ever repeats the previous page.
            fresh_titles = [title for title in new_titles if title not in seen_titles]
            if not fresh_titles:
                break
            games.extend(fresh_titles)
            seen_titles.update(fresh_titles)

            if not _find_next_page_href(soup, page + 1):
                break

            page += 1
            time.sleep(PAGE_DELAY)

    log.info("Found %d %s games for '%s'", len(games), status, username)
    return games

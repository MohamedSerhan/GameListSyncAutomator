import logging
import re
import time
from urllib.parse import parse_qs, urlsplit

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

    Support legacy ``nav.pagy`` / Next links and v1.18 lazy Turbo frames.
    Match the exact query parameter so page=20 does not match page=2.
    """
    frame = soup.select_one("turbo-frame#games_pagination[src]")
    candidates = ([frame] if frame else []) + list(soup.find_all("a", href=True))
    for link in candidates:
        href = link.get("src") or link.get("href", "")
        if parse_qs(urlsplit(href).query).get("page") != [str(next_page)]:
            continue
        text = link.get_text(" ", strip=True).lower()
        if link is frame or "next" in text or link.find_parent("nav", class_="pagy"):
            return href
    return None


class BackloggdScrapeError(RuntimeError):
    """A collection could not be read completely; never sync partial results."""


def _collection_url(username: str, status: str) -> str:
    return f"{BASE_URL}/u/{username}/games/{status}/by/added:desc/"


class _CollectionReader:
    """Read both legacy cards and v1.18 collections, verifying the total.

    Infinite-scroll collections still accept ?page=N as full HTML pages.
    Their lazy Turbo frame is only populated on page one, so the displayed
    total, rather than the presence of a Next link, determines completion.
    Count game identities before deduplicating titles (distinct games can
    share a title).
    """

    def __init__(self):
        self.games: dict[str, str] = {}
        self.expected: int | None = None

    @property
    def titles(self) -> list[str]:
        return list(dict.fromkeys(self.games.values()))

    def read_page(self, html: str, page: int) -> bool:
        soup = BeautifulSoup(html, "lxml")
        header = soup.select_one('[data-controller~="user-games"]')
        count = (
            re.search(r"Showing\s+([\d,]+)\s+games?", header.get_text(" ", strip=True))
            if header else None
        )
        # v1.18.5 omits the total and serves explicit numbered pages.
        if not count and header and self.expected is None and not soup.select_one("turbo-frame#games_pagination"):
            cards = soup.select("#user_games .game-cover[game_id]")
            pager = soup.select_one("nav.pagy")
            current = pager.select_one('[aria-current="page"]') if pager else None
            if pager and (not current or current.get_text(strip=True) != str(page)):
                raise BackloggdScrapeError("Unexpected Backloggd page number.")
            short_page = page == 1 and 0 < len(cards) < 40
            if not cards or not (pager or short_page):
                raise BackloggdScrapeError("Backloggd collection is missing its total game count.")
            if any(card.get("game_id") in self.games for card in cards):
                raise BackloggdScrapeError("Backloggd pagination repeated a game.")
        elif not count and (header or self.expected is not None or soup.select_one("#user_games .game-cover")):
            raise BackloggdScrapeError("Backloggd collection is missing its total game count.")
        if count:
            expected = int(count[1].replace(",", ""))
            if self.expected is not None and self.expected != expected:
                raise BackloggdScrapeError("Backloggd collection changed during scraping; retry the sync.")
            self.expected = expected
        cards = soup.select("#user_games .game-cover[game_id], div.rating-hover")
        before = len(self.games)
        for card in cards:
            title_el = card.select_one(".game-text-centered")
            title = title_el.get_text(strip=True) if title_el else ""
            if not title:
                raise BackloggdScrapeError("Backloggd game card is missing its title.")
            identity = card.get("game_id") or title
            self.games[identity] = title
        if self.expected is not None:
            if len(self.games) == self.expected:
                return False
            if len(self.games) > self.expected or len(self.games) == before:
                raise BackloggdScrapeError(
                    f"Incomplete Backloggd collection: read {len(self.games)} of {self.expected} games."
                )
            return True
        if not cards:
            raise BackloggdScrapeError("Unrecognized Backloggd collection page; refusing to treat it as empty.")
        has_next = bool(_find_next_page_href(soup, page + 1))
        if has_next and len(self.games) == before:
            raise BackloggdScrapeError("Backloggd pagination repeated without making progress.")
        return has_next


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
    url = _collection_url(username, status)
    collection = _CollectionReader()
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
                raise BackloggdScrapeError(f"Backloggd page {page} returned 404 before completion.")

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
            if not collection.read_page(resp.text, page):
                break

            page += 1
            time.sleep(PAGE_DELAY)

    log.info("Found %d %s games for '%s'", len(collection.titles), status, username)
    return collection.titles

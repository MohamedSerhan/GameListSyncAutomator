"""Tests for Backloggd HTTP scraping."""

from dataclasses import dataclass

import pytest

from glsa.backloggd import BackloggdChallengeError, get_backloggd_games


def _page(*titles: str, next_href: str | None = None) -> str:
    cards = "".join(
        f"""
        <div class="rating-hover">
            <div class="game-text-centered">{title}</div>
        </div>
        """
        for title in titles
    )
    next_link = (
        f'<a href="{next_href}" class="btn btn-sm btn-general">Next</a>'
        if next_href
        else ""
    )
    # Backloggd's current pagination is a generic Bootstrap-ish Next button,
    # not the old <nav class="pagy"> markup.
    return f"""
    <html><body>
        {cards}
        <div class="row mx-0 my-2">
            <div class="col-auto ml-auto">{next_link}</div>
        </div>
    </body></html>
    """


@dataclass
class FakeResponse:
    text: str
    status_code: int = 200

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError(f"unexpected HTTP status in test: {self.status_code}")


class FakeClient:
    def __init__(self, pages: dict[int, str], calls: list[tuple[str, dict | None]]):
        self.pages = pages
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def get(self, url: str, params: dict | None = None) -> FakeResponse:
        self.calls.append((url, params))
        page_num = (params or {}).get("page", 1)
        return FakeResponse(self.pages[page_num])


def test_get_backloggd_games_follows_current_next_button_pagination(monkeypatch):
    calls: list[tuple[str, dict | None]] = []
    pages = {
        1: _page("First page game", next_href="/u/test/games/added:desc/type:wishlist?page=2"),
        2: _page("Second page game"),
    }

    monkeypatch.setattr(
        "glsa.backloggd.httpx.Client",
        lambda **kwargs: FakeClient(pages, calls),
    )

    games = get_backloggd_games("test", "wishlist")

    assert games == ["First page game", "Second page game"]
    assert calls == [
        ("https://backloggd.com/u/test/games/wishlist/by/added:desc/", {}),
        ("https://backloggd.com/u/test/games/wishlist/by/added:desc/", {"page": 2}),
    ]


# Trimmed snippet of Backloggd's Anubis (Techaro BotStopper) challenge page —
# what httpx now gets served instead of profile HTML. Backloggd previously
# ran Bunny Shield; the markers must cover whichever is currently active.
_ANUBIS_CHALLENGE_HTML = """
<!doctype html><html lang="en"><head><title>Making sure you're not a bot!</title>
<script id="anubis_version" type="application/json">"v1.25.0"</script>
<script id="anubis_challenge" type="application/json">{"rules":{}}</script>
</head><body>Protected by BotStopper</body></html>
"""


def test_get_backloggd_games_raises_on_anubis_challenge_page(monkeypatch):
    calls: list[tuple[str, dict | None]] = []
    pages = {1: _ANUBIS_CHALLENGE_HTML}

    monkeypatch.setattr(
        "glsa.backloggd.httpx.Client",
        lambda **kwargs: FakeClient(pages, calls),
    )

    with pytest.raises(BackloggdChallengeError):
        get_backloggd_games("test", "wishlist")


# v1.18 page structure: lazy Turbo pagination only has a src on page one.
def collection_page(total, *games, next_page=None):
    cards = "".join(
        f'<div class="card game-cover" game_id="{game_id}">'
        f'<div class="game-text-centered">{title}</div></div>'
        for game_id, title in games
    )
    src = f' src="/u/test/games/wishlist/?format=turbo_stream&amp;page={next_page}"' if next_page else ""
    return (
        f'<div data-controller="user-games"><p>Showing {total} games</p></div>'
        f'<div id="user_games">{cards}</div>'
        f'<turbo-frame id="games_pagination" loading="lazy"{src}>'
        '<div class="game-cover empty-card"></div></turbo-frame>'
    )


def test_infinite_collection_reads_all_batches_without_next_links(monkeypatch):
    calls = []
    pages = {
        1: collection_page(4, (1, "First"), (2, "Same title"), next_page=2),
        2: collection_page(4, (3, "Same title")),
        3: collection_page(4, (4, "Last")),
    }
    monkeypatch.setattr("glsa.backloggd.httpx.Client", lambda **kw: FakeClient(pages, calls))
    monkeypatch.setattr("glsa.backloggd.time.sleep", lambda _: None)
    assert get_backloggd_games("test", "wishlist") == ["First", "Same title", "Last"]
    assert len(calls) == 3


@pytest.mark.parametrize("last_page", [
    collection_page(3),
    collection_page(3, (1, "First")),
    collection_page(2, (2, "Second")),
    "<html><title>Server error</title></html>",
])
def test_partial_collection_is_rejected(monkeypatch, last_page):
    from glsa.backloggd import BackloggdScrapeError
    pages = {1: collection_page(3, (1, "First")), 2: last_page}
    monkeypatch.setattr("glsa.backloggd.httpx.Client", lambda **kw: FakeClient(pages, []))
    monkeypatch.setattr("glsa.backloggd.time.sleep", lambda _: None)
    with pytest.raises(BackloggdScrapeError):
        get_backloggd_games("test", "wishlist")


def test_verified_empty_collection(monkeypatch):
    monkeypatch.setattr("glsa.backloggd.httpx.Client", lambda **kw: FakeClient({1: collection_page(0)}, []))
    assert get_backloggd_games("test", "wishlist") == []


def test_unknown_page_is_not_an_empty_collection(monkeypatch):
    from glsa.backloggd import BackloggdScrapeError
    monkeypatch.setattr("glsa.backloggd.httpx.Client", lambda **kw: FakeClient({1: "<html>Unexpected markup</html>"}, []))
    with pytest.raises(BackloggdScrapeError):
        get_backloggd_games("test", "wishlist")


def test_next_page_number_is_exact_and_supports_turbo():
    from bs4 import BeautifulSoup
    from glsa.backloggd import _find_next_page_href
    assert _find_next_page_href(BeautifulSoup(_page("Game", next_href="?page=20"), "lxml"), 2) is None
    assert _find_next_page_href(BeautifulSoup(collection_page(2, (1, "Game"), next_page=2), "lxml"), 2).endswith("page=2")


@pytest.mark.parametrize("html", [
    collection_page(1, (1, "Game")).replace("Showing 1 games", "New count format"),
    collection_page(1, (1, "Game")).replace('class="game-text-centered"', 'class="renamed-title"'),
    collection_page(1, (1, "One"), (2, "Two")),
])
def test_changed_markup_or_inconsistent_total_fails_closed(html):
    from glsa.backloggd import BackloggdScrapeError, _CollectionReader
    with pytest.raises(BackloggdScrapeError):
        _CollectionReader().read_page(html, 1)


def test_numbered_pages_without_totals():
    from glsa.backloggd import _CollectionReader
    def page(n, next_link):
        return (f'<div data-controller="user-games"></div><div id="user_games">'
                f'<div class="game-cover" game_id="{n}"><div class="game-text-centered">'
                f'Game {n}</div></div></div><nav class="pagy">'
                f'<a aria-current="page">{n}</a>{next_link}</nav>')
    reader = _CollectionReader()
    assert reader.read_page(page(1, '<a href="?page=2">Next</a>'), 1)
    assert not reader.read_page(page(2, ''), 2)
    assert reader.titles == ["Game 1", "Game 2"]

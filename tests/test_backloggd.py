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
        ("https://backloggd.com/u/test/games/added:desc/type:wishlist/", {}),
        ("https://backloggd.com/u/test/games/added:desc/type:wishlist/", {"page": 2}),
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

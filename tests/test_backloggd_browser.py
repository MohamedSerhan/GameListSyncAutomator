"""Tests for Backloggd browser automation helpers."""

import pytest

from glsa.backloggd_browser import BASE_URL, _set_wishlist_state


class FakeLink:
    def __init__(self, href: str):
        self.href = href

    async def get_attribute(self, name: str) -> str | None:
        return self.href if name == "href" else None


class FakeWishlistContainer:
    def __init__(self, *, game_id: str, filled: bool):
        self.game_id = game_id
        self.filled = filled

    async def get_attribute(self, name: str) -> str | None:
        if name == "game_id":
            return self.game_id
        if name == "class":
            return "wishlist-btn-container btn-play-fill" if self.filled else "wishlist-btn-container"
        return None


class FakePage:
    def __init__(self):
        self.current_url = ""
        self.visited_urls: list[str] = []
        self.posted_game_ids: list[str] = []
        self.old_game_container = FakeWishlistContainer(game_id="100", filled=False)
        self.remake_container = FakeWishlistContainer(game_id="200", filled=True)

    async def goto(self, url: str, timeout: int) -> None:
        self.current_url = url
        self.visited_urls.append(url)

    async def wait_for_function(self, expression: str, timeout: int) -> None:
        pass

    async def wait_for_load_state(self, state: str) -> None:
        pass

    async def query_selector_all(self, selector: str):
        if selector == "a[href*='/games/']":
            return [
                FakeLink("/games/resident-evil-4-2005/"),
                FakeLink("/games/resident-evil-4/"),
            ]
        return []

    async def query_selector(self, selector: str):
        if selector != "div.wishlist-btn-container":
            return None
        if self.current_url == f"{BASE_URL}/games/resident-evil-4-2005/":
            return self.old_game_container
        if self.current_url == f"{BASE_URL}/games/resident-evil-4/":
            return self.remake_container
        return None

    async def evaluate(self, script: str, args: dict):
        self.posted_game_ids.append(args["gameId"])
        return {"status": 200, "body": {"status": "completed"}}


@pytest.mark.asyncio
async def test_set_wishlist_state_continues_past_first_duplicate_not_on_wishlist():
    page = FakePage()

    result = await _set_wishlist_state(
        page, "Resident Evil 4", desired=False, csrf_token="token"
    )

    assert result == "removed"
    assert page.posted_game_ids == ["200"]
    assert page.visited_urls == [
        f"{BASE_URL}/search/games/Resident Evil 4/",
        f"{BASE_URL}/games/resident-evil-4-2005/",
        f"{BASE_URL}/games/resident-evil-4/",
    ]


class FakeSearchNoisePage:
    """Search for 'Banquet for Fools' surfaces an unrelated wishlisted game.

    The real game (banquet-for-fools) is NOT on the wishlist; an unrelated
    result (banquet) IS. Without slug filtering, the loop would short-circuit
    to "already" on the unrelated hit.
    """

    def __init__(self):
        self.current_url = ""
        self.visited_urls: list[str] = []
        self.posted_game_ids: list[str] = []
        self.target = FakeWishlistContainer(game_id="300", filled=False)
        self.unrelated = FakeWishlistContainer(game_id="999", filled=True)

    async def goto(self, url: str, timeout: int) -> None:
        self.current_url = url
        self.visited_urls.append(url)

    async def wait_for_function(self, expression: str, timeout: int) -> None:
        pass

    async def wait_for_load_state(self, state: str) -> None:
        pass

    async def query_selector_all(self, selector: str):
        if selector == "a[href*='/games/']":
            return [
                FakeLink("/games/banquet/"),
                FakeLink("/games/banquet-for-fools/"),
            ]
        return []

    async def query_selector(self, selector: str):
        if selector != "div.wishlist-btn-container":
            return None
        if self.current_url == f"{BASE_URL}/games/banquet/":
            return self.unrelated
        if self.current_url == f"{BASE_URL}/games/banquet-for-fools/":
            return self.target
        return None

    async def evaluate(self, script: str, args: dict):
        self.posted_game_ids.append(args["gameId"])
        return {"status": 200, "body": {"status": "completed"}}


@pytest.mark.asyncio
async def test_set_wishlist_state_ignores_unrelated_search_results_on_add():
    page = FakeSearchNoisePage()

    result = await _set_wishlist_state(
        page, "Banquet for Fools", desired=True, csrf_token="token"
    )

    # The unrelated wishlisted "banquet" must not be visited or mistaken for
    # an "already on wishlist" hit; only the real game is added.
    assert result == "added"
    assert page.posted_game_ids == ["300"]
    assert f"{BASE_URL}/games/banquet/" not in page.visited_urls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "partial", "http", "challenge"])
async def test_scrape_games_reads_complete_server_pages_and_closes_context(monkeypatch, failure):
    from unittest.mock import AsyncMock
    from urllib.parse import parse_qs, urlsplit
    from glsa.backloggd import BackloggdScrapeError
    from glsa.backloggd_browser import scrape_games
    from tests.test_backloggd import collection_page, _ANUBIS_CHALLENGE_HTML

    pages = {
        1: collection_page(3, (1, "First"), next_page=2),
        2: collection_page(3, (2, "Second")),
        3: collection_page(3, (3, "Last")),
    }
    if failure == "partial":
        pages[2] = collection_page(3, (1, "First"))
    if failure == "challenge":
        pages[2] = _ANUBIS_CHALLENGE_HTML
    page = AsyncMock()
    visits = []

    async def goto(url, timeout):
        visits.append(url)
        number = int(parse_qs(urlsplit(url).query).get("page", [1])[0])
        response = AsyncMock()
        response.status = 503 if failure == "http" and number == 2 else 200
        response.text.return_value = pages[number]
        return response

    page.goto.side_effect = goto
    # Live DOM may contain other batches appended by Turbo; only the raw
    # navigation response has a stable page boundary.
    page.content.side_effect = AssertionError("Do not read dynamically appended DOM cards")
    context = AsyncMock()
    context.new_page.return_value = page
    pw = AsyncMock()
    monkeypatch.setattr("glsa.backloggd_browser._launch_context", AsyncMock(return_value=(pw, context)))
    monkeypatch.setattr("glsa.backloggd_browser._is_logged_in", AsyncMock(return_value=True))

    if failure:
        with pytest.raises(BackloggdScrapeError):
            await scrape_games("unused", "test", "", ["wishlist"])
    else:
        assert await scrape_games("unused", "test", "", ["wishlist"]) == {
            "wishlist": ["First", "Second", "Last"]
        }
        assert visits[-1].endswith("?page=3")
    context.close.assert_awaited_once()
    pw.stop.assert_awaited_once()

from unittest.mock import AsyncMock, patch
import pytest
from glsa import steam_browser


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", [steam_browser.add_to_wishlist, steam_browser.remove_from_wishlist])
async def test_expired_session_fails_before_mutating(operation):
    context = AsyncMock()
    pw = AsyncMock()
    with patch.object(steam_browser, "_launch_context", AsyncMock(return_value=(pw, context))), patch.object(steam_browser, "_is_logged_in", AsyncMock(return_value=False)):
        with pytest.raises(RuntimeError, match="Steam session expired"):
            await operation("unused", [2239150], 0)
    context.request.post.assert_not_called()
    context.close.assert_awaited_once()
    pw.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_wishlist_is_not_treated_as_empty():
    context = AsyncMock()
    response = AsyncMock()
    response.ok = True
    response.json.return_value = {}
    context.request.get.return_value = response
    assert await steam_browser._fetch_current_wishlist_ids(context, "session") is None

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from glsa import scheduled_auth as auth


def setup_auth(stack, *, steam_ready=True, backloggd_ready=True, automatic_error=None, accept=True):
    config = SimpleNamespace(browser_data_dir="steam", backloggd_browser_data_dir="backloggd",
                             backloggd_username="user", backloggd_password="secret")
    steam_context, bg_context = AsyncMock(), AsyncMock()
    steam_pw, bg_pw = AsyncMock(), AsyncMock()
    stack.enter_context(patch.object(auth.steam_browser, "_launch_context", AsyncMock(return_value=(steam_pw, steam_context))))
    stack.enter_context(patch.object(auth.steam_browser, "_is_logged_in", AsyncMock(return_value=steam_ready)))
    login = stack.enter_context(patch.object(auth.steam_browser, "ensure_steam_login", AsyncMock()))
    launch_bg = stack.enter_context(patch.object(auth.backloggd_browser, "_launch_context", AsyncMock(return_value=(bg_pw, bg_context))))
    stack.enter_context(patch.object(auth.backloggd_browser, "_wait_for_challenge_clear", AsyncMock()))
    stack.enter_context(patch.object(auth.backloggd_browser, "_is_logged_in", AsyncMock(side_effect=[backloggd_ready, True])))
    bg_login = stack.enter_context(patch.object(auth.backloggd_browser, "_login", AsyncMock(side_effect=automatic_error)))
    prompt = stack.enter_context(patch.object(auth, "request_login", return_value=accept))
    return config, login, prompt, launch_bg, bg_login, steam_context


@pytest.mark.asyncio
async def test_healthy_sessions_stay_silent():
    with ExitStack() as stack:
        config, login, prompt, _, _, context = setup_auth(stack)
        await auth.ensure_sessions(config)
        prompt.assert_not_called()
        login.assert_not_awaited()
        context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_expired_steam_prompts_and_resumes_after_login():
    with ExitStack() as stack:
        config, login, prompt, _, _, context = setup_auth(stack, steam_ready=False)
        async def sign_in(_):
            context.close.assert_awaited_once()  # release profile before opening visible browser
        login.side_effect = sign_in
        await auth.ensure_sessions(config)
        prompt.assert_called_once_with("Steam")
        login.assert_awaited_once_with("steam")


@pytest.mark.asyncio
async def test_cancelled_prompt_stops_before_sync():
    with ExitStack() as stack:
        config, login, prompt, launch_bg, _, _ = setup_auth(stack, steam_ready=False, accept=False)
        with pytest.raises(RuntimeError, match="cancelled or timed out"):
            await auth.ensure_sessions(config)
        login.assert_not_awaited()
        launch_bg.assert_not_awaited()


@pytest.mark.asyncio
async def test_backloggd_automatic_recovery_stays_silent():
    with ExitStack() as stack:
        config, _, prompt, _, bg_login, _ = setup_auth(stack, backloggd_ready=False)
        await auth.ensure_sessions(config)
        bg_login.assert_awaited_once()
        prompt.assert_not_called()


@pytest.mark.asyncio
async def test_backloggd_manual_fallback_opens_visible_browser():
    with ExitStack() as stack:
        config, _, prompt, launch_bg, bg_login, _ = setup_auth(
            stack, backloggd_ready=False, automatic_error=[RuntimeError("login failed"), None],
        )
        await auth.ensure_sessions(config)
        prompt.assert_called_once_with("Backloggd")
        assert launch_bg.call_args.kwargs["visible"] is True
        assert bg_login.call_args.kwargs["manual"] is True


def test_prompt_timeout_or_cancel_is_not_accepted():
    user32 = MagicMock()
    with patch.object(auth.ctypes, "windll", SimpleNamespace(user32=user32), create=True):
        for result in (2, 32000):
            user32.MessageBoxTimeoutW.return_value = result
            assert not auth.request_login("Steam")
        user32.MessageBoxTimeoutW.return_value = 1
        assert auth.request_login("Steam")

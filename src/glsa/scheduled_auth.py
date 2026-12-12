"""Recover expired sessions interactively before a scheduled sync."""
import asyncio
import ctypes
import logging

from .config import load_config
from . import steam_browser, backloggd_browser

log = logging.getLogger(__name__)


def request_login(service: str) -> bool:
    """Give the logged-in Windows user ten minutes to accept sign-in."""
    message = (
        f"Game List Sync needs you to sign in to {service} again.\n\n"
        "Click OK to open the sign-in window. After you sign in, your wishlist "
        "sync will resume automatically.\n\n"
        "Cancel to skip this run. "
        "The next scheduled run will try again."
    )
    # OK/Cancel + information icon + foreground; timeout counts as cancellation.
    return ctypes.windll.user32.MessageBoxTimeoutW(
        None, message, "Game List Sync - sign-in required", 0x10040 | 0x1,
        0, 600_000,
    ) == 1


async def ensure_sessions(config) -> None:
    pw, context = await steam_browser._launch_context(config.browser_data_dir)
    try:
        steam_ready = await steam_browser._is_logged_in(context)
    finally:
        await context.close()
        await pw.stop()
    if not steam_ready:
        log.warning("Steam session expired; requesting sign-in.")
        if not request_login("Steam"):
            raise RuntimeError("Steam sign-in cancelled or timed out; sync skipped.")
        await steam_browser.ensure_steam_login(config.browser_data_dir)

    # Backloggd can usually restore its session using encrypted credentials.
    # Ask for manual login only if that automatic recovery fails.
    pw, context = await backloggd_browser._launch_context(
        config.backloggd_browser_data_dir, headless=False,
    )
    needs_login = False
    try:
        page = await context.new_page()
        await page.goto(backloggd_browser.BASE_URL, timeout=backloggd_browser.PAGE_TIMEOUT_MS)
        await backloggd_browser._wait_for_challenge_clear(page)
        if not await backloggd_browser._is_logged_in(page):
            try:
                await backloggd_browser._login(
                    page, config.backloggd_username, config.backloggd_password,
                )
            except RuntimeError:
                needs_login = True
    finally:
        await context.close()
        await pw.stop()
    if needs_login:
        log.warning("Backloggd automatic sign-in failed; requesting manual sign-in.")
        if not request_login("Backloggd"):
            raise RuntimeError("Backloggd sign-in cancelled or timed out; sync skipped.")
        pw, context = await backloggd_browser._launch_context(
            config.backloggd_browser_data_dir, headless=False, visible=True,
        )
        try:
            page = await context.new_page()
            await page.goto(backloggd_browser.BASE_URL, timeout=backloggd_browser.PAGE_TIMEOUT_MS)
            await backloggd_browser._wait_for_challenge_clear(page)
            await backloggd_browser._login(page, "", "", manual=True)
            if not await backloggd_browser._is_logged_in(page):
                raise RuntimeError("Backloggd sign-in was not completed; sync skipped.")
        finally:
            await context.close()
            await pw.stop()


def run() -> None:
    from .cli import _setup_logging, main
    _setup_logging(False)
    asyncio.run(ensure_sessions(load_config()))
    main()

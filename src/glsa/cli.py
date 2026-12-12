import asyncio
import logging
import subprocess
import sys
from pathlib import Path

import click
from rich.console import Console
from rich.logging import RichHandler

from .config import DEFAULT_DATA_DIR, load_config
from .overrides import load_keep_list, load_overrides, save_keep_list, save_overrides
from .secure_config import config_exists, encrypt_config, get_config_path
from .snapshot import load_snapshot, save_snapshot
from .steam_browser import ensure_steam_login
from .sync import compute_sync_plan, display_sync_plan, execute_sync_plan

console = Console()


def _setup_logging(verbose: bool) -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    level = logging.DEBUG if verbose else logging.INFO
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.basicConfig(
        level=level,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_time=False, show_path=False)],
    )


@click.group(invoke_without_command=True)
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging")
@click.pass_context
def main(ctx: click.Context, verbose: bool) -> None:
    """GLSA -- Sync your Backloggd wishlist to Steam.

    \b
    Quick start:
      1. glsa setup            Install Playwright browser
      2. glsa configure        Set up credentials (encrypted)
      3. glsa login steam      Log into Steam in the browser (one-time)
      4. glsa login backloggd  Log into Backloggd (auto with credentials)
      5. glsa sync --dry-run   Preview what would change
      6. glsa sync             Execute the sync (Backloggd -> Steam)
      7. glsa sync-backloggd   Add Steam-only wishlist games to Backloggd

    \b
    Deletion propagation:
      glsa snapshot show       View tracked games
      glsa snapshot reset      Start fresh (no deletions next sync)
      glsa snapshot forget ID  Stop tracking a specific game

    \b
    Fine-tuning matches:
      glsa override "Exodus" 3230960     Force a Steam app ID
      glsa override "Orbitals" skip      Mark as not on Steam
      glsa keep 1601580                  Never remove from wishlist
      Edit ~/.glsa/overrides.json and ~/.glsa/keep.json directly

    \b
    Automation:
      glsa schedule              Set up daily auto-sync via Task Scheduler
      glsa schedule --time 14:00 Change the daily run time
      glsa unschedule            Remove the scheduled task
    """
    _setup_logging(verbose)
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@main.command()
def setup() -> None:
    """Install Playwright browsers and copy override/keep examples."""
    console.print("[bold]Installing Playwright Chromium...[/]")
    subprocess.run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        check=True,
    )
    console.print("[green]Playwright Chromium installed![/]")

    # Copy override/keep examples to ~/.glsa/ if they don't exist
    data_dir = Path(DEFAULT_DATA_DIR)
    data_dir.mkdir(parents=True, exist_ok=True)

    for filename in ("overrides.json", "keep.json"):
        example = Path(f"{filename.replace('.json', '')}.example.json")
        target = data_dir / filename
        if not target.exists() and example.exists():
            target.write_text(example.read_text())
            console.print(f"[green]Created {target} from example[/]")
        elif not target.exists():
            console.print(f"[dim]No {filename} example found -- you can create {target} manually[/]")

    if not config_exists(DEFAULT_DATA_DIR):
        console.print("\n[yellow]No config found. Run `glsa configure` to set up your credentials.[/]")


@main.command()
def configure() -> None:
    """Set up encrypted config with all credentials.

    \b
    Walks you through entering all required values, then encrypts
    them with a master password and saves to ~/.glsa/config.enc.

    To change your config, just run this command again.
    Set GLSA_MASTER_PASSWORD env var to skip the password prompt.
    """
    config_path = get_config_path(DEFAULT_DATA_DIR)

    if config_path.exists():
        console.print("[yellow]Existing config found. This will replace it.[/]")
        if not click.confirm("Continue?"):
            console.print("[dim]Cancelled.[/]")
            return

    console.print("\n[bold]GLSA Configuration[/]\n")
    console.print("Enter your credentials below. All values will be encrypted.\n")

    backloggd_username = click.prompt("Backloggd username")
    backloggd_password = click.prompt("Backloggd password", hide_input=True)
    steam_api_key = click.prompt("Steam API key (get one at steamcommunity.com/dev/apikey)", hide_input=True)
    steam_id = click.prompt("Steam ID (64-bit, find at steamid.io)")

    console.print("\n[dim]Optional settings (press Enter to use defaults):[/]")
    match_threshold = click.prompt("Match threshold", default=85, type=int)
    rate_limit_delay = click.prompt("Rate limit delay (seconds)", default=2.0, type=float)

    console.print("\n[bold]Set a master password to encrypt your config.[/]")
    console.print("[dim]You'll need this password each time you run glsa.[/]")
    console.print("[dim]Set GLSA_MASTER_PASSWORD env var to skip the prompt.[/]\n")

    while True:
        master_pw = click.prompt("Master password", hide_input=True)
        confirm_pw = click.prompt("Confirm master password", hide_input=True)
        if master_pw == confirm_pw:
            break
        console.print("[red]Passwords don't match. Try again.[/]")

    data = {
        "backloggd_username": backloggd_username,
        "backloggd_password": backloggd_password,
        "steam_api_key": steam_api_key,
        "steam_id": steam_id,
        "match_threshold": match_threshold,
        "rate_limit_delay": rate_limit_delay,
    }

    encrypt_config(data, master_pw, config_path)
    console.print(f"\n[green]Config saved to {config_path}[/]")
    console.print("[dim]Run `glsa login steam` and `glsa login backloggd` next.[/]")


@main.command()
@click.argument("service", type=click.Choice(["steam", "backloggd"]))
def login(service: str) -> None:
    """Open browser to log into a service (steam or backloggd)."""
    config = load_config()
    if service == "steam":
        asyncio.run(ensure_steam_login(config.browser_data_dir))
    else:
        from .backloggd_browser import ensure_backloggd_login
        asyncio.run(ensure_backloggd_login(
            config.backloggd_browser_data_dir,
            config.backloggd_username,
            config.backloggd_password,
        ))


@main.command()
@click.option("--dry-run", is_flag=True, help="Show what would change without doing it")
@click.option("--no-remove", is_flag=True, help="Only add games, never remove from Steam")
@click.option("--no-propagate", is_flag=True, help="Disable deletion propagation for this run")
@click.option("--force", "-f", is_flag=True, help="Skip confirmation prompt")
@click.option("--with-backloggd", "-b", is_flag=True,
              help="Also sync Steam-only games back to Backloggd (reuses the same plan)")
def sync(dry_run: bool, no_remove: bool, no_propagate: bool, force: bool, with_backloggd: bool) -> None:
    """Sync Backloggd wishlist to Steam wishlist."""
    config = load_config()
    snapshot = None if no_propagate else load_snapshot(config.data_dir)
    if snapshot:
        console.print(f"[dim]Loaded snapshot ({len(snapshot.synced_games)} games tracked)[/]")
    plan = compute_sync_plan(config, interactive=not force, snapshot=snapshot)
    display_sync_plan(plan)

    has_steam_changes = bool(plan.to_add or plan.to_remove or plan.to_remove_propagated)
    has_backloggd_changes = with_backloggd and bool(plan.steam_only)
    has_backloggd_removals = bool(plan.to_remove_from_backloggd)

    if not has_steam_changes and not has_backloggd_changes and not has_backloggd_removals:
        return

    # display_sync_plan says "Everything is in sync!" when no changes.
    # If we still have backloggd work queued, clarify that we're about to do that.
    if (has_backloggd_changes or has_backloggd_removals) and not has_steam_changes:
        parts = []
        if has_backloggd_changes:
            parts.append(f"push {len(plan.steam_only)} Steam-only game(s) to Backloggd")
        if has_backloggd_removals:
            parts.append(f"remove {len(plan.to_remove_from_backloggd)} game(s) from Backloggd")
        console.print(f"\n[dim]Steam wishlist is in sync — will {' and '.join(parts)}.[/]")

    if dry_run:
        console.print("\n[dim]Dry run -- no changes made.[/]")
        return

    if not force:
        if not click.confirm("\nProceed with sync?"):
            console.print("[dim]Cancelled.[/]")
            return

    execute_sync_plan(
        plan, config,
        no_remove=no_remove,
        snapshot=snapshot,
        backloggd_sync=with_backloggd or has_backloggd_removals,
    )

    if has_backloggd_changes:
        _sync_backloggd_from_plan(plan, config)


def _sync_backloggd_from_plan(plan, config) -> None:
    """Execute the Steam → Backloggd half of a sync using an already-computed plan."""
    from .backloggd_browser import search_and_add_to_wishlist

    game_names = [m.steam_name for m in plan.steam_only if m.steam_name]
    console.print(f"\n[bold]Adding {len(game_names)} Steam-only games to Backloggd...[/]")
    added = asyncio.run(
        search_and_add_to_wishlist(
            config.backloggd_browser_data_dir,
            game_names,
            config.backloggd_username,
            config.backloggd_password,
            config.rate_limit_delay,
        )
    )
    console.print(f"[green]Successfully added {len(added)}/{len(game_names)} games to Backloggd[/]")
    if len(added) < len(game_names):
        raise click.ClickException("Some Backloggd additions failed; see the run log. They will be retried.")


@main.command(name="sync-backloggd")
@click.option("--dry-run", is_flag=True, help="Show what would be added without doing it")
@click.option("--force", "-f", is_flag=True, help="Skip confirmation prompt")
def sync_backloggd(dry_run: bool, force: bool) -> None:
    """Add Steam-only wishlist games to Backloggd wishlist."""
    config = load_config()
    plan = compute_sync_plan(config)

    if not plan.steam_only:
        console.print("[bold green]No Steam-only games to add to Backloggd![/]")
        return

    console.print(f"\n[bold]Found {len(plan.steam_only)} Steam-only games to add to Backloggd:[/]")
    for m in plan.steam_only:
        console.print(f"  - {m.steam_name} (app {m.steam_app_id})")

    if dry_run:
        console.print("\n[dim]Dry run -- no changes made.[/]")
        return

    if not force:
        if not click.confirm(f"\nAdd {len(plan.steam_only)} games to Backloggd wishlist?"):
            console.print("[dim]Cancelled.[/]")
            return

    _sync_backloggd_from_plan(plan, config)


@main.command()
def status() -> None:
    """Show current state of Backloggd and Steam wishlists."""
    config = load_config()
    snap = load_snapshot(config.data_dir)
    plan = compute_sync_plan(config, snapshot=snap)

    console.print(f"\n[bold]Summary:[/]")
    console.print(f"  Backloggd wishlist games matched: {len(plan.to_add) + len(plan.already_synced)}")
    console.print(f"  Already on Steam wishlist:        {len(plan.already_synced)}")
    console.print(f"  To add to Steam:                  {len(plan.to_add)}")
    console.print(f"  To remove from Steam:             {len(plan.to_remove)}")
    console.print(f"  To remove from Steam (propagated): {len(plan.to_remove_propagated)}")
    console.print(f"  To remove from Backloggd:          {len(plan.to_remove_from_backloggd)}")
    console.print(f"  Kept (won't remove):              {len(plan.kept)}")
    console.print(f"  Skipped (not on Steam):            {len(plan.skipped)}")
    console.print(f"  Unmatched (no Steam match):        {len(plan.unmatched)}")
    console.print(f"  Steam-only (not on Backloggd):     {len(plan.steam_only)}")


@main.command(name="override")
@click.argument("game_name")
@click.argument("value")
def override_cmd(game_name: str, value: str) -> None:
    """Set a manual override for a game.

    \b
    VALUE can be:
      - A Steam app ID (e.g. 3230960) to force a match
      - "skip" or "null" to mark as not on Steam

    \b
    Examples:
      glsa override "Exodus" 3230960
      glsa override "Orbitals" skip
    """
    config = load_config()
    overrides = load_overrides(config.data_dir)

    if value.lower() in ("skip", "null", "none"):
        overrides[game_name] = None
        save_overrides(config.data_dir, overrides)
        console.print(f"[yellow]{game_name}[/] marked as not on Steam (skipped)")
    else:
        try:
            app_id = int(value)
        except ValueError:
            console.print(f"[red]Invalid value:[/] {value} -- must be a Steam app ID or 'skip'")
            raise SystemExit(1)
        overrides[game_name] = app_id
        save_overrides(config.data_dir, overrides)
        console.print(f"[green]{game_name}[/] -> Steam app {app_id}")


@main.command()
@click.argument("app_id", type=int)
def keep(app_id: int) -> None:
    """Add a Steam app ID to the keep list (never remove from wishlist).

    \b
    Example:
      glsa keep 1601580
    """
    config = load_config()
    keep_ids = load_keep_list(config.data_dir)
    keep_ids.add(app_id)
    save_keep_list(config.data_dir, keep_ids)
    console.print(f"[green]App {app_id} added to keep list[/]")


@main.command()
@click.argument("name")
def match(name: str) -> None:
    """Test fuzzy matching for a single game name."""
    from .matcher import match_games
    from .steam_api import get_steam_app_list

    config = load_config()
    steam_apps = get_steam_app_list(config.cache_dir, config.steam_api_key)
    overrides = load_overrides(config.data_dir)

    results = match_games([name], steam_apps, threshold=0, overrides=overrides)
    r = results[0]

    if r.skipped:
        console.print("[yellow]Skipped[/] (marked as not on Steam in overrides.json)")
    elif r.override:
        console.print(f"[green]Override![/] {r.steam_name} (app ID: {r.steam_app_id}) {r.store_url}")
    elif r.matched and r.ambiguous:
        console.print(f"[yellow]Ambiguous![/] {r.steam_name} has {len(r.candidates)} games:")
        for app_id in r.candidates:
            console.print(f"  https://store.steampowered.com/app/{app_id}")
        console.print("Use: glsa override \"{name}\" <app_id>")
    elif r.matched:
        console.print(f"[green]Matched![/] {r.steam_name} (app ID: {r.steam_app_id}, score: {r.score}) {r.store_url}")
    else:
        console.print(f"[yellow]Best match:[/] {r.steam_name} (score: {r.score}, below threshold {config.match_threshold})")


@main.command(name="toggle-wishlist", hidden=True)
@click.argument("game_name")
@click.option("--action", type=click.Choice(["add", "remove"]), required=True,
              help="add = ensure on wishlist, remove = ensure off wishlist")
def toggle_wishlist(game_name: str, action: str) -> None:
    """Debug: run the Backloggd wishlist API on a single game.

    Uses the same Playwright + /log/ POST path as sync, so you can iterate
    on that code without running a full sync.
    """
    from .backloggd_browser import (
        _launch_context,
        _login,
        _is_logged_in,
        _read_csrf_token,
        _set_wishlist_state,
        _wait_for_challenge_clear,
        BASE_URL,
        PAGE_TIMEOUT_MS,
    )

    config = load_config()

    async def _run() -> str:
        pw, context = await _launch_context(
            config.backloggd_browser_data_dir, headless=False
        )
        try:
            page = await context.new_page()
            await page.goto(BASE_URL, timeout=PAGE_TIMEOUT_MS)
            await _wait_for_challenge_clear(page)
            await page.wait_for_load_state("domcontentloaded")
            if not await _is_logged_in(page):
                await _login(page, config.backloggd_username, config.backloggd_password)

            csrf_token = await _read_csrf_token(page)
            console.print(f"[dim]CSRF token: {csrf_token[:16]}…[/]")

            return await _set_wishlist_state(
                page, game_name, desired=(action == "add"), csrf_token=csrf_token
            )
        finally:
            await context.close()
            await pw.stop()

    result = asyncio.run(_run())
    color = "green" if result in ("added", "removed", "already", "not_on_wishlist") else "red"
    console.print(f"[{color}]Result: {result}[/]")


@main.command()
@click.option("--time", "-t", default="09:00", help="Daily run time in HH:MM (24h). Default: 09:00")
def schedule(time: str) -> None:
    """Set up daily auto-sync via Windows Task Scheduler.

    \b
    Creates a scheduled task that runs both syncs daily:
      - Backloggd -> Steam (glsa sync --force)
      - Steam -> Backloggd (glsa sync-backloggd --force)

    \b
    The task runs even if your PC was off at the scheduled time
    (it catches up as soon as you're back online).

    \b
    Requirements:
      - GLSA_MASTER_PASSWORD must be set as a system/user env var
      - Steam and Backloggd must be logged in (sessions persist)

    \b
    Examples:
      glsa schedule              Run daily at 09:00 (default)
      glsa schedule --time 14:00 Run daily at 2pm
    """
    from .scheduler import create_scheduled_task, get_task_status

    # Validate time format
    try:
        h, m = time.split(":")
        if not (0 <= int(h) <= 23 and 0 <= int(m) <= 59):
            raise ValueError
    except (ValueError, AttributeError):
        console.print(f"[red]Invalid time format:[/] {time} -- use HH:MM (e.g. 09:00, 14:30)")
        raise SystemExit(1)

    # Check GLSA_MASTER_PASSWORD is set
    import os
    if not os.getenv("GLSA_MASTER_PASSWORD"):
        console.print("[yellow]Warning:[/] GLSA_MASTER_PASSWORD env var is not set.")
        console.print("The scheduled task needs it to decrypt your config.")
        console.print("Set it as a permanent user env var:")
        console.print('  [dim]setx GLSA_MASTER_PASSWORD "your_password"[/]')
        if not click.confirm("\nContinue anyway?"):
            return

    success, msg = create_scheduled_task(time)
    if success:
        console.print(f"[green]{msg}[/]")
        console.print("\n[dim]The task will:[/]")
        console.print("  - Run daily, catching up if your PC was off")
        console.print("  - Only run when connected to the internet")
        console.print("  - Time out after 1 hour")
        console.print("\n[dim]View in Task Scheduler or run: schtasks /Query /TN GLSA_DailySyncBackloggdToSteam[/]")

        # Show current status
        exists, info = get_task_status()
        if exists and info:
            console.print(f"\n  Next run: {info.get('Next Run Time', 'unknown')}")
    else:
        console.print(f"[red]{msg}[/]")


@main.command()
def unschedule() -> None:
    """Remove the daily auto-sync scheduled task."""
    from .scheduler import delete_scheduled_task

    success, msg = delete_scheduled_task()
    if success:
        console.print(f"[green]{msg}[/]")
    else:
        console.print(f"[yellow]{msg}[/]")


@main.group()
def snapshot() -> None:
    """Manage the sync snapshot (used for deletion propagation)."""
    pass


@snapshot.command(name="show")
def snapshot_show() -> None:
    """Display current snapshot contents."""
    config = load_config()
    snap = load_snapshot(config.data_dir)
    if not snap:
        console.print("[dim]No snapshot found. Run a sync to create one.[/]")
        return
    console.print(f"[bold]Snapshot[/] ({len(snap.synced_games)} games)")
    console.print(f"  Last updated: {snap.timestamp}")
    for app_id, entry in sorted(snap.synced_games.items(), key=lambda x: x[1].steam_name.lower()):
        console.print(f"  {entry.steam_name} (app {app_id})")


@snapshot.command(name="reset")
def snapshot_reset() -> None:
    """Delete snapshot to start fresh (next sync won't propagate deletions)."""
    config = load_config()
    snap_path = Path(config.data_dir) / "snapshot.json"
    if snap_path.exists():
        snap_path.unlink()
        console.print("[green]Snapshot deleted. Next sync will behave like a first run.[/]")
    else:
        console.print("[dim]No snapshot found.[/]")


@snapshot.command(name="forget")
@click.argument("app_id", type=int)
def snapshot_forget(app_id: int) -> None:
    """Remove a game from the snapshot (prevents deletion propagation for it)."""
    config = load_config()
    snap = load_snapshot(config.data_dir)
    if not snap:
        console.print("[dim]No snapshot found.[/]")
        return
    if app_id in snap.synced_games:
        name = snap.synced_games[app_id].steam_name
        del snap.synced_games[app_id]
        save_snapshot(config.data_dir, snap)
        console.print(f"[green]Removed {name} (app {app_id}) from snapshot[/]")
    else:
        console.print(f"[dim]App {app_id} not in snapshot[/]")

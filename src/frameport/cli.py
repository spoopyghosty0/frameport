"""FramePort command line. Same operations as the GUI (for automation and headless use).
Exit codes: 0 done, 1 something failed, 2 wrong usage, 10 (`update --check`) a newer version exists.
Errors are one line on stderr; FRAMEPORT_DEBUG=1 shows the traceback.

    frameport tools install                      # portable Java + OVRPort + apksigner
    frameport scan "<folder with game dumps>"    # analyze + suggest recipes
    frameport list | show <pkg> | patches
    frameport rename <pkg> "<new name>"         # the name in the library and in Steam (--reset: automatic)
    frameport recipe <pkg> --enable frame.nodebug --set scale=1.2
    frameport build <pkg>|--all
    frameport frame discover | pair | info --frame steamos@frame.local
    frameport install <pkg> --frame steamos@frame.local [--apk-only]
    frameport test <pkg> --frame ...             # headless launch + triage
    frameport session <pkg> [--apply]            # triage the last play session (crashes, fps, focus dips)
    frameport frame send <files> --dest videos   # copy files to the Frame (where every game sees them)
    frameport frame proton [--install]           # Proton on the Frame, for PC VR games
    frameport install rift.<game> --to pc|frame  # PC VR games: this PC (Steam) or the Frame (Proton)
    frameport pc info                            # Windows Steam / SteamVR / Revive on this PC
    frameport parity --known-good <PATCHED dir>  # rebuild everything and diff against known-good APKs
    frameport diag collect <pkg>|--all [--no-frame]  # redacted diagnostics zip (attach it to a GitHub issue)
    frameport diag inspect <zip>                 # re-triage a diagnostics zip (no game files or Frame needed)
    frameport diag report <pkg>                  # zip + prefilled GitHub problem report
    frameport share-recipe <pkg> --status works  # prefilled GitHub issue submitting a working recipe
    frameport open-link "<install link>"         # FrameDrop button / frameport:// link: download, add, install
    frameport link-updates [--install]           # newer versions of games installed from install links
    frameport saves backup <pkg>|--all           # Quest games' saves from the Frame to this PC (list, restore, undo)
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Optional

import typer

from . import pipeline
from .core import library
from .core.events import printing_reporter
from .patches import base

FRAME_HELP = "the Frame as user@host (default: the remembered Frame)"
ALL_HELP = "every game in the library"
JSON_HELP = "print JSON"

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Run Quest games, PC VR games, Android and Linux apps on the Steam Frame.",
                  epilog="Exit codes: 0 done, 1 something failed, 2 wrong usage, 10 (update --check) a newer version "
                         "exists. The GUI is frameport-gui.")
tools_app = typer.Typer(help="Manage the portable toolchain.")
frame_app = typer.Typer(help="Find and connect to a Steam Frame.")
pc_app = typer.Typer(help="This PC as a target for PC VR games (Steam and SteamVR; Revive for Oculus games).")
diag_app = typer.Typer(help="Diagnostics bundles and problem reports.")
saves_app = typer.Typer(help="Back up Quest games' saves from the Frame to this PC and restore them.")
app.add_typer(tools_app, name="tools")
app.add_typer(saves_app, name="saves")
app.add_typer(frame_app, name="frame")
app.add_typer(pc_app, name="pc")
app.add_typer(diag_app, name="diag")


def _show_version(value: bool):
    if value:
        from . import __version__

        typer.echo(f"FramePort {__version__}")
        raise typer.Exit()


@app.callback()
def _setup(ctx: typer.Context,
           version: bool = typer.Option(False, "--version", is_eager=True, callback=_show_version,
                                        help="show the FramePort version and exit")):
    from .core import applog

    applog.setup("cli")
    if ctx.invoked_subcommand != "update":
        _update_hint()


def _update_hint() -> None:
    """At most once a day: a one-line note when a newer FramePort release exists. Never waits for the network: it
    reads what the last check cached and refreshes a stale cache in the background for next time."""
    import threading
    import time

    from . import updates

    if updates.checks_disabled():
        return
    age = updates.cache_age()
    if age is None or age > updates.CHECK_EVERY:
        threading.Thread(target=updates.refresh_cache, daemon=True).start()
        from .recommend import catalog as _catalog

        threading.Thread(target=_catalog.refresh_remote, daemon=True).start()  # confirmed configs from GitHub main
    up = updates.cached_update()
    today = time.strftime("%Y-%m-%d")
    if up and library.setting("update.cli_hint") != today:
        library.set_setting("update.cli_hint", today)
        typer.echo(f"FramePort {up.version} is available (you have {_version()}): run \"frameport update\"", err=True)


def _version() -> str:
    from . import __version__

    return __version__


@app.command("update")
def update_cmd(check: bool = typer.Option(False, "--check", help="only say whether a newer version exists"),
               yes: bool = typer.Option(False, "--yes", "-y", help="don't ask before updating")):
    """Update FramePort to the latest release (the app, a `uv tool`/pip install, or a source checkout)."""
    import subprocess

    from . import updates

    up = updates.check(force=True)
    if not up:
        typer.echo(f"FramePort {_version()} is the latest version.")
        return
    typer.echo(f"FramePort {up.version} is available (you have {_version()}). {up.page}")
    notes = [line for line in up.notes.strip().splitlines()][:25]
    if notes:
        typer.echo("\n" + "\n".join("  " + line for line in notes) + "\n")
    if check:
        raise typer.Exit(10)  # scripts: 10 = an update is available
    kind = updates.install_kind()
    if kind == "source" and updates.source_is_dirty():
        typer.echo("This source checkout has uncommitted changes: commit or stash them first.", err=True)
        raise typer.Exit(1)
    if not yes and not typer.confirm(f"Update now ({kind})?", default=True):
        raise typer.Exit()
    if kind == "bundle":
        rep = printing_reporter()
        app_dir = updates.prepare(up, rep)
        updates.apply(app_dir, relaunch=False)
        typer.echo(f"FramePort {up.version} installs as soon as this command exits.")
        return
    cmds = updates.upgrade_commands(up, kind)
    if kind == "wheel" and sys.platform == "win32":
        # the running frameport.exe can't be replaced while it runs: finish the upgrade right after this exits
        line = " && ".join(subprocess.list2cmdline(c) for c in cmds)
        updates.spawn_hidden(["cmd", "/c", f"ping -n 3 127.0.0.1 >nul && {line}"])
        typer.echo(f"Updating to FramePort {up.version} in the background: run `frameport --version` in a few seconds.")
        return
    for cmd in cmds:
        typer.echo("$ " + " ".join(cmd))
        if subprocess.call(cmd, timeout=updates.UPGRADE_TIMEOUT, env=updates.upgrade_env()):
            typer.echo("Update failed.", err=True)
            raise typer.Exit(1)
    typer.echo(f"Updated to FramePort {up.version}.")


def _target(frame: Optional[str], password: Optional[str] = None, to: str = "frame"):
    if to == "pc":
        from .targets.pc_revive import PcReviveTarget

        return PcReviveTarget()
    if to != "frame":
        raise typer.BadParameter("--to must be 'frame' or 'pc'")
    from .frame.connection import parse_target, saved_targets
    from .targets.frame_lepton import FrameLeptonTarget

    if frame:
        t = parse_target(frame)
    else:
        saved = saved_targets()
        if not saved:
            raise typer.BadParameter("no Frame given and none remembered; use --frame steamos@<host>")
        t = saved[0]
    return FrameLeptonTarget(t, password).connect()


def _pkgs(package: Optional[str], all_: bool) -> list[str]:
    if all_:
        return [g["package"] for g in library.games()]
    if not package:
        raise typer.BadParameter("give a package or --all")
    matches = [g["package"] for g in library.games()
               if package.lower() in (g["package"] + " " + (g.get("title") or "")).lower()]
    if package in [g["package"] for g in library.games()]:
        return [package]
    if len(matches) != 1:
        if not matches:
            raise typer.BadParameter(f"no game in the library matches {package!r} (see frameport list)")
        raise typer.BadParameter(f"{package!r} matches {len(matches)} games: {', '.join(matches[:5])}"
                                 + (" …" if len(matches) > 5 else ""))
    return matches


# ------------------------------------------------------------------------------------------ tools
@tools_app.command("status")
def tools_status(check_latest: bool = typer.Option(False, "--latest", help="also look up the newest versions")):
    """Which tools FramePort has (Java runtime, OVRPort, apksigner, Revive)."""
    from .tools import toolchain

    for s in toolchain.status(check_latest):
        latest = f" (latest {s.latest})" if s.latest else ""
        state = "installed" if s.installed else "missing"
        typer.echo(f"{s.name:10} {state:9} {s.version or '-'}{latest}  {s.path or ''}")


@tools_app.command("install")
def tools_install(update: bool = typer.Option(False, help="update to the newest versions"),
                  revive: bool = typer.Option(False, help="also install Revive (for Oculus PC VR games)")):
    """Download the tools FramePort needs into its own folder (nothing is installed system-wide)."""
    from .tools import overport as ov
    from .tools import toolchain

    for s in toolchain.ensure_all(update=update, optional=revive):
        if s.optional and not s.installed:
            continue
        typer.echo(f"{s.name:10} {s.version}  {s.path}")
    from .patches import overport as op

    added = op.refresh(ov.list_patches)
    if added:
        typer.echo("new OVRPort patches: " + ", ".join(added))


@tools_app.command("import-keys")
def tools_import_keys(dirs: list[Path] = typer.Argument(..., help="folders with <package>.keystore files")):
    """Import existing per-package signing keystores (keeps updates installable over existing installs)."""
    from .tools import overport as ov

    typer.echo(f"imported {ov.import_keystores(*dirs)} keystore(s) into {ov.workspace() / 'signatures'}")


# ------------------------------------------------------------------------------------------ library
@app.command()
def scan(path: Path = typer.Argument(..., help="a folder with game backups (APKs, app bundles or PC VR game "
                                     "folders), an APK or an app bundle (.xapk/.apks/.apkm/.apkx)")):
    """Find games under PATH, analyze them and suggest patches. A folder is remembered for `frameport rescan`
    (`frameport folders` lists them). Games of the library found here after a move get their new place."""
    from .core import folders

    if path.is_dir():
        folders.remember(path)
    _scan(path, only_new=False)


def _scan(path: Path, only_new: bool) -> None:
    rep = printing_reporter(verbose=False)
    report = pipeline.ScanReport()
    for g in pipeline.add_path(path, rep, only_new=only_new, report=report):
        r = g["recipe"]
        typer.echo(f"{g['package']:40} {g.get('title', '')[:34]:34} {r['status']:11} {r['source']}")
        for warning in pipeline.analysis_warnings(g):
            typer.echo(f"  ! {warning}")
    labels = {"moved": "moved here (location updated)", "updated": "another version here: now used",
              "other_version": "another version here: left alone (frameport new-version <package> <path>)",
              "other_copy": "another copy here: the library keeps its own"}
    for kind, label in labels.items():
        for item in getattr(report, kind):
            typer.echo(f"{item['package']:40} {item['title'][:34]:34} {label}: {item['path']}")
    if report.moved:
        typer.echo(f"Updated the location of {len(report.moved)} game(s)")


@app.command()
def rescan():
    """Scan the library folders again (`frameport folders`) for new games and for games that moved there."""
    from .core import folders

    roots = folders.rescan_roots()
    if not roots:
        typer.echo("no folders to rescan yet: frameport scan <folder> or frameport folders --add <folder>")
        return
    for root in roots:
        typer.echo(f"== {root}")
        _scan(Path(root), only_new=True)


@app.command()
def folders(add: list[Path] = typer.Option([], "--add", help="a folder to scan from now on (repeatable)"),
            remove: list[Path] = typer.Option([], "--remove", help="stop scanning this folder; its games stay in "
                                                                  "the library (repeatable)"),
            as_json: bool = typer.Option(False, "--json", help=JSON_HELP)):
    """The library folders `frameport rescan` (and the GUI's Rescan folders) look in: status, add, remove."""
    import dataclasses
    import json

    from .core import folders as lib_folders

    for p in add:
        try:
            lib_folders.add(p)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
        typer.echo(f"added {p}")
    for p in remove:
        if lib_folders.remove(p):
            typer.echo(f"removed {p} (its games stay in the library)")
        else:
            typer.echo(f"{p} isn't a library folder", err=True)
            raise typer.Exit(1)
    status = lib_folders.status()
    if as_json:
        typer.echo(json.dumps([dataclasses.asdict(s) for s in status], indent=1))
        return
    if not status:
        typer.echo("no library folders yet (frameport scan <folder> or frameport folders --add <folder>)")
    for s in status:
        typer.echo(f"{'ok' if s.exists else 'MISSING':8} {s.games:4} game(s)  {s.path}")


@app.command("catalog-update")
def catalog_update():
    """Fetch confirmed game recipes from the repo's main branch now (normally automatic, every 6 h)."""
    from .recommend import catalog

    n = catalog.refresh_remote(force=True)
    st = catalog.remote_status()
    typer.echo(f"{n} recipe(s) downloaded; {st['entries']} on GitHub main")
    for pkg, why in sorted(st["skipped"].items()):
        typer.echo(f"  skipped {pkg}: {why}")
    from .validate import triage

    for sid, why in sorted(triage.skipped().items()):
        typer.echo(f"  skipped triage signature {sid}: {why}")


@app.command("youtube-8k")
def youtube_8k(action: str = typer.Argument(..., help="on, off or status (codec-on / codec-off: only the codec)"),
               frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """YouTube VR's optional 8K mode (experimental): the 8K patch, a YouTube update and the 8K video codec, which
    every game on the Frame shares. YouTube VR must be installed first."""
    from . import youtube8k as y8

    if action not in ("on", "off", "status", "codec-on", "codec-off"):
        raise typer.BadParameter("on, off, status, codec-on or codec-off")
    if action != "status" and not library.game(y8.YOUTUBE):
        raise typer.BadParameter(f"{y8.YOUTUBE} isn't in the library: add and install YouTube VR first")
    target = _target(frame)
    if action == "status":
        typer.echo(y8.describe(target.frame.agent("video_codec_status", ensure=False)))
        return
    typer.echo(y8.switch(action in ("on", "codec-on"), target, printing_reporter(False),
                         codec_only=action.startswith("codec-")))
    if action == "on":
        typer.echo("8K is on. Start YouTube VR on the Frame; 8K videos offer 4320p in the quality menu.")
    elif action == "off":
        typer.echo("8K is off. YouTube VR is back to the normal setup (up to 4K60).")


@app.command("link-updates")
def link_updates(install: bool = typer.Option(False, "--install", help="download the updates and install them on "
                                                                      "the Frame (asks first unless --yes)"),
                 yes: bool = typer.Option(False, "--yes", "-y", help="don't ask before downloading"),
                 frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Check games installed from install links for newer versions (compared with the version the manifest named, else
    the installed APK's own; the GUI checks at start, every 6 h, and on the game page's "Check for updates")."""
    from . import deeplink

    pkgs = pipeline.check_link_updates(force=True, reporter=printing_reporter())
    if not pkgs:
        typer.echo("all games from install links are up to date")
        return
    for pkg in pkgs:
        g = library.game(pkg)
        typer.echo(f"{pkg}: {pipeline.link_installed_version(g) or '?'} -> {g['link_update']['version']}"
                   f"  ({g['link']['source']})")
    if not install or not (yes or typer.confirm(f"Download and install {len(pkgs)} update(s)?")):
        return
    target = _target(frame)
    for pkg in pkgs:
        g = library.game(pkg)
        m = deeplink.check_update(g["link"], pipeline.link_installed_version(g))
        if not m:
            continue
        rep = printing_reporter(verbose=False)
        g = pipeline.add_from_link(m, deeplink.download(m, rep), rep, icon=deeplink.fetch_icon(m))
        if not pipeline.build_game(g["package"], rep)["ok"]:
            typer.echo(f"{pkg}: the game didn't pass its checks", err=True)
            continue
        pipeline.install_game(g["package"], target, rep)
        typer.echo(f"updated {pkg} to {m.version} on {target.label}")


@app.command("add-linux")
def add_linux(path: Path = typer.Argument(..., help="an arm64 AppImage, a folder, or a .zip/.tar.gz with the app"),
              exe: Optional[str] = typer.Option(None, help="the program to start (relative to the app's folder)")):
    """Add a native arm64 Linux app to the library (installed on the Frame as it is, with a Steam shortcut)."""
    try:
        g = pipeline.add_linux_app(path, printing_reporter(verbose=False), exe=exe)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    extra = g["analysis"]["extra"]
    typer.echo(f"{g['package']:40} {g.get('title', '')[:34]:34} program {extra['exe']}"
               f"{' (AppImage)' if extra['appimage'] else ''}{' VR' if extra['openxr'] else ''}")


@app.command("open-link")
def open_link(link: str = typer.Argument(..., help="an \"Install with FrameDrop\" button's address, a framedrop:// "
                                                   "or frameport:// link, a manifest (.json) or an APK/zip/exe URL"),
              yes: bool = typer.Option(False, "--yes", "-y", help="don't ask before downloading"),
              no_install: bool = typer.Option(False, help="only download and add to the library"),
              frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
              gui: bool = typer.Option(False, help="hand the link to the GUI (started if it isn't running)")):
    """Install from a link (FrameDrop's button protocol): download, add to the library, install on the Frame."""
    from . import deeplink

    if gui:
        from . import urlhandler

        urlhandler.drop_link(link)
        if not urlhandler.app_running():
            import subprocess

            subprocess.Popen(urlhandler.start_command(), start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        typer.echo("handed to the FramePort window")
        return
    try:
        req = deeplink.parse(link)
        if req.demo:  # the homepage's example button: nothing to fetch or install
            typer.echo("This is FramePort's demo link (the example button on frameport.app): FramePort receives it; "
                       "nothing is downloaded or installed.")
            return
        m = deeplink.fetch_manifest(req)
    except deeplink.LinkError as exc:
        raise typer.BadParameter(str(exc)) from None
    typer.echo(f"{m.name}  (from {m.host or m.source})")
    if m.description:
        typer.echo(f"  {m.description[:400]}")
    for f in m.files:
        size = deeplink.head_size(f.url)
        typer.echo(f"  {f.filename}  {f.kind or 'other'}"
                   f"{f'  {size / 2**20:.0f} MiB' if size else ''}  {'sha256 checked' if f.sha256 else 'no checksum'}")
    if not yes and not typer.confirm("Only install software from sites you trust. Download and install it?"):
        raise typer.Exit(1)
    rep = printing_reporter(verbose=False)
    path = deeplink.download(m, rep)
    g = pipeline.add_from_link(m, path, rep, icon=deeplink.fetch_icon(m))
    pkg = g["package"]
    typer.echo(f"added {pkg} ({g.get('title')})")
    if no_install:
        return
    target = _target(frame)
    info = pipeline.build_game(pkg, rep)
    if not info["ok"]:
        typer.echo(f"{pkg}: the game didn't pass its checks", err=True)
        raise typer.Exit(1)
    pipeline.install_game(pkg, target, rep)
    typer.echo(f"installed {pkg} on {target.label}")


@app.command("list")
def list_games():
    """The games in the library."""
    for g in library.games():
        a = g["analysis"]
        built = "built" if g.get("build", {}).get("ok") else ("build-failed" if g.get("build") else "")
        typer.echo(f"{g['package']:40} {(g.get('title') or '')[:30]:30} {a['engine']:6} {a['xr']:12} "
                   f"{g['recipe']['status']:11} {built}")


@app.command()
def show(package: str, as_json: bool = typer.Option(False, "--json", help=JSON_HELP),
         all_: bool = typer.Option(False, "--all", help="also list patches that don't apply to this game")):
    """A game's analysis and recipe (its patches, with the reason for each)."""
    [pkg] = _pkgs(package, False)
    g = library.game(pkg)
    if as_json:
        typer.echo(json.dumps(g, indent=1, default=str))
        return
    a, r = g["analysis"], g["recipe"]
    typer.echo(f"{g.get('title')}  ({pkg} {a['version']})\n  engine {a['engine']}, XR {a['xr']}, {a['graphics']}, "
               f"ABIs {', '.join(a['abis'])}, direct VrApi: {a['direct_vrapi']}")
    typer.echo(f"  status: {r['status']}  recipe source: {r['source']}  {r['notes']}")
    for warning in pipeline.analysis_warnings(g):
        if warning not in r["notes"]:
            typer.echo(f"  ! {warning}")
    from .recommend.engine import visible_patches

    shown, hidden = visible_patches(library.analysis_from_dict(a), library.recipe_from_dict(r))
    for p in (shown + hidden if all_ else shown):
        on = p.id in r["patches"]
        params = r["patches"].get(p.id) or {}
        typer.echo(f"  [{'x' if on else ' '}] {p.id:36} {p.title}{'  ' + json.dumps(params) if params else ''}"
                   f"{'  — ' + r['reasons'][p.id] if on and p.id in r.get('reasons', {}) else ''}")
    for pid, fix in ((g.get("build") or {}).get("superseded") or {}).items():
        typer.echo(f"  last build left out {pid}: fixed upstream ({fix})")
    if hidden and not all_:
        typer.echo(f"  ({len(hidden)} patches hidden as not relevant for this game; --all to list them)")
    if r.get("alt_patches"):
        which = "alt" if r["use_alt"] else "primary"
        typer.echo(f"  alternate build adds: {', '.join(r['alt_patches'])}  (installed: {which})")


@app.command()
def rename(package: str = typer.Argument(..., help="the game (package or part of its title)"),
           title: Optional[str] = typer.Argument(None, help="the new name"),
           reset: bool = typer.Option(False, "--reset", help="back to FramePort's own name (store or APK name)"),
           sync: bool = typer.Option(True, "--sync/--no-sync",
                                     help="also rename it in Steam where it's installed (Steam restarts once)"),
           frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Rename a game in the library and in Steam. The name is kept from then on (scans and store lookups don't
    change it); its Steam entry keeps its id, so Play, artwork and saves stay."""
    [pkg] = _pkgs(package, False)
    if reset == bool(title):
        raise typer.BadParameter("give a new name or --reset")
    if not reset and not pipeline.clean_title(title):
        raise typer.BadParameter("the new name is empty")
    before = library.game(pkg).get("title")
    g = pipeline.rename_game(pkg, None if reset else title)
    typer.echo(f"{pkg}: {before} -> {g['title']}" + ("" if g.get("title_locked") else " (automatic name)"))
    if g["title"] == before or not sync:
        if g.get("steam_name_stale"):
            typer.echo("The Frame's Steam library keeps the old name until `frameport rename` runs with --sync or "
                       "the game is installed again.")
        return
    from .targets.base import PC_LABEL

    rep = printing_reporter(verbose=False)
    installs = g.get("installs") or {}
    if any(w != PC_LABEL for w in installs):
        try:
            pipeline.sync_title(pkg, _target(frame), rep)
        except Exception as exc:  # noqa: BLE001 - the library name is saved either way
            typer.echo(f"Steam on the Frame wasn't renamed ({exc}); run this again when the Frame is reachable.",
                       err=True)
    if g.get("kind") == "rift":
        from .targets.pc_revive import local_installs

        if pkg in local_installs():
            pipeline.sync_title(pkg, _target(None, to="pc"), rep)


@app.command("new-version")
def new_version(package: str = typer.Argument(..., help="the game (package or part of its title)"),
                path: Path = typer.Argument(..., exists=True, help="the newer version: an APK or app bundle "
                                            "(Quest/Android games), an AppImage/archive/folder (Linux apps) or "
                                            "the game folder (PC VR)")):
    """Point a game at a newer version of it (GitHub #161). Its name, artwork, tags and your own recipe stay; install
    it again (frameport install) to update it on the Frame."""
    [pkg] = _pkgs(package, False)
    try:
        res = pipeline.replace_source(pkg, path, printing_reporter(verbose=False))
    except pipeline.WrongPackage as exc:
        raise typer.BadParameter(f"that APK is a different app: {exc}") from None
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    g = res["entry"]
    typer.echo(f"{pkg}: now {path}" + (f" (program {g.get('exe')})" if g.get("kind") in ("rift", "linux") else ""))
    if res.get("older"):
        typer.echo("Heads-up: that APK is an older version than the one before.", err=True)
    if res.get("different"):
        typer.echo(f"Heads-up: {res.get('name')} looks like a different app than {g.get('title')}.", err=True)
    if g.get("kind") == "rift" and g.get("exe_confirmed") is False:
        typer.echo(f"More than one program could start it; FramePort picked {g.get('exe')}. Another one: "
                   f"frameport recipe {pkg} --exe <program>", err=True)


@app.command()
def patches():
    """List every available patch."""
    for p in base.all_patches():
        flag = " (experimental)" if p.experimental else ""
        typer.echo(f"{p.category:8} {p.id:36} {p.title}{flag}")


def _patch_param(assignment: str) -> tuple[str, str, object]:
    """Parse PATCH.KEY=VALUE for recipe patch parameters (not adapter settings)."""
    left, separator, raw = assignment.partition("=")
    if not separator or "." not in left:
        raise typer.BadParameter("patch parameters use PATCH.KEY=VALUE")
    patch_id, key = left.rsplit(".", 1)
    patch = base.get(patch_id)
    param = next((item for item in patch.params if item.key == key), None)
    if not param:
        raise typer.BadParameter(f"{patch_id} has no parameter {key}")
    try:
        if param.kind == "int":
            value: object = int(raw)
        elif param.kind == "float":
            value = float(raw)
        elif param.kind == "bool":
            if raw.lower() not in ("1", "0", "true", "false", "yes", "no", "on", "off"):
                raise ValueError
            value = raw.lower() in ("1", "true", "yes", "on")
        else:
            value = raw
    except ValueError:
        raise typer.BadParameter(f"{patch_id}.{key} expects {param.kind}") from None
    return patch_id, key, value


@app.command()
def recipe(package: str, enable: list[str] = typer.Option([], "--enable", help="patch id to turn on (repeatable)"),
           disable: list[str] = typer.Option([], "--disable", help="patch id to turn off (repeatable)"),
           set_: list[str] = typer.Option([], "--set", help="adapter setting key=value"),
           param: list[str] = typer.Option([], "--param", help="patch parameter PATCH.KEY=VALUE (repeatable)"),
           use_alt: Optional[bool] = typer.Option(None, "--use-alt/--no-alt", help="install the alternate build"),
           reset: bool = typer.Option(False, help="start again from the suggested recipe"),
           as_is: Optional[bool] = typer.Option(None, "--as-is/--patch", help="install unchanged (already patched)"),
           exe: Optional[str] = typer.Option(None, help="PC VR games: the program that starts the game (relative)"),
           from_: Optional[str] = typer.Option(None, "--from", help="use this catalog entry's recipe (its package "
                                               "id), e.g. for a repack with another package id"),
           find: Optional[str] = typer.Option(None, help="list catalog recipes matching a name or package id (\"\" = "
                                              "the game's name), for --from")):
    """Change a game's patch selection."""
    [pkg] = _pkgs(package, False)
    if find is not None:
        matches = pipeline.catalog_choices(pkg, find or None, limit=15)
        if not matches:
            typer.echo("No catalog recipe matches.")
        for _, e in matches:
            typer.echo(f"{e.package:44} {e.status:11} {e.engine or '?':8} {e.tested_version or '':14} {e.title}")
        return
    if from_:
        try:
            pick = pipeline.apply_catalog_recipe(pkg, from_)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
        for w in pick.warnings:
            typer.echo(f"Heads-up: {w}", err=True)
        if pick.dropped:
            typer.echo(f"Left out (can't apply to this game): {', '.join(pick.dropped)}", err=True)
    r = pipeline.reset_recipe(pkg) if reset else library.recipe_from_dict(library.game(pkg)["recipe"])
    for pid in enable:
        base.get(pid)
        r.patches.setdefault(pid, {})
        r.reasons[pid] = "Enabled by user."
    for pid in disable:
        r.patches.pop(pid, None)
    for kv in set_:
        k, _, v = kv.partition("=")
        r.patches[f"adapter.{k}"] = {"value": float(v) if "." in v else int(v)}
    for assignment in param:
        patch_id, key, value = _patch_param(assignment)
        r.patches.setdefault(patch_id, {})[key] = value
        r.reasons[patch_id] = "Enabled by user."
    if use_alt is not None:
        r.use_alt = use_alt
    if as_is is not None:
        r.as_is = as_is
        if library.game(pkg).get("kind") == "rift":
            r.patches.pop("pcvr.revive", None) if as_is else r.patches.setdefault("pcvr.revive", {})
    if exe:
        pipeline.set_exe(pkg, exe)
        r = library.recipe_from_dict(library.game(pkg)["recipe"])
    r.source = "user" if (enable or disable or set_ or param or use_alt is not None or as_is is not None) else r.source
    pipeline.set_recipe(pkg, r)
    show(pkg)


# ------------------------------------------------------------------------------------------ build / install / test
@app.command()
def build(package: Optional[str] = typer.Argument(None), all_: bool = typer.Option(False, "--all", help=ALL_HELP),
          outdir: Optional[Path] = typer.Option(None, help="where to write the APKs (default: FramePort's data)"),
          verbose: bool = typer.Option(False, help="print every step")):
    """Patch and sign (primary + alternate build when the recipe has one)."""
    failed = []
    for pkg in _pkgs(package, all_):
        rep = printing_reporter(verbose)
        try:
            info = pipeline.build_game(pkg, rep, outdir / pkg if outdir and all_ else outdir)
            typer.echo(f"{pkg}: {'OK' if info['ok'] else 'CHECKS FAILED'} -> {info.get('apk') or 'ready (Rift game)'}")
            if not info["ok"]:
                failed.append(pkg)
        except Exception as exc:  # noqa: BLE001
            typer.echo(f"{pkg}: FAILED {exc}", err=True)
            failed.append(pkg)
    raise typer.Exit(1 if failed else 0)


@app.command()
def install(package: Optional[str] = typer.Argument(None), all_: bool = typer.Option(False, "--all", help=ALL_HELP),
            frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
            password: Optional[str] = typer.Option(None, help="the Frame's password (first connection only)"),
            apk_only: bool = typer.Option(False, help="reuse game data already on the Frame"),
            force: bool = typer.Option(False, help="rebuild and reinstall even if the Frame is already current"),
            no_library: bool = typer.Option(False, help="don't add to the Steam library now"),
            to: str = typer.Option("frame", help="frame, or pc (PC VR games only: install on this PC)"),
            apk: Optional[Path] = typer.Option(None, help="install this APK instead of the last build (one game; "
                                                          "for example a test build signed with the game's key)"),
            dest: Optional[str] = typer.Option(None, help="drive for new installs: 'internal' or a drive's path from "
                                                          "'frameport frame drives' (default: the app's setting); "
                                                          "installed games stay where they are")):
    """Install games on the Frame (or PC VR games on this PC) and add them to the Steam library."""
    target = _target(frame, password, to)
    if dest is not None and hasattr(target, "dest"):
        target.dest = "" if dest == "internal" else dest
    pkgs = _pkgs(package, all_)
    if apk and len(pkgs) != 1:
        raise typer.BadParameter("--apk needs exactly one game")
    shortcuts = []
    for pkg in pkgs:
        if not apk_only and pipeline.missing_obb(library.game(pkg) or {}):
            typer.echo(f"{pkg}: warning: " + pipeline.MISSING_OBB_NOTE.format(package=pkg), err=True)
        result = pipeline.install_game(pkg, target, printing_reporter(False), apk_only,
                                       add_to_library=False, apk=apk, force=force)
        if result.get("shortcut_required", True):
            shortcuts.append(pkg)
    if not no_library and shortcuts:
        target.add_to_library(shortcuts, printing_reporter(False))


@app.command()
def test(package: Optional[str] = typer.Argument(None), all_: bool = typer.Option(False, "--all", help=ALL_HELP),
         frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
         seconds: int = typer.Option(45, help="how long the game runs before it's stopped"),
         to: str = typer.Option("frame", help="frame, or pc (PC VR games installed on this PC)")):
    """Headless launch test on the Frame (or this PC) and log triage."""
    target = _target(frame, to=to)
    installed = {g["package"] for g in target.installed()}
    for pkg in _pkgs(package, all_):
        if pkg not in installed:
            typer.echo(f"{pkg}: not installed on {target.label}", err=True)
            continue
        s = pipeline.test_game(pkg, target, printing_reporter(False), seconds)
        typer.echo(f"{pkg}: {s['state']} ({s['verdict']}) furthest: {s['milestone']}"
                   + (f"; suggestions: {', '.join(s['suggestions'])}" if s["suggestions"] else ""))


@app.command()
def session(package: str = typer.Argument(..., help="the game (package or part of its title)"),
            frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
            apply: bool = typer.Option(False, "--apply", help="apply the suggested fixes (FrameBridge settings are "
                                       "written on the Frame at once; other patches need `frameport install`)")):
    """Triage the game's last play session on the Frame: crashes, frame rate, focus dips, and what to try."""
    target = _target(frame)
    for pkg in _pkgs(package, False):
        s = pipeline.triage_session(pkg, target)
        if not s:
            typer.echo(f"{pkg}: no play session on the Frame yet")
            continue
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(s.get("ended") or s.get("start") or 0))
        fps = s.get("fps") or {}
        typer.echo(f"{pkg}: session ended {when}" + (" (still running)" if not s.get("ended") else "")
                   + (f"; median {fps['median']:g} fps, below {fps['target']} Hz {fps['slow_share']:.0%} of the time"
                      if fps else "; no frames logged") + f"; {s.get('focus_dips', 0)} focus dips")
        for f in s["findings"]:
            typer.echo(f"  {f['severity']:7} {f['id']}: {f['diagnosis']}\n          {f['evidence'][:200]}"
                       + (f"\n          question: {f['question']}" if f.get("question") else "")
                       + (f"\n          suggest: {', '.join(f['suggest'])}" if f.get("suggest") else ""))
        sugg = s.get("suggestions") or []
        if not apply or not sugg:
            if sugg:
                typer.echo(f"  suggestions: {', '.join(sugg)} (--apply to apply them)")
            continue
        installed = pkg in {g["package"] for g in target.installed()}
        if pipeline.apply_suggestions_live(pkg, sugg, target if installed else None):
            typer.echo(f"  applied on the Frame: {', '.join(sugg)} (used from the game's next start)")
        else:
            typer.echo(f"  added to the recipe: {', '.join(sugg)}; rebuild and install with: frameport install {pkg}")


@app.command()
def triage(logfile: Path = typer.Argument(..., help="a launch.log"),
           package: Optional[str] = typer.Option(None, help="the game's package (keeps only its log lines)")):
    """Classify a launch.log offline."""
    from .validate.triage import triage as run_triage

    r = run_triage(logfile.read_text(errors="replace"), "UNKNOWN", package)
    typer.echo(f"furthest milestone: {r.milestone}; fps {r.fps}")
    for f in r.findings:
        typer.echo(f"  {f.severity:7} {f.id}: {f.diagnosis}\n          {f.evidence[:200]}\n"
                   f"          suggest: {f.suggest}")


@app.command()
def settings(package: str, values: list[str] = typer.Argument(..., help="key=value pairs"),
             frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Change FrameBridge settings of an installed game (no rebuild), for example scale=1.2."""
    target = _target(frame)
    kv = dict(v.split("=", 1) for v in values)
    typer.echo(json.dumps(target.set_settings(package, kv), indent=1))


# ------------------------------------------------------------------------------------------ frame
@frame_app.command("discover")
def frame_discover(seconds: float = typer.Option(4.0, help="how long to listen")):
    """Find Steam Frames (in Developer Mode) on the local network."""
    from .frame.discovery import browse

    for f in browse(seconds):
        typer.echo(f"{f.name:30} {f.host:16} {'FramePort' if f.is_frameport else 'ssh'}")


@frame_app.command("pair")
def frame_pair(timeout: float = typer.Option(600, help="seconds to wait for the Frame")):
    """Show the setup command for the Frame and wait until the Frame reports back."""
    import time

    from .frame.connection import FrameTarget, save_target
    from .frame.pairing import PairingServer

    # no mDNS announcement: the setup URL's requests need someone to click Allow, which only the GUI offers
    srv = PairingServer(announce=False).start()
    typer.echo("On the Frame, open the SteamVR dashboard → Launch a program → Desktop, then app menu → System → "
               "Konsole, and run:\n\n    " + srv.one_liner + "\n")
    end = time.time() + timeout
    while time.time() < end and not srv.paired:
        time.sleep(1)
    srv.stop()
    if not srv.paired:
        typer.echo("timed out")
        raise typer.Exit(1)
    info = srv.paired[0]
    save_target(FrameTarget(info["host"], info["user"], 22, info["name"]))
    typer.echo(f"connected to {info['name']} at {info['host']}")


@frame_app.command("connect")
def frame_connect(address: str = typer.Argument(..., help="steamos@<host or IP>"),
                  password: Optional[str] = typer.Option(None, prompt=False, help="the Frame's password (once)")):
    """Connect with SSH (password once), install FramePort's key and remember the Frame."""
    from .frame.connection import Frame, parse_target, save_target

    t = parse_target(address)
    f = Frame(t, password).connect()
    f.install_key()
    info = f.agent("info")
    t.name = info["hostname"]
    save_target(t)
    keys = ("hostname", "os", "os_version", "lepton", "steam_users", "free_bytes")
    typer.echo(json.dumps({k: info[k] for k in keys}, indent=1))


@frame_app.command("cleanup")
def frame_cleanup(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                  keep_rollback: bool = typer.Option(False, help="keep previous-game.apk copies"),
                  path: list[str] = typer.Option([], help="extra folder under the Frame's home to delete, "
                                                         "for example ~/PATCHED")):
    """Free space on the Frame: rollback APKs from reinstalls, leftover uploads, optional extra folders."""
    r = _target(frame).frame.agent("cleanup", rollback=not keep_rollback, paths=path)
    typer.echo(f"removed {len(r['removed'])} item(s), freed {r['freed_bytes'] / 2**30:.1f} GiB")


@frame_app.command("send")
def frame_send(paths: list[Path] = typer.Argument(..., help="files or folders to send"),
               to: str = typer.Option("videos", "--dest", "--to",
                                      help="destination: videos, downloads, documents, app, app-files"),
               game: Optional[str] = typer.Option(None, help="package of the game, for --dest app / app-files"),
               folder: str = typer.Option("", help="sub-folder inside the destination"),
               app: Optional[str] = typer.Option(None, help="package of a player: also add the files to its own folder "
                                                            "(for example 4XVR lists /sdcard/4XPlayer, not Movies)"),
               frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Send files to apps on the Frame. videos/downloads/documents are shared by every Quest game (they appear as
    /sdcard/Movies, /sdcard/Download, /sdcard/Documents); app/app-files are one game's own storage. Apps find the
    files by browsing folders (Android's media index doesn't work in Lepton)."""
    from .install import files

    r = files.send_files(_target(frame).frame, paths, to, game, folder, printing_reporter(), link_app=app)
    typer.echo(f"sent {r['files']} file(s) ({r['bytes'] / 2**20:.0f} MiB, {r['skipped']} already there); "
               f"in the app: {r['android']}")


@frame_app.command("storage")
def frame_storage(game: Optional[str] = typer.Option(None, help="also show this game's own storage"),
                  frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Where files for Lepton apps go on the Frame (and where the apps see them)."""
    from .install import files

    for t in files.storage_targets(_target(frame).frame, game):
        typer.echo(f"{t['id']:10} {t['android']:45} {t['path']}" + ("  (every app)" if t["shared"] else ""))


@frame_app.command("drives")
def frame_drives(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                 as_json: bool = typer.Option(False, "--json", help=JSON_HELP)):
    """The Frame's drives (internal storage, a microSD card) games can be installed on or moved to."""
    from .install import drives

    found = _target(frame).drives()
    if as_json:
        typer.echo(json.dumps(found, indent=1))
        return
    current = drives.install_dest()
    for d in found:
        free = drives.free_text(d) or "?"
        mark = "*" if (d["internal"] and not current) or current in (d["install_dir"], d["path"]) else " "
        state = f"{d.get('games', 0)} game(s)" if d.get("usable") else f"can't be used: {d.get('reason')}"
        typer.echo(f"{mark} {d['label']:20} {d.get('fstype') or '':6} {free:>16}  {state}")
        if not d["internal"]:
            typer.echo(f"  {'':20} {d['path']}")
    typer.echo("* = where new games go (frameport install --dest, or the app's Frame page → Storage)")


@frame_app.command("move")
def frame_move(package: str = typer.Argument(..., help="an installed game"),
               to_: str = typer.Option(..., "--to", help="'internal' or a drive's path from 'frameport frame drives'"),
               frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Move an installed game's files to another drive of the Frame (for example the microSD card) or back. Saves, the
    Steam library entry and settings stay as they are."""
    pkg = _pkgs(package, False)[0]
    st = _target(frame).move(pkg, to_, printing_reporter())
    typer.echo(f"moved to {st.get('base') or st.get('to')}")


# ---------------------------------------------------------------- mixed-reality room commands
room_app = typer.Typer(help="Store a room for mixed-reality games.", no_args_is_help=True)
frame_app.add_typer(room_app, name="room")


@room_app.command("status")
def room_status(frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Room summaries, play-area alignment and scanner availability."""
    from .install import rooms

    typer.echo(json.dumps(rooms.status(_target(frame).frame), indent=2))


@room_app.command("from-boundary")
def room_from_boundary(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                       height: float = typer.Option(2.5, help="ceiling height in metres")):
    """Use your SteamVR play area as a room (refuses Valve's default circle)."""
    from .install import rooms

    typer.echo(json.dumps(rooms.from_boundary(_target(frame).frame, height), indent=2))


@room_app.command("import")
def room_import(path: Path = typer.Argument(..., exists=True, dir_okay=False),
                frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Import room.txt and its mesh sidecar."""
    from .install import rooms

    typer.echo(json.dumps(rooms.put(_target(frame).frame, path), indent=2))


@room_app.command("export")
def room_export(directory: Path = typer.Argument(...),
                frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Download the selected room and mesh to a directory."""
    from .install import rooms

    typer.echo(str(rooms.export(_target(frame).frame, directory)))


@room_app.command("delete")
def room_delete(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                universe: Optional[int] = typer.Option(None, help="stored universe (default: selected room)")):
    """Delete a stored room; saved game anchors are kept."""
    from .install import rooms

    typer.echo(json.dumps(rooms.delete(_target(frame).frame, universe), indent=2))


@room_app.command("build")
def room_build(dump: Path = typer.Argument(..., exists=True, dir_okay=False),
               frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
               universe: Optional[int] = typer.Option(None, help="universe the dump was recorded in")):
    """Upload a recorded FPRS dump and run the bundled scanner on the Frame."""
    from .install import rooms

    typer.echo(json.dumps(rooms.build(_target(frame).frame, dump, universe), indent=2))


@room_app.command("scan")
def room_scan(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
              seconds: float = typer.Option(90, help="how long to record once passthrough is on"),
              wait: float = typer.Option(180, help="how long to wait for the player to turn passthrough on"),
              preview: bool = typer.Option(True, "--preview/--no-preview", help="show live floor coverage")):
    """Scan the room in the headset: put it on, turn on passthrough and follow the prompts."""
    from .install import rooms

    def progress(st):
        typer.echo(f"{st.get('state')}: {st.get('directions', 0)}/12 directions, "
                   f"ceiling {'seen' if st.get('looked_up', 0) >= 5 else 'not yet'}", err=True)

    result = rooms.scan(_target(frame).frame, seconds, wait, progress=progress, preview=preview)
    typer.echo(json.dumps(result, indent=2))


@room_app.command("refine")
def room_refine(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                set_: list[str] = typer.Option([], "--set", metavar="KEY=VALUE",
                                                         help="a clean-up setting (repeatable), e.g. walls=snap; "
                                                              "the others keep their saved value"),
                reset: bool = typer.Option(False, "--reset", help="back to the recommended settings first"),
                keep_edits: bool = typer.Option(True, "--keep-edits/--scan-boxes",
                                                help="keep your own furniture and doors, or use the scan's boxes"),
                list_: bool = typer.Option(False, "--list", help="print the settings and their ranges, then stop")):
    """Clean up the saved room's scan again on the Frame (and keep the settings for the next scans)."""
    from .install import rooms

    if list_:
        for key, meta in rooms.REFINE_DEFAULTS.items():
            span = ("/".join(c for c, _ in meta["choices"]) if meta["kind"] == "choice" else "0/1"
                    if meta["kind"] == "bool" else f"{meta['min']:g}..{meta['max']:g} step {meta['step']:g}")
            typer.echo(f"{key:<12} default {meta['default']!s:<7} {span:<24} {meta['label']}")
        return
    target = _target(frame)
    settings = None
    if reset or set_:
        saved = {} if reset else rooms.normalize_refine(rooms.status(target.frame).get("refine") or {})
        for item in set_ or []:
            key, sep, value = item.partition("=")
            if not sep:
                raise typer.BadParameter(f"expected KEY=VALUE, got {item!r}", param_hint="--set")
            saved[key.strip()] = value.strip()
        try:
            settings = rooms.normalize_refine(saved)
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="--set") from exc
    result = rooms.refine(target.frame, settings, keep_edits=keep_edits)
    typer.echo(json.dumps({k: result.get(k) for k in ("refine", "summary", "report", "labels", "suggestions",
                                                      "room")}, indent=2))


@room_app.command("show")
def room_show(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
              output: Optional[Path] = typer.Option(None, help="SVG preview path")):
    """Print a room summary and write a top-down SVG preview."""
    from .core.paths import user_data_dir
    from .install import rooms

    output = output or user_data_dir() / "rooms" / "preview.svg"
    typer.echo(json.dumps(rooms.show(_target(frame).frame, output), indent=2))
    typer.echo(str(output))


# ---------------------------------------------------------- end mixed-reality room commands

# ------------------------------------------------------------------------------------------ save backups (#352)
def _save_pkg(package: str) -> str:
    """A library game (package or part of its title), else a package name as it is (installed from another PC)."""
    import re

    try:
        return _pkgs(package, False)[0]
    except typer.BadParameter:
        if re.match(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$", package):
            return package
        raise


@saves_app.command("backup")
def saves_backup(package: Optional[str] = typer.Argument(None, help="the game (package or part of its title)"),
                 all_: bool = typer.Option(False, "--all", help="every Quest game installed on the Frame"),
                 frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Copy a Quest game's saves from the Frame to this PC (caches and big downloaded content stay out). The newest
    backups are kept (10 per game, setting saves.keep). The game must be closed."""
    from .install import saves

    target = _target(frame)
    if all_:
        pkgs = [g["package"] for g in target.installed() if g.get("kind") not in ("pcvr", "linux")
                and not g.get("overlay")]
    elif package:
        pkgs = [_save_pkg(package)]
    else:
        raise typer.BadParameter("give a package or --all")
    failed = 0
    for pkg in pkgs:
        try:
            b = saves.backup(target.frame, pkg, printing_reporter(verbose=False))
        except saves.SavesError as exc:
            failed += 1
            typer.echo(f"{pkg}: not backed up: {exc}", err=True)
            continue
        typer.echo(f"{pkg}: {b.files} file(s), {b.bytes / 2**20:.1f} MiB of saves -> {b.path}"
                   + (f" ({b.skipped} large file(s) left out)" if b.skipped else ""))
    if failed:
        raise typer.Exit(1)


@saves_app.command("list")
def saves_list(package: str = typer.Argument(..., help="the game (package or part of its title)"),
               as_json: bool = typer.Option(False, "--json", help=JSON_HELP)):
    """This PC's backups of a game, newest first (the number is what `saves restore` takes)."""
    from .install import saves

    pkg = _save_pkg(package)
    found = saves.list_backups(pkg)
    if as_json:
        typer.echo(json.dumps([{"path": str(b.path), "created": b.created, "size": b.size, "files": b.files,
                                "bytes": b.bytes, "version": b.version, "skipped": b.skipped,
                                "automatic": b.automatic} for b in found],
                              indent=1))
        return
    if not found:
        typer.echo(f"{pkg}: no backups yet (frameport saves backup {pkg}); folder: {saves.backups_dir(pkg)}")
        return
    for i, b in enumerate(found, 1):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(b.created))
        typer.echo(f"{i:3}  {when}  {b.files:5} file(s)  {b.bytes / 2**20:8.1f} MiB"
                   + (f"  v{b.version}" if b.version else "")
                   + ("  automatic" if b.automatic else "") + f"  {b.path.name}")


@saves_app.command("restore")
def saves_restore(package: str = typer.Argument(..., help="the game (package or part of its title)"),
                  backup: Optional[str] = typer.Argument(None, help="a number from `saves list` (default 1 = the "
                                                                    "newest) or a backup file"),
                  yes: bool = typer.Option(False, "--yes", "-y", help="don't ask"),
                  frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Put a backup's saves back on the Frame. The game's current saves there are replaced; the Frame keeps a copy of
    them (`saves undo` puts them back). The game must be closed."""
    from .install import saves

    pkg = _save_pkg(package)
    if backup and not backup.isdigit():
        path = Path(backup)
        if not path.is_file():
            raise typer.BadParameter(f"no such file: {backup}")
    else:
        found = saves.list_backups(pkg)
        n = int(backup or 1)
        if not 1 <= n <= len(found):
            raise typer.BadParameter(f"{pkg} has {len(found)} backup(s) (frameport saves list {pkg})")
        path = found[n - 1].path
    if not yes:
        typer.confirm(f"Replace {pkg}'s saves on the Frame with {path.name}?", abort=True)
    r = saves.restore(_target(frame).frame, pkg, path, printing_reporter(verbose=False))
    typer.echo(f"{pkg}: restored {r.get('restored', 0)} file(s), removed {r.get('removed', 0)}; the saves from "
               f"before are kept on the Frame (frameport saves undo {pkg})")


@saves_app.command("undo")
def saves_undo(package: str = typer.Argument(..., help="the game (package or part of its title)"),
               frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Put back the saves the last `saves restore` replaced (they're kept on the Frame)."""
    from .install import saves

    pkg = _save_pkg(package)
    r = saves.undo_restore(_target(frame).frame, pkg)
    typer.echo(f"{pkg}: the saves from before the last restore are back ({r.get('restored', 0)} file(s))")


@frame_app.command("steam-library")
def frame_steam_library(mode: str = typer.Argument(..., help="now, later or off"),
                        frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Save Steam shortcut behaviour for future installs and Play, and apply it on the Frame."""
    from .core import library

    if mode not in ("now", "later", "off"):
        raise typer.BadParameter("choose now, later or off")
    _target(frame).connect().frame.agent("library_mode", mode=mode)
    library.set_setting("install.steam_library", mode)
    typer.echo(mode)


@frame_app.command("restart-steam")
def frame_restart_steam(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                        yes: bool = typer.Option(False, "--yes", help="confirm ending a running game")):
    """Restart Steam now and apply pending library changes. Closes local FramePort/Desktop Mode too."""
    agent = _target(frame).connect().frame
    result = agent.agent("restart_steam", confirm=yes)
    if result.get("confirmation_required"):
        typer.confirm("A game is running. End it and restart Steam?", abort=True)
        result = agent.agent("restart_steam", confirm=True)
    typer.echo(json.dumps(result))


@frame_app.command("info")
def frame_info(frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """The Frame's SteamOS build, runtimes, storage and installed games (JSON)."""
    typer.echo(json.dumps(_target(frame).describe(), indent=1, default=str))


@frame_app.command("trust-key")
def frame_trust_key(frame: Optional[str] = typer.Option(None, help=FRAME_HELP)):
    """Forget the Frame's saved SSH key and keep its new one (after SteamOS was reset or reinstalled). Only for your
    own Frame: a changed key can also mean another device has its address."""
    from .frame.connection import forget_host_key, parse_target, saved_targets

    t = parse_target(frame) if frame else next(iter(saved_targets()), None)
    if t is None:
        raise typer.BadParameter("no Frame given and none remembered; use --frame steamos@<host>")
    typer.echo(f"forgot the saved key of {t.host}" if forget_host_key(t.host, t.port)
               else f"no saved key for {t.host}")
    info = _target(frame).describe()
    typer.echo(f"connected: {info.get('hostname') or t.host} (new key saved)")


@frame_app.command("ssh-keys")
def frame_ssh_keys(add: list[str] = typer.Option([], "--add", help="a private key file to log in with too"),
                   remove: list[str] = typer.Option([], "--remove", help="stop using this key file (it stays)")):
    """Private SSH key files FramePort logs in with besides its own key (Settings → Installing → SSH keys): for a
    Frame that accepts only your own key. The Frame connection and OpenSSH uploads both use them. Lists them."""
    from .frame.connection import KeyFileError, add_extra_key, extra_key_status, remove_extra_key

    failed = False
    for path in remove:
        typer.echo(f"removed {path}" if remove_extra_key(path) else f"not in the list: {path}")
    for path in add:
        try:
            typer.echo(f"added {add_extra_key(path)}")
        except KeyFileError as exc:
            typer.echo(f"can't use {path}: {exc}", err=True)
            failed = True
    status = extra_key_status()
    for path, problem in status:
        typer.echo(f"{path}" + (f"  (not usable: {problem})" if problem else ""))
    if not status:
        typer.echo("no extra keys: FramePort's own key and your SSH agent's keys only")
    if failed:
        raise typer.Exit(1)


@frame_app.command("usb-check")
def frame_usb_check(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                    no_speed: bool = typer.Option(False, help="skip the upload speed test (2 × 128 MB)")):
    """Check the USB cable link to the Frame: what the Frame presents, this PC's address on it, SSH over it and its
    upload speed vs the normal connection (JSON)."""
    from .frame import usb

    typer.echo(json.dumps(usb.check(_target(frame).connect().frame, measure=not no_speed), indent=1, default=str))


@frame_app.command("controller-models")
def frame_controller_models(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                            convert: bool = typer.Option(False, help="also convert them (cached on the Frame)")):
    """SteamVR render models on the Frame and which ones serve as Frame controller models (controller_models)."""
    typer.echo(json.dumps(_target(frame).frame.agent("controller_models", convert=convert), indent=1))


@frame_app.command("proton")
def frame_proton(frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                 install_: bool = typer.Option(False, "--install", help="install it (Steam on the Frame restarts once "
                                               "and downloads it; waits until done)"),
                 in_headset: bool = typer.Option(False, help="with --install: only ask Steam (confirm in the headset)"),
                 test: bool = typer.Option(False, "--test", help="run a Windows program under Proton on the Frame"),
                 tool: Optional[str] = typer.Option(None, help="compat tool name, for example "
                                                                "proton-experimental-arm64")):
    """Proton (ARM64) on the Frame, needed for PC VR games."""
    t = _target(frame)
    if test:
        r = t.proton_selftest(tool)
        r.pop("log_tail", None)
        typer.echo(json.dumps(r, indent=1))
        raise typer.Exit(0 if r.get("ran") else 1)
    if install_ and in_headset:
        typer.echo(json.dumps(t.install_proton(False, tool), indent=1))
        return
    if install_:
        from .install.installer import ensure_proton

        ready = ensure_proton(t.frame, printing_reporter(False), tool)
        typer.echo(f"ready: {ready['display_name']}")
        return
    st = t.proton_status(tool)
    for p in st["tools"]:
        state = "installed" if p["installed"] and p["require_installed"] else \
            "needs runtime" if p["installed"] else "not installed"
        typer.echo(f"{p['name']:28} {p['display_name']:32} {state}")
    typer.echo(f"ready: {st['ready']['name'] if st.get('ready') else 'no (frameport frame proton --install)'}")
    typer.echo(f"OpenXR runtime: {(st.get('openxr') or {}).get('name') or 'none'}")


# ------------------------------------------------------------------------------------------ pc (Revive)
@pc_app.command("info")
def pc_info():
    """Steam, SteamVR and Revive on this PC (JSON)."""
    typer.echo(json.dumps(_target(None, to="pc").describe(), indent=1, default=str))


@pc_app.command("install-revive")
def pc_install_revive():
    """Download Revive's latest release and unpack it into FramePort's tools (no installer, no admin rights)."""
    from .tools import revive

    path = revive.install(lambda f: None)
    typer.echo(f"Revive {revive.installed_version()} at {path}")


# ------------------------------------------------------------------------------------------ parity
@app.command()
def parity(known_good: Path = typer.Option(..., help="folder of known-good game folders (PATCHED layout)"),
           sources: Path = typer.Option(..., help="folder with the original game dumps"),
           outdir: Path = typer.Option(Path("parity-out"), help="where the rebuilt APKs go"),
           only: list[str] = typer.Option([], help="only games whose folder contains this (repeatable)"),
           report: Path = typer.Option(Path("parity-report.md"), help="the report to write"),
           keep: bool = typer.Option(False, help="keep work files")):
    """Rebuild every catalog game from its source dump and compare with the known-good APKs."""
    from .parity import run_parity

    ok = run_parity(known_good, sources, outdir, report, only, keep, printing_reporter(False))
    raise typer.Exit(0 if ok else 1)


@app.command()
def report(out: Path = typer.Option(Path("REPORT.md"), help="the file to write")):
    """Write a status report of every catalog game (Markdown)."""
    from .report import write

    typer.echo(f"wrote {write(out)}")


@app.command("parity-device")
def parity_device(results: Path = typer.Option(Path("parity-out/parity.json"), help="parity.json from `parity`"),
                  frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                  baseline: Optional[Path] = typer.Option(None, help="baseline launch.txt from before the change"),
                  report: Path = typer.Option(Path("parity-device-report.md"), help="the report to write"),
                  only: list[str] = typer.Option([], help="only these games (repeatable)"),
                  seconds: int = typer.Option(45, help="launch test length"),
                  test_only: bool = typer.Option(False, help="only re-run the launch tests")):
    """Install the APKs rebuilt by `parity` on the Frame (APK only) and compare headless launches with a baseline."""
    from .parity import install_and_test

    ok = install_and_test(results, _target(frame), baseline, report, printing_reporter(False), only, seconds, test_only)
    raise typer.Exit(0 if ok else 1)


@app.command("uninstall-app")
def uninstall_app(frame: bool = typer.Option(False, help="also remove FramePort's games and files from the Frame"),
                  keep_frame_saves: bool = typer.Option(True, help="with --frame: keep game saves on the Frame"),
                  backup_keys: Optional[Path] = typer.Option(None, help="folder for a zip of the signing keys "
                                                                          "(default: your Documents folder)"),
                  backup: bool = typer.Option(True, "--backup/--no-backup", help="back up the signing keys first"),
                  yes: bool = typer.Option(False, "--yes", "-y", help="don't ask for confirmation")):
    """Remove everything FramePort created on this PC (and optionally on the Frame). Then delete the app itself."""
    from . import uninstall as un

    target = _target(None) if frame else None
    info = target.describe() if target else None
    pl = un.plan(info)
    typer.echo("This removes:")
    for it in pl.items:
        typer.echo(f"  - {it.what}" + (f"  ({it.path})" if it.path else "") +
                   (f"  {it.size / 2**30:.1f} GiB" if it.size > 2**28 else ""))
    dest = (backup_keys or un.default_backup_dir()) if backup else None
    typer.echo(f"Signing keys: {len(pl.keys)} " + ("(not backed up!)" if dest is None else f"→ backup zip in {dest}"))
    if not yes and not typer.confirm("Uninstall FramePort?", default=False):
        raise typer.Exit(1)
    out = un.run(printing_reporter(False), target.frame if target else None, keep_frame_saves, dest, frame)
    typer.echo("Done." + (f" Keys backup: {out['backup']}" if out.get("backup") else "") +
               " Delete the FramePort program folder to finish (or `uv tool uninstall frameport`).")


# ------------------------------------------------------------------------------------------ diagnostics / sharing
def _diag_target(no_frame: bool, frame: Optional[str], to: str):
    if no_frame:
        return None
    try:
        return _target(frame, to=to)
    except Exception as exc:  # noqa: BLE001  (offline Frame: PC-side data only)
        typer.echo(f"({to} not reachable: {exc}; collecting the PC side only)", err=True)
        return None


def _open(url: str, browser: bool) -> None:
    from .core import winhost

    typer.echo(url)
    if browser and not winhost.open_url(url):
        typer.echo("(couldn't open a browser: open the link above)", err=True)


@diag_app.command("collect")
def diag_collect(package: Optional[str] = typer.Argument(None, help="a game (omit for app-wide logs only)"),
                 all_: bool = typer.Option(False, "--all", help=ALL_HELP),
                 frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                 no_frame: bool = typer.Option(False, "--no-frame", help="don't contact the Frame"),
                 to: str = typer.Option("frame", help="where the game is installed: frame or pc"),
                 out: Optional[Path] = typer.Option(None, help="folder or .zip path (default: Documents)")):
    """Write a redacted diagnostics zip: logs, recipe, analysis, device info (no game files, no personal data)."""
    pkgs = _pkgs(package, all_) if (package or all_) else []
    path = pipeline.collect_diagnostics(pkgs, _diag_target(no_frame, frame, to), printing_reporter(False), out)
    typer.echo(f"wrote {path}")


@diag_app.command("inspect")
def diag_inspect(bundle: Path = typer.Argument(..., help="a diagnostics zip"),
                 as_json: bool = typer.Option(False, "--json", help=JSON_HELP)):
    """Summarize a diagnostics zip and re-triage its launch logs with this version's signatures."""
    from .diag import bundle as b

    res = b.read(bundle)
    if as_json:
        typer.echo(json.dumps(res, indent=1, default=str))
        return
    m = res["manifest"]
    env = m.get("env", {})
    typer.echo(f"created {m.get('created')} by FramePort {env.get('app')}; {env.get('os')}; "
               f"Frame: {(env.get('frame') or {}).get('build_id') or '-'}")
    for w in m.get("warnings", []):
        typer.echo(f"  warning: {w}")
    for f in ((res.get("frame") or {}).get("triage") or {}).get("findings") or []:
        typer.echo(f"  Frame ({res['frame']['log']}): {f['severity']} {f['id']}: {f['diagnosis']}\n"
                   f"            {f['evidence'][:200]}")
    for pkg, g in res["games"].items():
        typer.echo(f"\n{pkg} — {g.get('title')} [{g.get('status')}]")
        last = g.get("last_test") or {}
        if last:
            typer.echo(f"  last test: {last.get('state')} ({last.get('verdict')}) furthest: {last.get('milestone')}")
        t = g.get("triage")
        if t:
            typer.echo(f"  re-triage of {g['log']}: {t['verdict']}, furthest: {t['milestone']}")
            for f in t["findings"]:
                typer.echo(f"    {f['severity']:7} {f['id']}: {f['diagnosis']}\n            {f['evidence'][:200]}")
            if t["suggestions"]:
                typer.echo(f"  suggested patches: {', '.join(t['suggestions'])}")


@diag_app.command("report")
def diag_report(package: Optional[str] = typer.Argument(None, help="the game (omit for an app problem)"),
                description: str = typer.Option("", "--message", "--text", help="what went wrong"),
                frame: Optional[str] = typer.Option(None, help=FRAME_HELP),
                no_frame: bool = typer.Option(False, "--no-frame", help="don't contact the Frame"),
                to: str = typer.Option("frame", help="where the game is installed: frame or pc"),
                out: Optional[Path] = typer.Option(None, help="folder or .zip path (default: Documents)"),
                browser: bool = typer.Option(True, "--browser/--no-browser", help="open the issue in a browser")):
    """Collect a diagnostics zip and open a prefilled GitHub problem report (attach the zip there)."""
    from .core import winhost

    pkgs = _pkgs(package, False) if package else []
    target = _diag_target(no_frame, frame, to)
    info = None
    if target is not None:
        try:
            info = target.describe()
        except Exception:  # noqa: BLE001
            target = None
    path = pipeline.collect_diagnostics(pkgs, target, printing_reporter(False), out)
    typer.echo(f"wrote {path} — attach it to the issue")
    if browser:
        winhost.open_folder(path, select=True)
    links = pipeline.problem_report_links(pkgs[0] if pkgs else None, description, path, info)
    _open(links.form, browser)
    typer.echo(f"If the form's fields are empty, open a plain issue instead:\n{links.plain}")


@app.command("share-recipe")
def share_recipe(package: str, status: str = typer.Option("works", help="works or issues"),
                 notes: str = typer.Option("", help="what you checked in the headset, known issues"),
                 frame: Optional[str] = typer.Option(None, help="include the Frame's SteamOS build"),
                 browser: bool = typer.Option(True, "--browser/--no-browser", help="open the issue in a browser")):
    """Share a working recipe: saves it as known-good and opens a prefilled GitHub issue."""
    if status not in ("works", "issues"):
        raise typer.BadParameter("--status must be works or issues")
    pkg = _pkgs(package, False)[0]
    info = None
    if frame:
        info = _target(frame).describe()
    links = pipeline.share_working_config_links(pkg, status, notes, info)
    _open(links.form, browser)
    typer.echo(f"If the form's fields are empty, open a plain issue instead:\n{links.plain}")


def main() -> None:
    """Entry point: errors end in one line on stderr and exit code 1 (FRAMEPORT_DEBUG=1 shows the traceback)."""
    import os

    try:
        app()
    except KeyboardInterrupt:
        typer.echo("Cancelled.", err=True)
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001
        if os.environ.get("FRAMEPORT_DEBUG"):
            raise
        typer.echo(f"Error: {_describe(exc)}", err=True)
        typer.echo("(set FRAMEPORT_DEBUG=1 to see the traceback)", err=True)
        sys.exit(1)


def _describe(exc: BaseException) -> str:
    """A readable one-line reason (shared with the GUI: frameport.errors)."""
    from .errors import explain

    return explain(exc)


if __name__ == "__main__":  # pragma: no cover
    main()

"""High-level operations used by both the CLI and the GUI:

    add (scan/import) → analyze → suggest recipe → [user confirms] → build → static checks
        → install on target → add to library → launch test (+ triage suggestions)

Quest games (APK + OBB) are rebuilt with OVRPort and installed on the Frame (Lepton). Oculus Rift games (Windows PC VR
folders, ids "rift.<slug>") aren't modified: "build" checks them and fetches Revive, and they install either on this
PC (Revive + local Steam) or on the Frame (Proton + Revive).
"""
from __future__ import annotations

import dataclasses
import threading
import time
from pathlib import Path

from . import build as builder
from .analysis import langpacks
from .analysis.detect import analyze
from .artwork import fetch as artwork
from .core import library
from .core.events import Reporter
from .core.models import Recipe, SourceGame
from .core.paths import output_dir
from .patches import upstream
from .recommend import catalog, engine
from .recommend.catalog import CatalogEntry
from .sources import quest_dump, rift_dump
from .targets.base import PC_LABEL, Target


@dataclasses.dataclass
class ScanReport:
    """What a scan did with games already in the library that it found at another place (GitHub discussion #351).
    Each item: {"package", "title", "path": the copy found, "old": where the library had it}.
    moved: the library's copy is gone and the found one is the same build: the entry now points at it (title, tags,
    art, recipe, builds and installs stay). updated: the library's copy is gone and the found one is another version:
    taken like "Update with a newer APK…" (only by Scan a folder…, which the user pointed at that folder).
    other_version: the same on Rescan folders: left alone, the user decides. other_copy: the library's copy is still
    there: it stays."""
    moved: list[dict] = dataclasses.field(default_factory=list)
    updated: list[dict] = dataclasses.field(default_factory=list)
    other_version: list[dict] = dataclasses.field(default_factory=list)
    other_copy: list[dict] = dataclasses.field(default_factory=list)

    def handled(self) -> set[str]:
        return {i["package"] for i in self.moved + self.updated + self.other_version + self.other_copy}

    def note(self, kind: str, entry: dict, path, reporter: Reporter | None = None) -> None:
        item = {"package": entry["package"], "title": entry.get("title") or entry["package"], "path": str(path),
                "old": entry.get("apk") or entry.get("game_dir")}
        getattr(self, kind).append(item)
        if reporter:
            reporter.log({
                "moved": "{title}: moved, now uses {path}",
                "updated": "{title}: another version found at {path}; the library now uses it (title, tags, art and "
                           "your own recipe stay)",
                "other_version": "{title}: another version found at {path}; left alone (to switch to it: \"Update "
                                 "with a newer APK…\" or \"…version…\" on the game's page, or Scan a folder… on "
                                 "that folder)",
                "other_copy": "{title}: another copy at {path} is left out (the library keeps {old})",
            }[kind].format(**item))


def _same_path(a, b) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return str(a) == str(b)


def source_present(entry: dict) -> bool:
    """The game's own files are where the library says (Quest/Android: APK + data; PC VR: the game folder)."""
    try:
        if is_rift(entry) or is_linux(entry):
            return bool(entry.get("game_dir")) and Path(entry["game_dir"]).is_dir()
        check_source(entry)
        return True
    except Exception:  # noqa: BLE001 - missing, or on a drive that isn't connected
        return False


def _missing_note(entry: dict, reporter: Reporter | None) -> None:
    if reporter:
        reporter.log(f"{entry.get('title') or entry['package']}: its files aren't at "
                     f"{entry.get('apk') or entry.get('game_dir')} any more (moved, deleted, or on a drive that "
                     "isn't connected)")


def same_quest_build(entry: dict, apk: Path) -> bool:
    """The APK is the build the library entry was made from: the same SHA-256 (recorded when it was added), else the
    same versionName."""
    if entry.get("source_sha256"):
        try:
            return builder.sha256(Path(apk)) == entry["source_sha256"]
        except OSError:
            return False
    ver = (entry.get("analysis") or {}).get("version")
    return bool(ver) and quest_dump.version_name(Path(apk)) == ver


def relink_quest(package: str, src: SourceGame) -> dict | None:
    """Point a Quest/Android entry at the same build in another place: only where its files are changes."""
    from .core.models import data_manifest

    manifest = data_manifest(src.data_dir, src.data_files)
    fields = dict(name=src.name, apk=str(src.apk), data_dir=str(src.data_dir) if src.data_dir else None,
                  data_files=src.data_files, data_bytes=sum(manifest.values()), data_manifest=manifest,
                  origin=str(src.origin) if src.origin else None, bundle=str(src.bundle) if src.bundle else None)
    return library.update_game(package, lambda g: g.update(fields))


def _known_quest(src: SourceGame, old: dict, reporter: Reporter | None, allow_update: bool,
                 report: ScanReport) -> None:
    """A Quest/Android game of the library found at another place than the library's copy (see ScanReport)."""
    if source_present(old):
        report.note("other_copy", old, src.apk, reporter)
        return
    _missing_note(old, reporter)
    if same_quest_build(old, src.apk):
        relink_quest(old["package"], src)
        report.note("moved", old, src.apk, reporter)
    elif allow_update:
        replace_apk(old["package"], src.apk, reporter, found=src)
        report.note("updated", old, src.apk, reporter)
    else:
        report.note("other_version", old, src.apk, reporter)


def add_path(path: Path, reporter: Reporter | None = None, on_added=None, force_rift: bool = False,
             art: bool = False, only_new: bool = False, report: ScanReport | None = None) -> list[dict]:
    """Scan a file/folder (recursively), analyze every game found (Quest APKs and Rift game folders) and store it with
    a suggested recipe. on_added(entry) is called as each game lands in the library (the GUI streams cards in).
    force_rift: `path` is one Rift game folder (added even if no VR runtime is detected). art: fetch artwork too.
    only_new: skip Quest APKs already in the library (a rescan for games added since; Rift folders already skip
    unchanged games). A game of the library found at another place (moved, a second copy, another version) is put in
    `report` (ScanReport), not in the returned list."""
    path = Path(path)
    added = []
    report = report if report is not None else ScanReport()
    known_apks = {str(Path(g["apk"]).resolve()) for g in library.games() if g.get("apk")} if only_new else set()
    # entries made from AXRB's PC-patched copies (no OBBs; older FramePort scanned them) get the original download
    known_packages = {g["package"] for g in library.games()
                      if not (g.get("apk") and quest_dump._axrb_patched(Path(g["apk"])))} if only_new else set()

    def done(entry):
        if only_new and entry["package"] in known_packages:  # already in the library (e.g. an unchanged Rift folder)
            return
        if entry["package"] in report.handled():  # moved, another copy or version: reported, not "added"
            return
        added.append(entry)
        if on_added:
            on_added(entry)
    def bundle_failed(p: Path, exc: Exception) -> None:
        if reporter:
            reporter.log(f"skipped {p.name}: {exc}")

    if not force_rift:
        for src in quest_dump.scan(path, reporter=reporter, on_error=bundle_failed):
            if reporter:
                reporter.check_cancel()
            if only_new and str(Path(src.apk).resolve()) in known_apks:
                continue
            try:
                pkg = quest_dump._package_of(src.apk)
            except Exception:  # noqa: BLE001
                pkg = None
            old = library.game(pkg) if pkg else None
            if old and old.get("apk") and not is_rift(old) and not is_linux(old) \
                    and not _same_path(old["apk"], src.apk) and not quest_dump._axrb_patched(Path(old["apk"])):
                try:
                    _known_quest(src, old, reporter, not only_new, report)
                except Exception as exc:  # noqa: BLE001 - keep scanning
                    if reporter:
                        reporter.log(f"skipped {src.apk.name}: {exc}")
                continue
            if only_new and pkg in known_packages:  # (e.g. an entry without an APK)
                continue
            try:
                entry = add_game(src, reporter)
                if art:
                    try:
                        artwork.fetch(entry["package"], Path(entry["apk"]))
                        from .artwork.steam import ensure_cover

                        ensure_cover(entry["package"])  # no store art (2D apps): a cover with its name and icon
                    except Exception:  # noqa: BLE001
                        pass
                    if not entry.get("details"):
                        fetch_details(entry["package"], reporter)
                        entry = library.game(entry["package"])
                done(entry)
            except Exception as exc:  # keep scanning; report the broken one
                if reporter:
                    reporter.log(f"skipped {src.apk.name}: {exc}")
    if path.is_dir():
        trees: dict = {}
        if reporter:
            reporter.stage("Looking for PC VR games")
        folders = [path] if force_rift else rift_dump.scan(path, trees=trees)
        for i, folder in enumerate(folders):
            if reporter:
                reporter.check_cancel()
                reporter.progress(i / max(len(folders), 1), f"{i + 1} / {len(folders)} · {folder.name}")
            try:
                entry = add_rift_game(folder, reporter, tree=trees.get(folder), force=force_rift, art=art,
                                      report=report, allow_update=not only_new)
                if entry and art and not entry.get("details"):
                    fetch_details(entry["package"], reporter)
                    entry = library.game(entry["package"])
                if entry:
                    done(entry)
            except Exception as exc:
                if reporter:
                    reporter.log(f"skipped {folder.name}: {exc}")
    if reporter and report.moved:
        reporter.log(f"Updated the location of {len(report.moved)} game(s)")
    return added


def _norm_title(t: str) -> str:
    import re

    t = re.sub(r"\b(vr|quest( edition)?|rift|oculus)\b|[^a-z0-9]+", " ", (t or "").lower())
    return " ".join(t.split())


def quest_counterpart(title: str) -> str | None:
    """Package of the Quest version of a Rift game (catalog or library, by title) for linking and store artwork."""
    from .recommend import catalog

    want = _norm_title(title)
    if not want:
        return None
    for e in catalog.load().values():
        if e.kind != "rift" and _norm_title(e.title) == want:
            return e.package
    for g in library.games():
        if g.get("kind") != "rift" and _norm_title(g.get("title") or "") == want:
            return g["package"]
    return None


def _existing_rift(folder: Path) -> dict | None:
    """The library entry for this game folder: same folder, or the same game scanned one level up/down (a repack's
    wrapper folder vs. the game folder inside it)."""
    rifts = [g for g in library.games() if g.get("kind") == "rift" and g.get("game_dir")]
    exact = next((g for g in rifts if g["game_dir"] == str(folder)), None)
    if exact:
        return exact
    for g in rifts:
        other = Path(g["game_dir"])
        if other in folder.parents or folder in other.parents:
            return g
    return None


def _rift_program(entry: dict) -> tuple[str, int] | None:
    """(program path in the game folder, its size) from a PC VR entry's fingerprint."""
    fp = (((entry.get("analysis") or {}).get("extra") or {}).get("fingerprint")) or ""
    parts = fp.rsplit(":", 3)
    if len(parts) == 4 and parts[0] and parts[1].isdigit():
        return parts[0], int(parts[1])
    return None


def _file_size(path: Path) -> int | None:
    try:
        return path.stat().st_size if path.is_file() else None
    except OSError:
        return None


def _same_rift_build(entry: dict, folder: Path) -> bool:
    """The folder holds the build the entry was made from: its program at the same place with the same size."""
    prog = _rift_program(entry)
    if prog:
        return _file_size(folder / prog[0]) == prog[1]
    return bool(entry.get("exe")) and _file_size(folder / entry["exe"]) is not None


def _moved_rift(folder: Path, tree) -> dict | None:
    """The library's PC VR entry this folder is another copy of (it was found elsewhere before): the same game id,
    else an entry whose folder is gone and whose program (path and size) is in this folder."""
    from .analysis import rift

    rifts = [g for g in library.games() if g.get("kind") == "rift" and g.get("game_dir")
             and not _same_path(g["game_dir"], folder)]
    same = library.game(rift.game_id(folder, getattr(tree, "manifest", None)))
    if same is not None and any(g["package"] == same["package"] for g in rifts):
        return same
    gone = [g for g in rifts if (p := _rift_program(g)) and _file_size(folder / p[0]) == p[1]
            and not source_present(g)]
    return gone[0] if len(gone) == 1 else None


def _relink_rift(entry: dict, folder: Path) -> dict | None:
    """Point a PC VR entry at the same build in another folder: only where its files are changes."""
    from .analysis import rift

    new_fp = rift.fingerprint(folder, entry.get("exe") or "")

    def change(g: dict) -> None:
        g.update(game_dir=str(folder), origin=str(folder.parent), name=folder.name)
        extra = (g.get("analysis") or {}).setdefault("extra", {}) if isinstance(g.get("analysis"), dict) else {}
        extra["folder"] = str(folder)
        old_fp = extra.get("fingerprint") or ""
        # (copies may get a new date; a fingerprint of an older analysis stays so the next scan analyzes it again)
        if new_fp and old_fp.rsplit(":", 1)[-1] == new_fp.rsplit(":", 1)[-1]:
            extra["fingerprint"] = new_fp
    return library.update_game(entry["package"], change)


def add_rift_game(folder: Path, reporter: Reporter | None = None, tree=None, exe: str | None = None,
                  force: bool = False, art: bool = False, replace: dict | None = None,
                  report: ScanReport | None = None, allow_update: bool = True) -> dict | None:
    """Analyze one Rift game folder and store it. Unchanged folders (same program, size, date) are not analyzed again;
    the user's exe choice, recipe and tags survive rescans. Returns None for folders without a VR runtime (unless
    force). replace: the library entry this folder is a newer version of (replace_rift_game): it keeps its package and
    name. A game of the library whose folder moved here gets this folder (report: ScanReport; allow_update: another
    version of it may replace it, see ScanReport)."""
    from .analysis import rift
    from .recommend import catalog

    folder = Path(folder)
    if replace is None and not force and any(str(folder) in (g.get("replaced_dirs") or []) for g in library.games()
                                             if g.get("kind") == "rift"):
        if reporter:  # the older copy of a game updated from another folder: a rescan must not bring it back
            reporter.log(f"skipped {folder.name}: an older version of a game that was updated from another folder")
        return None
    old = replace or _existing_rift(folder)
    if old is None and exe is None:  # (set_exe passes the entry's own folder)
        tree = tree or rift.walk(folder)
        other = _moved_rift(folder, tree)
        if other is not None:
            report = report if report is not None else ScanReport()
            if source_present(other):
                report.note("other_copy", other, folder, reporter)
                return None
            _missing_note(other, reporter)
            if not _same_rift_build(other, folder):
                if not allow_update:
                    report.note("other_version", other, folder, reporter)
                    return None
                replace_rift_game(other["package"], folder, reporter)
                report.note("updated", other, folder, reporter)
                return library.game(other["package"])
            _relink_rift(other, folder)
            report.note("moved", other, folder, reporter)
            if art and not _has_art(other["package"]):
                _rift_art(library.game(other["package"]), reporter)
            return library.game(other["package"])
    old_extra = ((old or {}).get("analysis") or {}).get("extra") or {}
    forced = exe is not None or replace is not None  # set_exe / a newer version: always analyze
    if replace is None:
        exe = exe or (old.get("exe") if old and old.get("exe_confirmed") else None)
    if old and not forced and old_extra.get("fingerprint") and \
            old_extra["fingerprint"] == rift.fingerprint(folder, old.get("exe") or ""):
        if reporter:
            reporter.log(f"{old.get('title')}: unchanged")
        if art and not _has_art(old["package"]):
            _rift_art(old, reporter)
        return library.game(old["package"])
    if reporter:
        reporter.log(f"analyzing {folder.name}")
    a = rift.analyze(folder, exe=exe, tree=tree)
    # no VR runtime in it: added on purpose ("Add one game folder…") = a flat Windows game run by Proton
    a.extra["flat"] = not a.extra.get("vr_found")
    if a.extra["flat"] and not force and not old:
        if reporter:
            reporter.log(f"skipped {folder.name}: no VR support (OpenXR, SteamVR or Oculus) found in {a.extra['exe']}")
        return None
    package = old["package"] if old else a.package
    a.package = package
    recipe = engine.suggest(a)
    entry = catalog.lookup(package)
    quest = (old or {}).get("quest_package") or (entry.quest_package if entry else None) or \
        quest_counterpart(recipe.title or a.label)
    fields = dict(kind="rift", name=folder.name, apk=None, game_dir=str(folder), exe=a.extra["exe"],
                  exe_confirmed=a.extra["exe_confirmed"], data_dir=None, data_bytes=a.extra["data_bytes"],
                  origin=str(folder.parent), quest_package=quest, analysis=a.to_dict(),
                  suggested=library.recipe_to_dict(recipe))
    if not old or (old.get("recipe") or {}).get("source") != "user":
        own = engine.suggest(a, pick=library.recipe_pick(old)) if library.recipe_pick(old) else recipe
        fields.update(recipe=library.recipe_to_dict(own), status=own.status)
    if replace is not None:
        pass  # a newer version of the game: its name stays
    elif not old or not (old.get("title_locked") or old.get("art_source") in ("oculusdb", "meta", "steam")):
        fields["title"] = recipe.title or a.label  # (store-matched titles are kept)
    elif old.get("title_locked") and old.get("art_source") not in ("oculusdb", "meta", "steam"):
        fields["auto_title"] = recipe.title or a.label  # the user's name stays; a reset brings this one
    stored = library.upsert_game(package, **fields)
    if art and not _has_art(package):
        _rift_art(stored, reporter)
    return library.game(package)


def _has_art(package: str) -> bool:
    from .artwork import sources

    return sources.has_art(package)


def _rift_art(entry: dict, reporter: Reporter | None = None) -> dict:
    """Find artwork for a Rift game (Quest version / OculusDB / Steam / exe icon) and record what matched."""
    from .artwork import sources, thumbs

    pkg = entry["package"]
    extra = (entry.get("analysis") or {}).get("extra") or {}
    try:
        found = sources.fetch_rift(pkg, entry.get("title") or pkg, extra.get("canonical_name"),
                                   entry.get("quest_package"), Path(entry["game_dir"]) / entry["exe"],
                                   oculus="LibOVR" in ((entry.get("analysis") or {}).get("xr") or ""))
    except Exception as exc:  # noqa: BLE001 - artwork is optional
        if reporter:
            reporter.log(f"{entry.get('title')}: no artwork ({exc})")
        return {}
    update = {"art_source": found.get("source") or "none"}  # "none": don't retry on every start
    if found.get("quest_package") and not entry.get("quest_package"):
        update["quest_package"] = found["quest_package"]
    if found.get("oculus_app_id"):
        update["oculus_app_id"] = found["oculus_app_id"]
    if found.get("title"):  # a name the user chose stays (a reset of it brings the store's)
        update["auto_title" if entry.get("title_locked") else "title"] = found["title"]
    library.upsert_game(pkg, **update)
    try:
        thumbs.prewarm(pkg)
    except Exception:  # noqa: BLE001
        pass
    if reporter:
        reporter.log(f"{entry.get('title')}: artwork from {found.get('source') or 'nowhere'}")
    return found


def fetch_art(package: str, reporter: Reporter | None = None) -> dict:
    """(Re)fetch artwork for any game in the library."""
    entry = library.game(package)
    (artwork.artwork_dir(package) / artwork.PICKED).unlink(missing_ok=True)  # "find automatically" replaces a pick
    if entry.get("kind") == "rift":
        return _rift_art(entry, reporter)
    out, _ = artwork.fetch(package, Path(entry["apk"]) if entry.get("apk") else None, refresh=True)
    found = artwork.source(package).split(",")[0]
    if not found:
        found = "icon" if any(out.glob("icon.*")) else "none"
    if found not in ("icon", "none"):
        library.upsert_game(package, art_source=found)
    return {"source": found}


def fetch_details(package: str, reporter: Reporter | None = None) -> dict:
    """Description, genres, developer/publisher, release date, links and screenshots (see artwork/details.py)."""
    from .artwork import details, thumbs

    entry = library.game(package)
    try:
        d = details.fetch_details(entry)
    except Exception as exc:  # noqa: BLE001 - details are optional
        if reporter:
            reporter.log(f"{entry.get('title')}: no details ({exc})")
        d = {"sources": [], "fetched": time.time()}
    library.upsert_game(package, details=d)
    for shot in details.screenshot_files(package):
        try:
            thumbs.thumb(shot, 480, shot.stem)
        except Exception:  # noqa: BLE001
            pass
    if reporter:
        reporter.log(f"{entry.get('title')}: details from {', '.join(d.get('sources') or []) or 'nowhere'}"
                     + (f", {len(d.get('screenshots') or [])} screenshots" if d.get("screenshots") else ""))
    return d


def set_exe(package: str, exe: str) -> dict:
    """The user picked the program that starts a Rift game: re-analyze with it (keeps recipe choices and tags)."""
    entry = library.game(package)
    if entry and is_linux(entry):  # a Linux app: the same source again, with this program
        folder = Path(entry["game_dir"])
        if not (folder / exe).is_file():
            raise FileNotFoundError(folder / exe)
        source = ((entry.get("analysis") or {}).get("extra") or {}).get("source") or entry["game_dir"]
        return add_linux_app(source, exe=exe)
    if not entry or entry.get("kind") != "rift":
        raise ValueError(f"{package} is not a Rift game")
    folder = Path(entry["game_dir"])
    if not (folder / exe).is_file():
        raise FileNotFoundError(folder / exe)
    return add_rift_game(folder, exe=exe, force=True)


def steam_title(entry: dict) -> str:
    """Name for the Steam library: "<Title> (Quest)" / "(Rift)" while both versions of a game are in the library."""
    from .core.titles import display_title, twins

    return display_title(entry, twins(library.games()))


TITLE_MAX = 128  # (the agent cuts Steam shortcut names to the same length)


def clean_title(title: str | None) -> str:
    """A name as the user typed it, made one line: no control characters, spaces collapsed, at most TITLE_MAX."""
    text = " ".join("".join(c if c.isprintable() else " " for c in str(title or "")).split())
    return text[:TITLE_MAX]


def store_title(entry: dict) -> str | None:
    """The store's name for a game when FramePort fetched one (Meta store art comes with it), else None."""
    from .artwork.fetch import artwork_dir

    try:
        f = artwork_dir(entry["package"]) / "title.txt"
        return clean_title(f.read_text(encoding="utf-8")) or None if f.is_file() else None
    except OSError:
        return None


def automatic_title(entry: dict) -> str:
    """The name FramePort gives a game by itself (what Rename… → reset brings back): the current title unless the user
    (or an install link) chose one; then the automatic name remembered at that moment, else the store's name or the
    APK's label."""
    if not entry.get("title_locked"):
        return entry.get("title") or entry["package"]
    return entry.get("auto_title") or store_title(entry) or (entry.get("analysis") or {}).get("label") or \
        entry["package"]


def title_suggestions(entry: dict) -> list[str]:
    """Other names the Rename dialog offers: the automatic name and the store's name (when they differ from the
    current title)."""
    current = entry.get("title") or entry["package"]
    out = []
    for t in (automatic_title(entry), store_title(entry)):
        if t and t != current and t not in out:
            out.append(t)
    return out


def rename_game(package: str, title: str | None, *, refresh_details: bool = True) -> dict:
    """Rename a game in the library. The new title is locked (scans, artwork and store lookups and catalog updates
    keep it); an empty title or the automatic name unlocks it again. Returns the entry. Installed copies keep their
    old Steam name until sync_title (or the next install) updates them."""
    if library.game(package) is None:
        raise ValueError(f"{package} is not in the library")
    title = clean_title(title)
    old: dict = {}

    def change(g: dict) -> None:
        from .artwork.details import title_matched

        old.update(title=g.get("title"), title_matched=title_matched(g))
        auto = automatic_title(g)
        if not title or title == auto:
            g["title"] = auto
            g.pop("title_locked", None)
            g.pop("auto_title", None)
        else:
            g.setdefault("auto_title", auto)
            g["title"] = title
            g["title_locked"] = True
        if g["title"] != old["title"] and old["title_matched"]:
            g.pop("details", None)
        if g["title"] != old["title"] and any(w != PC_LABEL for w in g.get("installs") or {}):
            g["steam_name_stale"] = True  # the Frame's Steam library shows the old name until sync_title
    entry = library.update_game(package, change)
    if entry.get("title") != old.get("title"):
        if old["title_matched"]:
            from .artwork.details import clear_screenshots

            clear_screenshots(package)
            if refresh_details:
                fetch_details(package)
                entry = library.game(package)
        try:  # FramePort's own cover/banner (no store art) are coloured by the name: make them again
            from .artwork.steam import ensure_cover

            ensure_cover(package)
        except Exception:  # noqa: BLE001 - artwork is optional
            pass
    return entry


def sync_title(package: str, target: Target, reporter: Reporter) -> dict:
    """Give an installed game its library name in Steam (after Rename…): the Frame (agent v77 `rename`, same shortcut
    appid, Steam restarts once) or this PC's Steam (PC VR games)."""
    entry = library.game(package)
    title = steam_title(entry)
    if target.kind == "pc":
        return target.rename(package, title, reporter)
    result = target.update_steam_art(package, reporter, title=title)
    library.update_game(package, lambda g: (g.pop("steam_name_stale", None), g.pop("steam_art_stale", None)))
    return result


def is_rift(entry: dict) -> bool:
    return entry.get("kind") == "rift"


def is_linux(entry: dict) -> bool:
    """A native arm64 Linux app (AppImage / folder / archive), installed as it is (GitHub #31)."""
    return entry.get("kind") == "linux"


def analysis_warnings(entry: dict) -> list[str]:
    """Blockers read from a Quest/Android game's APK, for the CLI (the game page shows them as callouts)."""
    if is_rift(entry) or is_linux(entry) or not entry.get("analysis"):
        return []
    out = engine.blocker_notes(library.analysis_from_dict(entry["analysis"]))
    if missing_obb(entry):
        out.append(MISSING_OBB_NOTE.format(package=entry.get("package", "<package>")))
    for o in misnamed_obbs(entry):
        out.append(MISNAMED_OBB_NOTES[o.reason].format(name=o.name, wanted=o.wanted))
    return out


MISNAMED_OBB_NOTES = {
    "another-app": "The data file {name} is named for another app, so the game won't find it: rename it to {wanted} "
                   "(or use the .obb that belongs to this APK), scan again and install it again.",
    "duplicate": "The data file {name} looks like a copy of {wanted}, which is there too: the game only reads "
                 "{wanted}, so the copy can go.",
    "ambiguous": "Several data files could be {wanted} (e.g. {name}): keep the right one, rename it to {wanted}, "
                 "scan again and install it again.",
    "unclear-version": "The data file {name} has no version number in its name, so the number at its end may be "
                       "the version: rename it to the name the game expects (e.g. {wanted}), scan again and install "
                       "it again.",
}


def misnamed_obbs(entry: dict) -> list:
    """Expansion files (quest_dump.ObbName) whose names the game won't find and that FramePort can't fix by itself,
    e.g. a renamed build's main.1716.com.beatgames.beatsaber.lj369vr.obb next to com.beatgames.beatsaber (GitHub
    #129). Library fields only (no disk access)."""
    return [o for o in _obb_names(entry) if not o.rename]


def renamed_obbs(entry: dict) -> list:
    """Expansion files installed on the Frame under the name the game looks for, e.g. a download's
    main.203.com.Armature.VR4-003.obb as main.203.com.Armature.VR4.obb (GitHub #450/#481); the PC's file keeps its
    name. Library fields only."""
    return [o for o in _obb_names(entry) if o.rename]


def _obb_names(entry: dict) -> list:
    pkg = entry.get("package") or ""
    if is_rift(entry) or is_linux(entry) or not pkg:
        return []
    return quest_dump.obb_names(pkg, (entry.get("data_manifest") or {}) or (entry.get("data_files") or []))


MISSING_OBB_NOTE = ("This game's data file (.obb) wasn't found next to the APK. Put the .obb files in a folder named "
                    "{package} (or obb/) next to the APK and add the folder again; without it the game hangs at start.")


def missing_obb(entry: dict) -> bool:
    """A Quest game whose APK expects an OBB (Unreal, Unity split builds, CryEngine) but no data folder was
    found next to it (GitHub #85: TRIANGLE STRATEGY hung silently after OVRPlugin's JNI_OnLoad). Library fields
    only: no disk access (used by the game page)."""
    if is_rift(entry) or is_linux(entry):
        return False
    extra = (entry.get("analysis") or {}).get("extra") or {}
    return bool(extra.get("expects_obb")) and not (entry.get("data_dir") and entry.get("data_bytes") != 0)


def add_linux_app(path: Path | str, reporter: Reporter | None = None, exe: str | None = None,
                  replace: str | None = None) -> dict:
    """Add a Linux app to the library (no conversion: it's installed as it is): arm64, or x86_64 (run through FEX on
    the Frame). `exe` overrides the program FramePort picked (relative to the app's folder). replace: the package of
    the library entry this is a newer version of (replace_linux_app): it keeps that package, its name and its art."""
    from .analysis import linux
    from .core.models import Recipe

    path = Path(path)
    info = linux.inspect(path)
    if replace and not exe and not info["files"]:  # a folder: the program the app started before, if it's still there
        before = (library.game(replace) or {}).get("exe")
        if before and before != info["exe"] and (Path(info["root"]) / before).is_file():
            exe = before
    if exe:
        info["exe"] = exe
    x86 = info["machine"] == linux.EM_X86_64
    if not linux.runs_on_frame(info["machine"]):
        raise ValueError(f"{path.name} is built for machine {info['machine']}, not arm64 (aarch64) or x86_64: it "
                         "can't run on the Frame. Look for an aarch64/arm64 download of it.")
    if x86 and reporter:
        reporter.log(f"{path.name} is an x86_64 build: the Frame runs it through FEX (x86 translation; an arm64 "
                     "build runs faster if there is one)")
    package = replace or f"linux.{linux.slug(info['title'])}"
    if reporter:
        reporter.log(f"{info['title']}: program {info['exe']}{' (AppImage)' if info['appimage'] else ''}"
                     f"{', OpenXR (VR)' if info['openxr'] else ''}")
    recipe = Recipe(package=package, title=info["title"], overport=False, as_is=True, source="heuristics")
    analysis = {"package": package, "label": info["title"], "engine": "Linux", "xr": "OpenXR" if info["openxr"]
                else "none", "abis": ["x86_64" if x86 else "arm64-v8a"], "libs": [],
                "extra": {**info, "vr_kind": "openxr" if info["openxr"] else "none", "x86_64": x86,
                          "source": str(path)}}
    old = library.game(package) or {}
    root = Path(info["root"])
    try:  # what an install uploads (the library's size sort, the Frame's free-space check)
        size = sum((root / f).stat().st_size for f in info["files"]) if info["files"] else \
            sum(f.stat().st_size for f in root.rglob("*") if f.is_file())
    except OSError:
        size = 0
    fields = dict(kind="linux", name=path.name, apk=None, game_dir=info["root"], exe=info["exe"], data_dir=None,
                  origin=str(path.parent), analysis=analysis, suggested=library.recipe_to_dict(recipe),
                  data_bytes=size)
    if not old:
        fields.update(title=info["title"], recipe=library.recipe_to_dict(recipe), status="unknown")
    library.upsert_game(package, **fields)
    if replace:  # a newer version: the artwork stays as it is
        return library.game(package)
    try:
        from .artwork import fetch

        fetch.artwork_dir(package)
        from .artwork import sources, steam

        icon = None if info["files"] else linux.find_icon(root)  # a lone AppImage's icon comes from the Frame
        if icon:
            sources.apply_app_icon(package, icon.read_bytes())
        steam.ensure_cover(package)  # placeholder art (name on a colour) until the user picks some
    except Exception:  # noqa: BLE001 - artwork is optional
        pass
    return library.game(package)


USER_FOLDERS = ("Downloads", "Desktop", "Documents", "Download")


def _shared_folder(folder: Path) -> bool:
    """A folder a lone program shouldn't take with it to the Frame: home, a user folder (Downloads…) or a drive root."""
    folder = folder.resolve()
    if folder.parent == folder or (str(folder).startswith("/mnt/") and str(folder).rstrip("/").count("/") <= 2):
        return True
    if folder == Path.home() or folder.name in USER_FOLDERS:
        return True
    try:
        from .core import winhost

        prof = winhost.env_path("USERPROFILE") if winhost.available() else None
        return bool(prof) and (folder == prof or folder.parent == prof and folder.name in USER_FOLDERS)
    except Exception:  # noqa: BLE001
        return False


def add_windows_exe(exe: Path | str, reporter: Reporter | None = None) -> dict:
    """Add one Windows program (.exe): a game folder whose program is that exe, run by Proton on the Frame (flat
    unless a VR runtime is found). A program in Downloads, the home folder or a drive root is copied alone into
    FramePort's data folder first, so an install doesn't upload everything next to it."""
    import shutil

    from .core.paths import user_data_dir

    exe = Path(exe)
    if exe.suffix.lower() != ".exe" or not exe.is_file():
        raise ValueError(f"{exe.name} isn't a Windows program (.exe)")
    folder = exe.parent
    if _shared_folder(folder):
        from .analysis import linux

        folder = user_data_dir() / "windows-apps" / linux.slug(exe.stem)
        folder.mkdir(parents=True, exist_ok=True)
        if not (folder / exe.name).exists() or (folder / exe.name).stat().st_size != exe.stat().st_size:
            if reporter:
                reporter.log(f"copying {exe.name} into {folder} (it sits in a shared folder)")
            shutil.copy2(exe, folder / exe.name)
    entry = add_rift_game(folder, reporter, exe=exe.name, force=True, art=True)
    if entry is None:
        raise ValueError(f"{exe.name} couldn't be added")
    return library.upsert_game(entry["package"], exe_confirmed=True)


def _linked_game(path: Path, report: ScanReport, reporter: Reporter | None) -> dict | None:
    """The library entry a downloaded APK belongs to when the scan found it as a game the library already has (an
    install-link update: the older download is gone, so the scan took the new one as "moved"/"updated" and returned
    nothing). If the scan left the library's copy (still there: "other copy"/"other version"), the link wins: the
    entry switches to the download like "Update with a newer APK…"."""
    for item in report.moved + report.updated:
        if _same_path(item["path"], path):
            return library.game(item["package"])
    for item in report.other_version + report.other_copy:
        if _same_path(item["path"], path):
            return replace_apk(item["package"], path, reporter)["entry"]
    return None


def add_from_link(manifest, path: Path, reporter: Reporter | None = None, icon: Path | None = None) -> dict:
    """Add a build downloaded from an install link (deeplink.download) to the library: an APK (with any OBB files
    next to it), a Linux build or a Windows program. A manifest's name becomes the title (FrameDrop: "name is what
    shows up in Steam"); a direct file link keeps the title FramePort finds."""
    from . import deeplink

    kind = deeplink.classify(path.name)
    if kind == deeplink.APK:
        report = ScanReport()
        added = add_path(path, reporter, art=True, report=report)
        entry = added[0] if added else _linked_game(path, report, reporter)
        if entry is None:
            raise ValueError(f"{path.name} couldn't be read as an Android app")
    elif kind == deeplink.LINUX:
        entry = add_linux_app(path, reporter)
    elif kind == deeplink.EXE:
        entry = add_windows_exe(path, reporter)
    else:
        raise ValueError(f"FramePort can't install {path.name}")
    pkg = entry["package"]
    fields = {"link": {"source": manifest.source, "name": manifest.name, "time": time.time(),
                       "version": manifest.version, "direct": manifest.direct}}
    old_link = entry.get("link") or {}
    renamed = entry.get("title_locked") and old_link.get("name") and entry.get("title") != old_link.get("name")
    if not manifest.direct and not renamed:  # a manifest (not a bare file link) names it, unless the user renamed it
        fields.update(title=manifest.name, title_locked=True)
        if not entry.get("title_locked"):  # what Rename… → reset brings back
            fields["auto_title"] = entry.get("title") or pkg
    # FramePort's manifest extension: a description where no store has one, the icon unless the user picked one
    details = dict(library.game(pkg).get("details") or {})
    if manifest.description and not details.get("description"):
        details.update(description=manifest.description, sources=[*(details.get("sources") or []), "link"])
        fields["details"] = details
    library.upsert_game(pkg, **fields)
    with library.edit() as data:  # this download is the version the manifest offered
        data["games"].get(pkg, {}).pop("link_update", None)
    if icon:
        from .artwork import fetch, sources

        try:
            if not (fetch.artwork_dir(pkg) / fetch.PICKED).exists():  # the user's own pick stays
                sources.apply_custom(pkg, "icon", icon)
        except Exception as exc:  # noqa: BLE001 - artwork is optional
            if reporter:
                reporter.log(f"icon from the link not used: {exc}")
    return library.game(pkg)


LINK_CHECK_HOURS = 6


def link_installed_version(g: dict) -> str:
    """The version of a game from an install link that updates are compared against: the one its manifest named,
    else the APK's own versionName from the analysis (manifests that named no version, e.g. a first release), else
    "". No file access: the game page calls it while drawing."""
    version = (g.get("link") or {}).get("version")
    if version:
        return str(version)
    if is_rift(g) or is_linux(g):
        return ""
    return str((g.get("analysis") or {}).get("version") or "")


def check_link_updates(force: bool = False, reporter: Reporter | None = None) -> list[str]:
    """Fetch the manifest of every game installed from an install link whose manifest named a version again, and mark
    the ones with a newer version (`link_update` = {"version", "checked"}; cleared when the manifest no longer offers
    one). Runs at most every LINK_CHECK_HOURS unless `force`; off with setting `links.check_updates`. Returns the
    packages that have an update now. A manifest that can't be fetched leaves the game as it was."""
    from . import deeplink

    if not force and (not library.setting("links.check_updates", True)
                      or time.time() - float(library.setting("links.last_update_check", 0) or 0)
                      < LINK_CHECK_HOURS * 3600):
        return [g["package"] for g in library.games() if g.get("link_update")]
    library.set_setting("links.last_update_check", time.time())
    found = {}
    for g in library.games():
        link, current = g.get("link"), link_installed_version(g)
        if not deeplink.can_check_updates(link, current):
            continue
        try:
            m = deeplink.check_update(link, current)
        except Exception as exc:  # noqa: BLE001 - offline, moved manifest…: try again next time
            if reporter:
                reporter.log(f"{g['package']}: update check failed: {exc}")
            continue
        found[g["package"]] = {"version": m.version, "checked": time.time(), "current": current} if m else None
    with library.edit() as data:
        for pkg, offer in found.items():
            if pkg not in data["games"]:
                continue
            if offer:
                data["games"][pkg]["link_update"] = offer
            else:
                data["games"][pkg].pop("link_update", None)
    return [g["package"] for g in library.games() if g.get("link_update")]


def is_overlay_app(entry: dict) -> bool:
    """A SteamVR overlay app (fpsVR & co.): installed for SteamVR to draw over games; no launch test."""
    if is_linux(entry):
        return linux_overlay(entry) is not None
    if not is_rift(entry) or not entry.get("recipe"):
        return False
    return "pcvr.vr_overlay" in library.recipe_from_dict(entry["recipe"]).patches


def linux_overlay(entry: dict) -> dict | None:
    """A Linux app that is a SteamVR overlay app (analysis "vr_overlay"; the entry's "vr_overlay" field turns it off,
    "vr_overlay_autostart" = start with SteamVR, default on): the agent's overlay argument, else None."""
    from .analysis import vroverlay

    extra = (entry.get("analysis") or {}).get("extra") or {}
    if not extra.get("vr_overlay") or entry.get("vr_overlay", True) is False:
        return None
    return vroverlay.install_args(extra, entry.get("vr_overlay_autostart", True) is not False)


def rift_overlay(entry: dict, recipe) -> dict | None:
    """pcvr.vr_overlay → the agent's overlay argument (None: not an overlay app)."""
    from .analysis import vroverlay

    if "pcvr.vr_overlay" not in recipe.patches:
        return None
    extra = (entry.get("analysis") or {}).get("extra") or {}
    return vroverlay.install_args(extra, recipe.params("pcvr.vr_overlay").get("autostart", True) is not False)


def install_linux(package: str, target: Target, reporter: Reporter, add_to_library: bool = True) -> dict:
    entry = library.game(package)
    extra = (entry.get("analysis") or {}).get("extra") or {}
    result = target.install_linux(package, steam_title(entry), Path(entry["game_dir"]), entry["exe"],
                                  extra.get("files"), bool(extra.get("appimage")), bool(extra.get("openxr")),
                                  reporter, x86_64=bool(extra.get("x86_64")),
                                  desktop_entry=entry.get("desktop_entry", True) is not False,
                                  desktop_icon=entry.get("desktop_icon", True) is not False,
                                  overlay=linux_overlay(entry), **_source_args(entry, target.label))
    if extra.get("x86_64"):
        reporter.check("x86 translation", True, "runs through FEX on SteamOS's x86 system (its libraries come from "
                                                 "there; not checked ahead)")
    elif result.get("missing_libraries"):
        reporter.check("Libraries on the Frame", False, "missing: " + ", ".join(result["missing_libraries"]) +
                       " (SteamOS doesn't have them and the app doesn't bundle them: it won't start)")
    else:
        reporter.check("Libraries on the Frame", True, "everything the app needs is there")
    if add_to_library:
        target.add_to_library([package], reporter)
    _record_install(package, target.label, {"exe": entry["exe"], "result": result, "time": time.time(),
                                            "source_id": entry.get("source_id")})
    return result


def _data_newer(entry: dict, manifest: dict | None, label: str) -> bool:
    """A Quest game's data file changed on this PC after its last install on this target (stat only, GitHub #742):
    a file of the same size could differ, so Update on Frame runs the data update and installer.resend_same_size
    compares sampled hashes. Without an install record nothing is assumed (the sizes decide, as before)."""
    from .install.installer import changed_since

    since = float(((entry.get("installs") or {}).get(label) or {}).get("time") or 0)
    if not manifest or not since or not entry.get("data_dir"):
        return False
    root = Path(entry["data_dir"])
    return any(changed_since(root / rel, since) for rel in manifest)


def _source_args(entry: dict, label: str) -> dict:
    """source_id (recorded with the install, GitHub #161: a newer version was added) and changed_since for a Linux
    app / PC VR game install: the last install there. Files the Frame has with the same size that changed on this PC
    after it are compared by a sampled hash and sent again when they differ (GitHub #742; 0 = the last install is
    unknown: every such file is compared)."""
    rec = (entry.get("installs") or {}).get(label) or {}
    out = {"changed_since": float(rec.get("time") or 0)}
    if entry.get("source_id"):
        out["source_id"] = entry["source_id"]
    return out


def add_game(src: SourceGame, reporter: Reporter | None = None) -> dict:
    if reporter:
        reporter.log(f"analyzing {src.apk.name}")
    from .core.models import data_manifest

    manifest = data_manifest(src.data_dir, src.data_files)
    a = analyze(src.apk, data_bytes=sum(manifest.values()))
    a.extra["lang_packs"] = langpacks.find_tags(_data_folder(src))
    a.extra["asset_files"] = langpacks.find_content_files(_data_folder(src))
    recipe = engine.suggest(a)
    old = library.game(a.package) or {}
    # a name the user chose (Rename…, an install link) stays when the game is scanned again
    names = {"auto_title": recipe.title or a.label} if old.get("title_locked") else {"title": recipe.title or a.label}
    # a recipe the user edited stays when the game is scanned again (only the suggestion is refreshed, like Analyze
    # again); a derived one follows the new analysis
    pick = library.recipe_pick(old)  # a recipe chosen from the catalog stays chosen (#508)
    mine = engine.suggest(a, pick=pick) if pick else recipe
    own = {} if (old.get("recipe") or {}).get("source") == "user" else \
        {"recipe": library.recipe_to_dict(mine), "status": mine.status}
    return library.upsert_game(
        a.package, **names, name=src.name, apk=str(src.apk),
        data_dir=str(src.data_dir) if src.data_dir else None, data_files=src.data_files,
        data_bytes=sum(manifest.values()), data_manifest=manifest, source_sha256=builder.sha256(src.apk),
        origin=str(src.origin), bundle=str(src.bundle) if src.bundle else None,
        analysis=a.to_dict(), suggested=library.recipe_to_dict(recipe), **own,
    )


def reanalyze(package: str, reporter: Reporter | None = None) -> dict:
    """Read a Quest/Android game's APK again (e.g. after FramePort learned to detect something new). The suggestion is
    refreshed; the recipe too unless the user changed it (then their choices stay)."""
    entry = library.game(package)
    if entry is None or is_rift(entry) or is_linux(entry):
        raise ValueError("only Quest/Android games can be analyzed again")
    return _store_analysis(package, _analyze_entry(entry, reporter))


class WrongPackage(ValueError):
    """The picked APK is another app than the game it should update."""


def replace_apk(package: str, apk: Path, reporter: Reporter | None = None, found: SourceGame | None = None) -> dict:
    """A newer APK for a Quest/Android game already in the library (GitHub #161): the entry points at it from now on.
    Its title, art, tags and the user's own recipe stay (a suggested recipe follows the new analysis, like Analyze
    again). The game data stays where it was unless the new APK's folder brings its own. found: the game as a scan
    found it (its data folder). Returns {"entry", "older": the new versionCode is lower than the old one's,
    "old_version", "new_version"}."""
    entry = library.game(package)
    if entry is None or is_rift(entry) or is_linux(entry):
        raise ValueError("only Quest/Android games can get a newer APK")
    apk = Path(apk)
    src = found or quest_dump.from_path(apk, reporter)
    if src is not None and src.bundle is not None:  # an app bundle: its unpacked APK
        apk = src.apk
    new_pkg, new_vc = quest_dump._apk_ids(apk)
    if src is None or new_pkg is None:
        raise ValueError(f"{apk.name} isn't a readable APK")
    if new_pkg != package:
        raise WrongPackage(f"{apk.name} is {new_pkg}, not {package}")
    old_apk = Path(entry["apk"]) if entry.get("apk") else None
    old_vc = quest_dump._apk_ids(old_apk)[1] if old_apk and old_apk.is_file() else None
    if src.data_dir is None and entry.get("data_dir"):  # no data next to the new APK: keep the game's data
        src = dataclasses.replace(src, data_dir=Path(entry["data_dir"]), data_files=entry.get("data_files"))
    if reporter:
        reporter.log(f"analyzing {apk.name}")
    a = analyze(apk, data_bytes=src.data_bytes())
    a.extra["lang_packs"] = langpacks.find_tags(_data_folder(src))
    a.extra["asset_files"] = langpacks.find_content_files(_data_folder(src))
    fields = dict(apk=str(apk), data_dir=str(src.data_dir) if src.data_dir else None, data_files=src.data_files,
                  data_bytes=src.data_bytes(), source_sha256=builder.sha256(apk),
                  bundle=str(src.bundle) if src.bundle else None)
    if found is not None:  # found by a scan: where it was found
        from .core.models import data_manifest

        fields.update(name=src.name, origin=str(src.origin) if src.origin else entry.get("origin"),
                      data_manifest=data_manifest(src.data_dir, src.data_files))
    library.upsert_game(package, **fields)
    stored = _store_analysis(package, a)
    return {"entry": stored, "older": bool(old_vc and new_vc and new_vc < old_vc), "old_version": old_vc,
            "new_version": new_vc}


def _looks_different(before: str | None, now: str | None) -> bool:
    """A newer version whose name has little in common with the old one's (maybe another app): the caller warns."""
    import difflib

    a, b = _norm_title(before or ""), _norm_title(now or "")
    if not a or not b or a in b or b in a:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() < 0.5


def _mark_source_replaced(package: str, **fields) -> dict:
    """A Linux app or PC VR game got a newer version: a new source id, which installs record (in the deployment's
    recipe); an install without it shows the game as outdated (ui.components.source_replaced)."""
    import uuid

    return library.upsert_game(package, source_id=uuid.uuid4().hex[:12], source_updated=time.time(), **fields)


def replace_linux_app(package: str, path: Path | str, reporter: Reporter | None = None) -> dict:
    """A newer version of a Linux app already in the library (GitHub #161): an AppImage/archive or a folder, analysed
    like "Add a Linux app…" (program, arm64/x86_64, AppImage, OpenXR). The app keeps its package (so its Steam
    shortcut on the Frame), name, artwork, tags and switches (Desktop Mode entry, overlay app); a folder keeps the
    program chosen before if it's still there. Returns {"entry", "different": its name looks like another app's,
    "name": the new version's own name}."""
    entry = library.game(package)
    if entry is None or not is_linux(entry):
        raise ValueError("only Linux apps can get a newer version this way")
    before = ((entry.get("analysis") or {}).get("label")) or entry.get("title")
    old_source = ((entry.get("analysis") or {}).get("extra") or {}).get("source")
    if reporter:
        reporter.log(f"reading {Path(path).name}")
    stored = add_linux_app(path, reporter, replace=package)
    name = (stored.get("analysis") or {}).get("label")
    stored = _mark_source_replaced(package, replaced_source=old_source)
    return {"entry": stored, "different": _looks_different(before, name), "name": name}


def replace_rift_game(package: str, folder: Path | str, reporter: Reporter | None = None) -> dict:
    """A newer version of a PC VR (Rift) game already in the library (GitHub #161): its new game folder, analysed like
    a scanned one (programs, VR runtimes, fingerprint). The game keeps its package, name, artwork, tags and the user's
    own recipe; a program the user confirmed stays if the new folder has it at the same place, else FramePort picks
    one again (exe_confirmed False when that's unclear: the caller asks). The old folder is left out of later scans.
    Returns {"entry", "different", "name", "exe_changed"}."""
    entry = library.game(package)
    if entry is None or not is_rift(entry):
        raise ValueError("only PC VR games can get a newer version folder")
    folder = Path(folder)
    if not folder.is_dir():
        raise ValueError(f"{folder} isn't a folder")
    other = _existing_rift(folder)
    if other and other["package"] != package:
        raise ValueError(f"{folder.name} is already in the library as {other.get('title') or other['package']}")
    before = (entry.get("analysis") or {}).get("label") or entry.get("title")
    old_dir, old_exe = entry.get("game_dir"), entry.get("exe")
    keep = old_exe if entry.get("exe_confirmed") and old_exe and (folder / old_exe).is_file() else None
    stored = add_rift_game(folder, reporter, exe=keep, force=True, replace=entry)
    if stored is None:
        raise ValueError(f"no game program found in {folder.name}")
    replaced = [d for d in (entry.get("replaced_dirs") or []) + [old_dir] if d and d != str(folder)]
    # build=None: the next install checks the new folder first (prepare_rift); the exe's checksum comes from there
    stored = _mark_source_replaced(package, build=None, replaced_dirs=list(dict.fromkeys(replaced)))
    name = (stored.get("analysis") or {}).get("label")
    return {"entry": stored, "different": _looks_different(before, name), "name": name,
            "exe_changed": stored.get("exe") != old_exe}


def replace_source(package: str, path: Path | str, reporter: Reporter | None = None) -> dict:
    """A newer version of any game in the library: an APK (Quest/Android), an app file or folder (Linux) or a game
    folder (PC VR). See replace_apk, replace_linux_app, replace_rift_game."""
    entry = library.game(package)
    if entry is None:
        raise ValueError(f"{package} isn't in the library")
    if is_linux(entry):
        return replace_linux_app(package, path, reporter)
    if is_rift(entry):
        return replace_rift_game(package, path, reporter)
    return replace_apk(package, Path(path), reporter)


def _analyze_entry(entry: dict, reporter: Reporter | None = None):
    src = source_of(entry)
    if reporter:
        reporter.log(f"analyzing {src.apk.name}")
    a = analyze(src.apk, data_bytes=src.data_bytes())
    a.extra["lang_packs"] = langpacks.find_tags(_data_folder(src))
    a.extra["asset_files"] = langpacks.find_content_files(_data_folder(src))
    return a


def _store_analysis(package: str, a) -> dict:
    """Replace only the entry's analysis and suggestion; the recipe follows unless it is the user's own (tags, art,
    title, builds and installs are untouched)."""
    suggested = engine.suggest(a)

    def change(g: dict) -> None:
        g["analysis"] = a.to_dict()
        g["suggested"] = library.recipe_to_dict(suggested)
        g.pop("analysis_failed", None)
        # checked under the library lock: the user may have saved a recipe while the APK was read
        if library.recipe_from_dict(g.get("recipe") or {"package": package}).source != "user":
            pick = library.recipe_pick(g)  # a recipe chosen from the catalog stays chosen (#508)
            mine = engine.suggest(a, pick=pick) if pick else suggested
            g["recipe"] = library.recipe_to_dict(mine)
            g["status"] = mine.status
    return library.update_game(package, change)


def analysis_outdated(entry: dict) -> bool:
    """A Quest/Android entry analysed by an older FramePort (fields newer patches depend on are missing) whose APK is
    still there, and whose re-analysis didn't already fail for this analysis version. Rift/Linux entries: no."""
    from .analysis.detect import ANALYSIS_VERSION

    a = entry.get("analysis")
    if not isinstance(a, dict) or not entry.get("apk") or is_rift(entry) or is_linux(entry):
        return False
    if str(a.get("package") or "").startswith("rift."):
        return False
    if ((a.get("extra") or {}).get("analysis_version") or 0) >= ANALYSIS_VERSION:
        return False
    if entry.get("analysis_failed") == ANALYSIS_VERSION:
        return False
    try:
        return Path(entry["apk"]).is_file()  # on a drive that isn't connected now: tried again at a later start
    except OSError:
        return False


def outdated_analyses() -> list[str]:
    return [g["package"] for g in library.games() if analysis_outdated(g)]


def refresh_analyses(packages: list[str] | None = None, reporter: Reporter | None = None) -> int:
    """Analyse again the entries an older FramePort analysed (see detect.ANALYSIS_VERSION): runs in the background at
    start (GUI) and before a build (CLI and GUI). Only the APK analysis (no OVRPort, no Cpp2IL). An APK that can't be
    read leaves the entry as it was and is marked, so it isn't read again at every start. Returns how many changed."""
    from .analysis.detect import ANALYSIS_VERSION

    todo = outdated_analyses() if packages is None else \
        [p for p in packages if analysis_outdated(library.game(p) or {})]
    done = 0
    for i, pkg in enumerate(todo):
        entry = library.game(pkg)
        if entry is None or not analysis_outdated(entry):
            continue
        if reporter:
            reporter.check_cancel()
            reporter.progress(i / len(todo), entry.get("title") or pkg)
        try:
            a = _analyze_entry(entry, reporter)
        except Exception as exc:  # noqa: BLE001 - unreadable APK: keep the old analysis, don't retry every start
            if reporter:
                reporter.log(f"{pkg}: couldn't analyze the APK again: {exc}")
            library.update_game(pkg, lambda g: g.__setitem__("analysis_failed", ANALYSIS_VERSION))
            continue
        if a.package != pkg:  # a different APK at that path now: leave the entry alone
            library.update_game(pkg, lambda g: g.__setitem__("analysis_failed", ANALYSIS_VERSION))
            continue
        _store_analysis(pkg, a)
        done += 1
    return done


def _data_folder(src: SourceGame) -> Path | None:
    """The data folder when all of it is the game's data (language packs and content files are looked for there);
    None when only expansion files found by name are (that folder also holds other things, e.g. the APK)."""
    return None if src.data_files is not None else src.data_dir


def data_paths(entry: dict) -> list[Path]:
    """A Quest game's data on this PC: its data folder, or only its expansion files when those were found by name."""
    if not entry.get("data_dir"):
        return []
    d = Path(entry["data_dir"])
    return [d / n for n in entry["data_files"]] if entry.get("data_files") is not None else [d]


def source_of(entry: dict) -> SourceGame:
    return SourceGame(entry.get("name") or entry["package"], Path(entry["apk"]),
                      Path(entry["data_dir"]) if entry.get("data_dir") else None,
                      Path(entry["origin"]) if entry.get("origin") else None, data_files=entry.get("data_files"))


def check_source(entry: dict) -> SourceGame:
    from .errors import MissingGameSource

    src = source_of(entry)
    if not src.apk.is_file() and entry.get("bundle") and Path(entry["bundle"]).exists():
        # FramePort's unpacked copy of an app bundle is gone (data folder cleaned up, a new PC): unpack it again
        from .sources import bundles

        plan = bundles.prepare(Path(entry["bundle"]))
        if plan.package == entry.get("package") and plan.apk_path != src.apk:  # (the bundle changed)
            library.upsert_game(entry["package"], apk=str(plan.apk_path),
                                data_dir=str(plan.data_dir) if plan.data_dir else entry.get("data_dir"))
            src = source_of(library.game(entry["package"]) or entry)
    if not src.apk.is_file():
        raise MissingGameSource(src.apk)
    if src.data_dir is not None:
        if not src.data_dir.is_dir():
            raise MissingGameSource(src.data_dir, "data folder")
        # only files the user picked: the folder's other files can change (newer OBBs) and are listed again at build
        for name in src.data_files or ():
            path = src.data_dir / name
            if not path.is_file():
                raise MissingGameSource(path, "data file")
    return src


def set_recipe(package: str, recipe: Recipe) -> None:
    """Save a game's recipe. A 32-bit game with the bridge turned on (also by hand) loses what the bridge replaces
    (OVRPort, the 64-bit library fixes): `recipe` is changed in place, callers redraw from it."""
    entry = library.game(package) or {}
    if entry.get("analysis") and not is_rift(entry) and not is_linux(entry):
        saved = (entry.get("recipe") or {}).get("patches") or {}
        analysis = library.analysis_from_dict(entry["analysis"])
        engine.a32_recipe(analysis, recipe, newly="frame.a32_bridge" not in saved)
        engine.flat_as_is(analysis, recipe)
    library.upsert_game(package, recipe=library.recipe_to_dict(recipe))


def reset_recipe(package: str) -> Recipe:
    """Back to the suggested recipe (catalog or heuristics) for the game's analysis (Quest and Rift alike). A recipe
    chosen from another game's catalog entry is let go too, and so is the user's own saved recipe for the game (kept
    aside in the user data, GitHub #440/#480: the reset brought the saved copy back instead of the catalog's)."""
    entry = library.game(package)
    catalog.discard_user_entry(package)
    recipe = engine.suggest(library.analysis_from_dict(entry["analysis"]))
    set_recipe(package, recipe)
    return recipe


def apply_catalog_update(package: str) -> Recipe:
    """Take the newer catalog recipe for a game whose recipe the user edited (the game page's "newer known-good
    config" offer): derived again from the catalog, keeping the user's FrameBridge settings the catalog doesn't set."""
    entry = library.game(package)
    old = library.recipe_from_dict(entry["recipe"])
    recipe = engine.suggest(library.analysis_from_dict(entry["analysis"]), pick=old.recipe_source)
    for pid, params in old.patches.items():
        if pid.startswith("adapter.") and pid not in recipe.patches:
            recipe.patches[pid] = params
            if pid in old.reasons:
                recipe.reasons[pid] = old.reasons[pid]
    set_recipe(package, recipe)
    with library.edit() as data:
        data["games"].get(package, {}).pop("catalog_update", None)
    return recipe


def catalog_choices(package: str, query: str | None = None, limit: int = 30) -> list[tuple[float, CatalogEntry]]:
    """Catalog entries whose recipe this game could use ("Use a recipe from the catalog…", GitHub #508): fuzzy
    matches of `query` (default: the game's name) by title and package, entries of the game's kind only, the same
    package core (another build or a repack, e.g. ru.camouflaj.manta) first."""
    g = library.game(package) or {}
    kind = "rift" if is_rift(g) else "quest"
    title = g.get("title") or ((g.get("analysis") or {}).get("label")) or ""
    return catalog.search(title if query is None else query, package=package, kind=kind, limit=limit)


@dataclasses.dataclass
class RecipePick:
    """What applying another catalog entry's recipe to a game would do (shown before it is applied)."""
    entry: CatalogEntry
    recipe: Recipe
    dropped: list[str]  # patches of that recipe that can't apply to this game (another engine, API, library…)
    warnings: list[str]  # differences between the two games (engine, VR interface, 32-bit, "doesn't run")
    blocked: bool = False  # can't be used at all (a PC VR recipe for a Quest game)


def preview_catalog_recipe(package: str, from_package: str, game: dict | None = None) -> RecipePick:
    """The recipe `from_package`'s catalog entry would give this game, without saving it (`game` = its library entry,
    when the caller has it already)."""
    g = game or library.game(package)
    if not g or g.get("kind") == "linux" or not g.get("analysis"):
        raise ValueError(f"{package} has no recipe to replace")
    entry = catalog.lookup(from_package)
    if entry is None:
        raise ValueError(f"{from_package} isn't in the catalog")
    analysis = library.analysis_from_dict(g["analysis"])
    kind = "rift" if is_rift(g) else "quest"
    if (entry.kind or "quest") != kind:
        return RecipePick(entry, library.recipe_from_dict(g["recipe"]), [], engine.pick_warnings(analysis, entry),
                          blocked=True)
    recipe = engine.suggest(analysis, pick=from_package)
    chosen = [*entry.overport_extra, *entry.frame, *entry.device, *entry.pcvr,
              *(f"adapter.{k}" for k in entry.adapter)]
    dropped = list(dict.fromkeys(p for p in chosen if p not in recipe.patches))
    return RecipePick(entry, recipe, dropped, engine.pick_warnings(analysis, entry))


def apply_catalog_recipe(package: str, from_package: str) -> RecipePick:
    """Use another game's catalog recipe for this one (GitHub #508: a repack's own package id never matched the
    catalog). Stored as a derived recipe that remembers its entry (`Recipe.recipe_source`): rescans and re-analyses
    keep it and it follows that entry's later changes like a matched catalog recipe does (library._follow_catalog);
    the game's own entry ("Reset to suggested recipe") ends it. Picking the game's own entry is a reset."""
    if from_package == package:
        recipe = reset_recipe(package)
        return RecipePick(catalog.lookup(package), recipe, [], [])
    pick = preview_catalog_recipe(package, from_package)
    if pick.blocked:
        raise ValueError(pick.warnings[0] if pick.warnings else f"{from_package}'s recipe can't be used here")
    set_recipe(package, pick.recipe)
    library.update_game(package, lambda g: (g.pop("catalog_update", None), g.update(status=pick.recipe.status)))
    return pick


def prepare_rift(package: str, reporter: Reporter) -> dict:
    """Rift games aren't rebuilt: check the folder still matches the analysis and make sure Revive is available."""
    from .build import sha256
    from .tools import revive

    entry = library.game(package)
    recipe = library.recipe_from_dict(entry["recipe"])
    extra = entry["analysis"].get("extra", {})
    reporter.stage("Check game files")
    exe = Path(entry["game_dir"]) / entry["exe"]
    checks = []

    def check(name, ok, msg=""):
        checks.append({"name": name, "ok": ok, "message": msg})
        reporter.check(name, ok, msg)
    check("Game executable", exe.is_file(), str(exe))
    check("64-bit" if entry["analysis"]["abis"] == ["x86_64"] else "Executable type",
          True if entry["analysis"]["abis"][0] in ("x86", "x86_64") else False, entry["analysis"]["abis"][0])
    check("Oculus Platform SDK", None if extra.get("platform_sdk") else True,
          "entitlement check: needs the Oculus app with a license you own (PC mode only)"
          if extra.get("platform_sdk") else "not used")
    if "pcvr.revive" in recipe.patches:
        reporter.stage("Revive")
        rdir = revive.revive_dir() or revive.install(lambda f: reporter.progress(f, "downloading Revive"))
        check("Revive", True, f"{revive.installed_version()} ({rdir})")
    art, store_title = artwork.fetch(package, lookup=entry.get("quest_package"))
    info = {"sha256": sha256(exe) if exe.is_file() else None, "checks": checks,
            "ok": all(c["ok"] is not False for c in checks), "revive": revive.installed_version(), "kind": "rift",
            "recipe_fp": recipe_fingerprint(entry["recipe"], package)}
    library.upsert_game(package, build=info)
    return info


def prepare_as_is(package: str, reporter: Reporter) -> dict:
    """'Install as is': the APK is used unchanged (already patched). Only checks that it can start in Lepton."""
    from .apk import axml
    from .build import sha256

    entry = library.game(package)
    apk = check_source(entry).apk
    a = entry["analysis"]
    reporter.stage("Checking the game (installing it as it is)")
    checks = []

    def check(name, ok, msg=""):
        checks.append({"name": name, "ok": ok, "message": msg})
        reporter.check(name, ok, msg)
    check("APK", apk.is_file(), str(apk))
    abis = a.get("abis") or []
    check("64-bit (arm64-v8a)", "arm64-v8a" in abis or not abis or None,
          ", ".join(abis) if abis else "no native code (Java/Kotlin only): runs on any CPU")
    try:
        import zipfile

        with zipfile.ZipFile(apk) as z:
            cats = axml.categories(z.read("AndroidManifest.xml"))
        check("Launcher entry for Lepton", axml.LAUNCHER in cats or None,
              "present" if axml.LAUNCHER in cats
              else "missing: Lepton may not find the game (turn off 'Install as is')")
    except Exception as exc:  # noqa: BLE001
        check("Manifest", None, str(exc))
    art, store_title = artwork.fetch(package, apk)
    from .sources import bundles

    if bundles.owned(apk) and not bundles.is_signed(apk):  # merged from an app bundle: signed with the game's key
        from .apk import sign

        reporter.stage("Signing the merged APK")
        out = output_dir() / quest_dump.display_name(entry.get("name") or package)
        out.mkdir(parents=True, exist_ok=True)
        signed = out / f"{package}.apk"
        sign.sign(apk, signed, package)
        apk = signed
    info = {"apk": str(apk), "alt_apk": None, "sha256": sha256(apk), "alt_sha256": None, "applied": [],
            "checks": checks, "ok": all(c["ok"] is not False for c in checks), "as_is": True,
            "recipe_fp": recipe_fingerprint(entry["recipe"], package), "source_version": _source_version(entry),
            **_build_record(entry)}
    library.upsert_game(package, build=info, title=entry.get("title") or store_title,
                        source_sha256=info["source_sha256"])
    return info


def _source_version(entry: dict) -> str | None:
    """The game version a build was made from: a newer APK added later shows the game as outdated (GitHub #161)."""
    return (entry.get("analysis") or {}).get("version") or None


def recipe_fingerprint(recipe: dict, package: str = "") -> str:
    from .patches.base import recipe_fingerprint as fp

    return fp(recipe, package)


_build_locks: dict[str, threading.Lock] = {}
_build_locks_guard = threading.Lock()


def _build_lock(package: str) -> threading.Lock:
    with _build_locks_guard:
        return _build_locks.setdefault(package, threading.Lock())


def _build_inputs(entry: dict, native_names: list[str] | None = None) -> dict:
    """Only the native assets carried by this APK and the local converter; no downloads or Java invocations."""
    from .tools import toolchain

    build = entry.get("build") or {}
    previous = build.get("build_inputs") or {}
    recipe = entry.get("recipe") or {}
    native_names = native_names if native_names is not None else build.get("native_names") or []
    native = builder.native_checksums(native_names)
    if native is None:
        native = previous.get("native") or {}
    jar = toolchain.overport_jar() if recipe.get("overport", True) and not recipe.get("as_is") else None
    converter = previous.get("overport")
    if jar and jar.is_file():
        st = jar.stat()
        stat = {"path": str(jar), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
        if stat != build.get("overport_stat"):
            converter = builder.sha256(jar)
    return {"native": native, "overport": converter}


def _source_stat(entry: dict) -> dict | None:
    source = Path(entry["apk"])
    try:
        st = source.stat()
    except OSError:
        return None
    return {"path": str(source.resolve()), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _build_record(entry: dict, apk: Path | None = None, superseded=None) -> dict:
    import zipfile

    from .core.paths import artifacts_dir
    from .game_update import apk_recipe_fingerprint
    from .tools import toolchain

    native_names = []
    if apk and not entry["recipe"].get("as_is"):
        with zipfile.ZipFile(apk) as archive:
            native_names = [name.removeprefix("lib/") for name in archive.namelist()
                            if name.startswith("lib/") and (artifacts_dir() / name.removeprefix("lib/")).is_file()]
        if "frame.oculusos" in (entry["recipe"].get("patches") or {}):
            native_names.append("dex/oculusos-stubs.dex")
        if "frame.browser_handoff" in (entry["recipe"].get("patches") or {}):
            native_names.append("dex/browser-handoff.dex")
        if "frame.horizon_platform_stub" in (entry["recipe"].get("patches") or {}):
            native_names.append("dex/horizon-platform-stub.dex")
    jar = toolchain.overport_jar()
    converter_stat = None
    if jar and jar.is_file():
        st = jar.stat()
        converter_stat = {"path": str(jar), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    return {"apk_recipe_fp": apk_recipe_fingerprint(entry["recipe"], entry["package"], superseded),
            "source_stat": _source_stat(entry), "source_sha256": builder.sha256(Path(entry["apk"])),
            "build_inputs": _build_inputs(entry, native_names), "native_names": native_names,
            "overport_stat": converter_stat}


def _build_inputs_changed(entry: dict) -> bool:
    build = entry.get("build") or {}
    if not build.get("build_inputs") or build["build_inputs"] != _build_inputs(entry):
        return True
    stat = _source_stat(entry)
    if stat is None:
        # An unavailable dump does not prevent configuration updates to a known installed APK.
        return False
    if stat != build.get("source_stat"):
        return builder.sha256(Path(entry["apk"])) != build.get("source_sha256")
    return False


def build_game(package: str, reporter: Reporter, outdir: Path | None = None) -> dict:
    entry = library.game(package)
    if not is_linux(entry) and not is_rift(entry):
        check_source(entry)  # fail before reanalysis or tool setup when the original files have gone
    if analysis_outdated(library.game(package) or {}):  # analysed by an older FramePort: new fields first
        refresh_analyses([package], reporter)
    entry = library.game(package)
    if is_linux(entry):  # nothing to convert: installed as it is
        return {"ok": True, "linux": True}
    if is_rift(entry):
        return prepare_rift(package, reporter)
    if library.recipe_from_dict(entry["recipe"]).as_is:
        return prepare_as_is(package, reporter)
    src = source_of(entry)
    a = library.analysis_from_dict(entry["analysis"])
    recipe = library.recipe_from_dict(entry["recipe"])
    if engine.a32_recipe(a, recipe, newly=False):  # saved before the bridge switched OVRPort & co. off itself
        set_recipe(package, recipe)
    out = outdir or (output_dir() / quest_dump.display_name(entry.get("name") or package))
    with _build_lock(package):  # one build per game at a time: builds share the game's work folder
        res = builder.build(src, a, recipe, out, reporter)
    art, store_title = artwork.fetch(package, res.apk)
    build_info = {"apk": str(res.apk), "alt_apk": str(res.alt_apk) if res.alt_apk else None, "sha256": res.sha256,
                  "alt_sha256": res.alt_sha256, "applied": res.applied, "checks": res.checks, "ok": res.ok,
                  "overport": res.meta.get("overport"), "recipe_fp": recipe_fingerprint(entry["recipe"], package),
                  "superseded": res.meta.get("superseded") or {}, "source_version": _source_version(entry),
                  **_build_record(entry, res.apk, res.meta.get("superseded"))}
    library.upsert_game(package, build=build_info, title=entry.get("title") or store_title,
                        source_sha256=build_info["source_sha256"])
    return build_info


def _find_late_data(entry: dict, reporter: Reporter | None = None) -> dict:
    """A game added without data files: look for them again next to its APK (the user may have copied the OBBs in
    afterwards, or added the APK alone). Found → stored, like a fresh scan would."""
    src_apk = Path(entry["apk"])
    if not src_apk.is_file():
        return entry
    src = quest_dump.from_path(src_apk)
    if not src or not src.data_dir:
        return entry
    if reporter:
        reporter.log(f"found the game's data files: {src.data_dir}")
    return library.upsert_game(entry["package"], data_dir=str(src.data_dir), data_files=src.data_files,
                               data_bytes=src.data_bytes())


def _find_more_data(entry: dict, reporter: Reporter | None = None) -> dict:
    """A game whose expansion files were picked by name next to its APK: files this version of FramePort recognises
    that an older scan skipped are added (Unreal's patch.pakchunk<N>-….<package>.obb chunks, GitHub #471)."""
    files, src_apk = entry.get("data_files"), Path(entry["apk"])
    if entry.get("bundle") or files is None or not entry.get("data_dir") or not src_apk.is_file():
        return entry
    src = quest_dump.from_path(src_apk)
    if (not src or src.data_files is None or not src.data_dir or Path(entry["data_dir"]) != src.data_dir
            or not set(src.data_files) > set(files)):
        return entry
    if reporter:
        reporter.log(f"found {len(set(src.data_files) - set(files))} more data file(s) next to the game")
    from .core.models import data_manifest

    manifest = data_manifest(src.data_dir, src.data_files)
    return library.upsert_game(entry["package"], data_files=src.data_files, data_bytes=sum(manifest.values()),
                               data_manifest=manifest)


def refresh_data_files() -> int:
    """At start (GUI, background): games whose older scan skipped data files this FramePort recognises get them in
    the library now, so the game shows "Update on Frame" (GitHub #471: no badge, the user reinstalled). Only lists
    the APK's folder. Returns how many games changed."""
    done = 0
    for g in library.games():
        if g.get("data_files") is None or not g.get("data_dir") or not g.get("apk") or is_rift(g) or is_linux(g):
            continue
        try:
            if _find_more_data(g) is not g:
                done += 1
        except OSError:  # a drive that isn't connected now: tried again at a later start
            continue
    return done


def install_game(package: str, target: Target, reporter: Reporter, apk_only: bool = False,
                 add_to_library: bool = True, apk: Path | None = None, force: bool = False) -> dict:
    """Install the game's last build (or `apk`, e.g. a test build of the same package signed with the same key)."""
    reporter = reporter or Reporter()
    entry = library.game(package)
    if is_linux(entry):
        return install_linux(package, target, reporter, add_to_library)
    if is_rift(entry):
        return install_rift(package, target, reporter, add_to_library)
    from .game_update import plan_update

    test_build = apk is not None
    optimized = not test_build and hasattr(target, "update_existing")
    deployment, update, manifest = None, None, None
    if optimized:
        reporter.stage("Check update requirements")
        deployment = next((d for d in target.installed() if d.get("package") == package), None)
        if not apk_only:
            entry = _find_late_data(entry, reporter) if not entry.get("data_dir") and entry.get("apk") else entry
            entry = _find_more_data(entry, reporter) if entry.get("apk") else entry
            from .core.models import data_manifest

            manifest = data_manifest(Path(entry["data_dir"]) if entry.get("data_dir") else None,
                                     entry.get("data_files"))
            # Cache desired data for badges without doing filesystem I/O in render paths.
            library.update_game(package, lambda game: game.update(data_manifest=manifest))
            entry["data_manifest"] = manifest
        newer = not apk_only and _data_newer(entry, manifest, target.label)
        update = plan_update(entry, deployment, apk_only=apk_only, data_manifest=manifest, data_newer=newer)
        if update.data and not update.apk and hasattr(target, "deployment"):
            deployment = target.deployment(package)
            update = plan_update(entry, deployment, apk_only=apk_only, data_manifest=manifest, data_newer=newer)
        if force or _build_inputs_changed(entry):
            update = dataclasses.replace(update, rebuild=True, apk=True, configure=True)
        for reason in update.reasons:
            reporter.log(reason)
        if update.rebuild:
            info = build_game(package, reporter)
            if not info["ok"]:
                raise RuntimeError("the game failed its checks (see the list above)")
            entry = library.game(package)
        b = entry.get("build") or {}
        recipe = library.recipe_from_dict(entry["recipe"])
        if b.get("superseded"):
            recipe = dataclasses.replace(recipe, patches=upstream.without_superseded(recipe.patches, b["superseded"]))
        if deployment and not update.apk:
            if update.configure or update.data:
                result = target.update_existing(entry, deployment, update, recipe, reporter, manifest)
            else:
                reporter.log("APK, game data and runtime configuration already current")
                result = {"base": deployment["base"], "appid": deployment["appid"]}
            art = None
            if update.artwork or update.shortcut:
                art = target.update_steam_art(package, reporter, title=steam_title(entry))
                library.update_game(package, lambda game: game.pop("steam_art_stale", None))
            # The deployment can't tell whether Steam still has the shortcut (a connection lost during "Add to
            # Steam", or Steam putting its old shortcuts.vdf back, GitHub #21/#41): check it every time. The agent
            # restarts Steam only when the library entry really changes.
            check_shortcut = not (art or {}).get("library")
            if add_to_library and check_shortcut:
                target.add_to_library([package], reporter)
            result["launch_test_required"] = update.launch_test
            result["shortcut_required"] = check_shortcut
            result["stage_seconds"] = reporter.stage_timings()
            _record_install(package, target.label, {"result": result, "time": time.time()})
            return result
    b = entry.get("build") or {}
    recipe = library.recipe_from_dict(entry["recipe"])
    if not test_build and not b.get("apk"):
        build_game(package, reporter)
        return install_game(package, target, reporter, apk_only, add_to_library)
    apk = Path(apk) if apk else Path(b["alt_apk"] if recipe.use_alt and b.get("alt_apk") else b["apk"])
    if not test_build and not apk.is_file():
        build_game(package, reporter)
        return install_game(package, target, reporter, apk_only, add_to_library)
    if optimized and not update.rebuild:
        expected_sha = b.get("alt_sha256") if recipe.use_alt else b.get("sha256")
        reporter.check_cancel()
        if builder.sha256(apk) != expected_sha:
            reporter.log("the cached APK changed; rebuilding before installation")
            build_game(package, reporter)
            return install_game(package, target, reporter, apk_only, add_to_library)
    if not test_build and b.get("superseded"):
        recipe = dataclasses.replace(recipe, patches=upstream.without_superseded(recipe.patches, b["superseded"]))
    if not entry.get("data_dir") and entry.get("apk") and not apk_only:
        entry = _find_late_data(entry, reporter)  # OBBs copied next to the APK after it was added (GitHub #156)
    elif entry.get("apk") and not apk_only and not optimized:
        entry = _find_more_data(entry, reporter)
    data_dir = Path(entry["data_dir"]) if entry.get("data_dir") else None
    title = steam_title(entry)
    preserve_data = apk_only or (optimized and deployment is not None and not update.data and not force)
    result = target.install(package, title, apk, data_dir, recipe, reporter, preserve_data,
                            data_files=entry.get("data_files"))
    if add_to_library:  # also after a reinstall: the agent restarts Steam only when the entry changes
        target.add_to_library([package], reporter)
    result["launch_test_required"] = True
    result["shortcut_required"] = True
    result["stage_seconds"] = reporter.stage_timings()
    if optimized and update.artwork:
        library.update_game(package, lambda game: game.pop("steam_art_stale", None))
    _record_install(package, target.label, {"apk": str(apk), "result": result, "time": time.time()})
    if not test_build:
        remove_converted_copies(package)
    return result


def converted_copies_size() -> int:
    return sum(p.stat().st_size for p in output_dir().rglob("*.apk") if p.is_file())


def remove_all_converted_copies() -> int:
    """Remove every converted APK in FramePort's output folder (installs convert again when needed)."""
    import shutil

    freed = converted_copies_size()
    for d in output_dir().iterdir():
        shutil.rmtree(d, ignore_errors=True) if d.is_dir() else d.unlink(missing_ok=True)
    return freed


def local_game_files(package: str) -> list[Path]:
    """The game's own files on this PC that "Uninstall → also delete the files on this PC" removes: a Quest game's
    APK and data (OBB) folder, a PC VR game's folder, and FramePort's converted copies of it. Never the signing keys,
    and never a path another library entry still uses (e.g. a shared folder)."""
    g = library.game(package) or {}
    paths: list[Path] = []
    if g.get("kind") == "rift":
        paths += [Path(g["game_dir"])] if g.get("game_dir") else []
    elif is_linux(g):
        paths += linux_local_files(g)
    elif g.get("bundle"):  # an app bundle: the user's file (or split folder) and FramePort's unpacked copy of it
        from .sources import bundles

        paths += [Path(g["bundle"])]
        paths += [Path(g["apk"]).parent] if bundles.owned(g.get("apk")) else []
        paths += [p for p in data_paths(g) if not bundles.owned(p)]
    else:
        paths += [Path(g["apk"])] if g.get("apk") else []
        paths += data_paths(g)
    b = g.get("build") or {}
    out = output_dir().resolve()
    paths += [Path(b[k]) for k in ("apk", "alt_apk") if b.get(k) and out in Path(b[k]).resolve().parents]
    others = [o for o in library.games() if o.get("package") != package]
    used = [Path(p).resolve() for o in others if not is_linux(o)
            for p in (o.get("apk"), o.get("game_dir"), *data_paths(o)) if p]
    used += [p.resolve() for o in others if is_linux(o) for p in linux_local_files(o)]  # (lone AppImages: the file)

    def shared(p: Path) -> bool:  # the same path, a path inside it, or a folder around it belongs to another game
        rp = p.resolve()
        return any(u == rp or rp in u.parents or u in rp.parents for u in used)
    files = [p for p in dict.fromkeys(paths) if p.exists() and not shared(p)]
    if g.get("kind") != "rift" and not is_linux(g):
        files += [m for m in _download_manifests(files) if not shared(m)]
    return files


def _download_manifests(files: list[Path]) -> list[Path]:
    """Download managers leave a manifest next to the game (e.g. "release.manifest": a "#filelist" section of
    "f;./name;size" / "d;./name;0" lines). It goes with the game when it lists nothing but files that are deleted
    anyway; otherwise the folder survives and the download manager still shows the game."""
    gone = [p.resolve() for p in files]
    found = []
    for folder in dict.fromkeys(p.parent for p in files if p.is_file()):
        for m in folder.glob("*.manifest"):
            try:
                lines = m.read_text(encoding="utf-8-sig", errors="replace").splitlines()
            except OSError:
                continue
            start = next((i for i, line in enumerate(lines) if line.strip().lower() == "#filelist"), None)
            if start is None:
                continue
            listed = [line.split(";")[1] for line in lines[start + 1:]
                      if line.count(";") >= 2 and line.split(";")[0] in ("f", "d")]
            targets = [(folder / name).resolve() for name in listed]
            if targets and all(t in gone or any(d in t.parents for d in gone) for t in targets):
                found.append(m)
    return found


def linux_local_files(g: dict) -> list[Path]:
    """A Linux app's own files: a lone AppImage/program (never the folder it sits in, e.g. Downloads), the app's
    folder, or the archive it came from + FramePort's unpacked copy of it."""
    extra = (g.get("analysis") or {}).get("extra") or {}
    root = Path(g["game_dir"]) if g.get("game_dir") else None
    if root is None:
        return []
    if extra.get("files"):
        return [root / f for f in extra["files"]]
    source = Path(extra["source"]) if extra.get("source") else None
    if source is not None and source.is_file():  # an archive: it and its unpacked copy in FramePort's data folder
        return [source, root]
    return [root]


def delete_local_files(package: str) -> tuple[list[str], int]:
    """Delete local_game_files(package), then the game's folder if that left it empty, and drop the library entry (the
    game can't be rebuilt without its files). Returns (deleted paths, bytes freed)."""
    import shutil

    files = local_game_files(package)
    freed, done = 0, []
    # (not for Linux apps: a lone AppImage's folder is the user's, e.g. Downloads)
    parents = set() if is_linux(library.game(package) or {}) else {p.parent for p in files}
    for p in files:
        size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.is_dir() else p.stat().st_size
        shutil.rmtree(p) if p.is_dir() else p.unlink()
        freed += size
        done.append(str(p))
    for d in parents:  # e.g. "Game v1.2/" that held only the APK and its OBB folder
        try:
            if d.is_dir() and not any(d.iterdir()) and d != output_dir():
                d.rmdir()
                done.append(str(d))
        except OSError:
            pass
    library.remove_game(package)
    return done, freed


def remove_converted_copies(package: str) -> int:
    """The converted APKs are only needed until they're on the Frame (every install converts again): remove them
    unless the user keeps them (setting build.keep_copies). Only files in FramePort's own output folder, never the
    game files the user added. Returns the bytes freed."""
    if library.setting("build.keep_copies", False):
        return 0
    b = (library.game(package) or {}).get("build") or {}
    out, freed = output_dir().resolve(), 0
    for key in ("apk", "alt_apk"):
        p = Path(b[key]) if b.get(key) else None
        if p and p.exists() and out in p.resolve().parents:
            freed += p.stat().st_size
            p.unlink()
            if not any(p.parent.iterdir()):
                p.parent.rmdir()
    return freed


def _record_install(package: str, where: str, record: dict) -> None:
    """Merge into the game's current install records (the entry read before a long install may be stale)."""
    def change(g: dict) -> None:
        g.setdefault("installs", {})[where] = record
        if where != PC_LABEL:  # the install gave the Frame's shortcut the current name
            g.pop("steam_name_stale", None)
    library.update_game(package, change)


def install_rift(package: str, target: Target, reporter: Reporter, add_to_library: bool = True) -> dict:
    from .tools import revive

    entry = library.game(package)
    if not (entry.get("build") or {}).get("ok"):
        prepare_rift(package, reporter)
        entry = library.game(package)
    recipe = library.recipe_from_dict(entry["recipe"])
    title = steam_title(entry)
    rdir = revive.revive_dir() if "pcvr.revive" in recipe.patches else None
    result = target.install_pcvr(package, title, Path(entry["game_dir"]), entry["exe"], recipe, reporter,
                                 revive_dir=rdir, revive_version=revive.installed_version() if rdir else None,
                                 exe_sha256=entry["build"].get("sha256"), art_lookup=entry.get("quest_package"),
                                 overlay=rift_overlay(entry, recipe), **_source_args(entry, target.label))
    if add_to_library:
        target.add_to_library([package], reporter)
    _record_install(package, target.label, {"exe": entry["exe"], "result": result, "time": time.time(),
                                            "source_id": entry.get("source_id")})
    return result


def test_game(package: str, target: Target, reporter: Reporter, seconds: int = 45) -> dict:
    result, log = target.launch_test(package, reporter, seconds)
    if missing_obb(library.game(package) or {}):
        from .validate.triage import add_missing_obb

        add_missing_obb(result)
    from .core.paths import user_data_dir

    logs = user_data_dir() / "logs"
    logs.mkdir(exist_ok=True)
    log_path = logs / f"{package}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    log_path.write_text(log or "", encoding="utf-8", errors="replace")
    for old in sorted(logs.glob(f"{package}-*.log"))[:-5]:  # keep the last 5 per game
        old.unlink(missing_ok=True)
    reporter.log(f"full launch log ({len((log or '').splitlines())} lines): {log_path}")
    suggestions = useful_suggestions(package, result.suggestions())
    if proton_alternative_worth_trying(package, result.verdict):
        suggestions.append(PROTON_TOOL)
        reporter.log("it failed on the stable Proton: the suggestion is to try Proton Experimental")
    summary = {"state": result.state, "verdict": result.verdict, "milestone": result.milestone, "fps": result.fps,
               "findings": [f.__dict__ for f in result.findings],
               "suggestions": suggestions,
               "time": time.time(), "target": target.label, "log_path": str(log_path)}
    library.set_fields(package, last_test=summary)
    return summary


PROTON_TOOL = "pcvr.proton_tool"  # as a suggestion: run the game with Proton Experimental instead of the stable one


def proton_alternative_worth_trying(package: str, verdict: str | None) -> bool:
    """A PC VR game failed its launch test on the stable Proton (the default): Proton Experimental is worth a try."""
    entry = library.game(package) or {}
    if not is_rift(entry) or verdict == "pass":
        return False
    chosen = ((entry.get("recipe") or {}).get("patches") or {}).get(PROTON_TOOL) or {}
    return "experimental" not in (chosen.get("tool") or "")


def useful_suggestions(package: str, suggestions: list[str]) -> list[str]:
    """Triage suggestions that would change something: not already on (a value suggestion: not already that value),
    applicable to the game, and not conflicting with the recipe (e.g. no Revive for a repack that runs its own)."""
    from .patches.base import REGISTRY
    from .validate.triage import split_suggestion

    entry = library.game(package) or {}
    patches = (entry.get("recipe") or {}).get("patches") or {}
    try:
        analysis = library.analysis_from_dict(entry["analysis"]) if entry.get("analysis") else None
    except Exception:  # noqa: BLE001
        analysis = None
    out = []
    for s in suggestions:
        pid, value = split_suggestion(s)
        p = REGISTRY.get(pid)
        if p and any(c in patches for c in p.conflicts):
            continue
        if p and analysis is not None and not p.applies(analysis):
            continue  # can't matter for this game, e.g. GLES-only 360° emulation for a Vulkan game (GitHub #138)
        if pid in patches and (value is None or _same_value(_current_value(p, pid, patches[pid]), value)):
            continue
        if s not in out:
            out.append(s)
    return out


def _value_key(p) -> str:
    """The setting a value suggestion sets: "value" for an adapter setting, else the patch's first parameter (e.g.
    "device.headset_model=quest2" sets model, GitHub #727)."""
    params = getattr(p, "params", None) or []
    return "value" if p is None or p.id.startswith("adapter.") or not params else params[0].key


def _current_value(p, pid: str, chosen: dict | None):
    key = _value_key(p)
    chosen = chosen or {}
    if key in chosen or pid.startswith("adapter.") or p is None:
        return chosen.get(key)
    return next((prm.default for prm in p.params if prm.key == key), None)


def _same_value(a, b) -> bool:
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def apply_suggestions(package: str, suggestions: list[str]) -> Recipe:
    """Add triage-suggested patches to the game's recipe (the user confirms in the UI before rebuilding). A value
    suggestion ("adapter.scale=0.85") sets that value; a plain adapter setting is switched on (1)."""
    from .patches.base import get
    from .validate.triage import split_suggestion

    entry = library.game(package)
    recipe = library.recipe_from_dict(entry["recipe"])
    for s in suggestions:
        pid, value = split_suggestion(s)
        if pid == PROTON_TOOL:
            recipe.patches[pid] = {"tool": "proton-experimental"}
            recipe.reasons[pid] = "It failed on the stable Proton: trying Proton Experimental."
            continue
        if pid.startswith("adapter."):
            param = get(pid).params[0]
            if value is not None:
                recipe.patches[pid] = {"value": float(value) if param.kind == "float" else
                                       int(float(value)) if param.kind == "int" else value}
            else:
                recipe.patches[pid] = {"value": 1 if param.kind == "int" else param.default}
        elif value is not None and getattr(get(pid), "params", None):
            # a value for another patch's first setting, e.g. device.headset_model=quest2 (GitHub #727)
            recipe.patches[pid] = {**(recipe.patches.get(pid) or {}), _value_key(get(pid)): value}
        else:
            recipe.patches.setdefault(pid, {})
        recipe.reasons[pid] = "Suggested by log triage."
        if pid == "patch_remove_unreal_force_quit":
            recipe.use_alt = True
            if pid not in recipe.alt_patches:
                recipe.alt_patches.append(pid)
            recipe.patches.pop(pid, None)
    set_recipe(package, recipe)
    return recipe


def adapter_only(suggestions: list[str]) -> bool:
    """Every suggestion is a FrameBridge setting: it can be applied on the Frame without a rebuild."""
    from .validate.triage import split_suggestion

    return bool(suggestions) and all(split_suggestion(s)[0].startswith("adapter.") for s in suggestions)


def apply_suggestions_live(package: str, suggestions: list[str], target: Target | None) -> bool:
    """apply_suggestions, then, when every suggestion is a FrameBridge setting and a target is given, write the game's
    settings on the Frame right away (agent set_settings, as the Game settings dialog does): no rebuild, used from the
    game's next start. Returns True when they were pushed; else the game needs a rebuild + install."""
    recipe = apply_suggestions(package, suggestions)
    if target is None or not adapter_only(suggestions):
        return False
    from .core.controllers import effective_adapter_settings
    from .patches.settings import SETTINGS

    numeric = {key for key, kind, *_ in SETTINGS if kind in ("int", "float")}
    target.set_settings(package, {k: v for k, v in effective_adapter_settings(recipe.patches).items() if k in numeric})
    return True


SESSION_MAX_AGE = 7 * 86400  # s: older play sessions aren't fetched (the first connection after an update)


def triage_session(package: str, target: Target) -> dict:
    """Fetch and triage the game's newest play session on the Frame (agent session_log, v70): log signatures, the
    frame rate and focus dips (validate/session.py). Stores it as the game's `last_session` (the game page's "Last
    session" callout) and returns it ({} when the game was never played)."""
    from .core.paths import user_data_dir
    from .validate import session

    res = target.session_log(package)
    s = res.get("session") or {}
    if not s:
        return {}
    entry = library.game(package) or {}
    text = res.get("text") or ""
    summary = session.analyze(text, package, entry, crash=res.get("crash") or "", kernel=res.get("kernel") or "")
    for f in summary["findings"]:
        f["suggest"] = useful_suggestions(package, f["suggest"])
    summary["suggestions"] = useful_suggestions(
        package, [x for f in summary["findings"] if not f.get("question") for x in f["suggest"]])
    logs = user_data_dir() / "logs"
    logs.mkdir(exist_ok=True)
    log_path = logs / f"{package}-session-{time.strftime('%Y%m%d-%H%M%S')}.log"
    log_path.write_text(text + ("\n--------- crash logcat\n" + res["crash"] if res.get("crash") else "")
                        + ("\n--------- kernel\n" + res["kernel"] if res.get("kernel") else ""),
                        encoding="utf-8", errors="replace")
    for old in sorted(logs.glob(f"{package}-session-*.log"))[:-3]:
        old.unlink(missing_ok=True)
    summary.update(start=s.get("start"), ended=s.get("end"), cut=bool(res.get("cut")), time=time.time(),
                   log_path=str(log_path))
    library.set_fields(package, last_session=summary, last_session_checked=s.get("end") or s.get("start"))
    return summary


def mark_session_checked(package: str, end: float) -> None:
    """A session that isn't triaged (a launch test's, or too old): don't look at it again."""
    library.set_fields(package, last_session_checked=end)


def sessions_due(installed: list[dict], now: float | None = None) -> list[tuple[str, dict, bool]]:
    """[(package, last_play, fetch)] for library games whose newest play session ended after the last one looked at
    (agent v70 list_installed `last_play`). fetch=False: only mark it (a launch test's session, or an old one)."""
    now = time.time() if now is None else now
    out = []
    for d in installed or []:
        lp = d.get("last_play") or {}
        pkg = d.get("package") or ""
        g = library.game(pkg) if pkg else None
        if not g or not lp.get("end") or lp["end"] <= (g.get("last_session_checked") or 0):
            continue
        out.append((pkg, lp, not lp.get("test") and now - lp["end"] < SESSION_MAX_AGE))
    return out


# ------------------------------------------------------------------------------------------ sharing / diagnostics
def collect_diagnostics(packages: list[str] | None, target: Target | None, reporter: Reporter,
                        dest: Path | None = None, extra: dict[str, str] | None = None) -> Path:
    """Redacted diagnostics zip (docs/DIAGNOSTICS.md) for some games (None = app-wide only)."""
    from .diag import bundle

    return bundle.collect(packages, target, reporter, dest, extra)


def share_working_config(package: str, status: str = "works", notes: str = "",
                         frame_info: dict | None = None) -> str:
    """Save the game's recipe as a known-good user recipe and return a prefilled GitHub issue link that submits it
    to the catalog (a maintainer turns accepted ones into a PR)."""
    return share_working_config_links(package, status, notes, frame_info).form


def share_working_config_links(package: str, status: str = "works", notes: str = "",
                               frame_info: dict | None = None):
    """share_working_config's issue.IssueLinks: the form link, a plain issue link and the Markdown body (for
    browsers that open GitHub's form with empty fields, GitHub #167)."""
    from .diag import bundle, issue, redact
    from .recommend import catalog

    g = library.game(package)
    if not g or not g.get("recipe"):
        raise ValueError(f"{package} has no recipe")
    env = bundle.env_info(frame_info)
    verified = {"app": env.get("app"), "overport_cli": (env.get("tools") or {}).get("overport"),
                "frame_build": (env.get("frame") or {}).get("build_id"),
                "agent": (env.get("frame") or {}).get("agent_version")}
    entry = catalog.entry_from_library(g, status=status, notes=notes or None, verified=verified)
    catalog.save_user_entry(entry)
    return issue.working_config_links(g, catalog.to_yaml(entry), status, notes, env, redact.default(frame_info))


def problem_report(package: str | None, description: str, bundle_path: Path | None,
                   frame_info: dict | None = None) -> str:
    """A prefilled GitHub bug-report link (the user attaches the diagnostics zip)."""
    return problem_report_links(package, description, bundle_path, frame_info).form


def problem_report_links(package: str | None, description: str, bundle_path: Path | None,
                         frame_info: dict | None = None):
    """problem_report's issue.IssueLinks (form link, plain issue link, Markdown body)."""
    from .diag import bundle, issue, redact
    from .recommend import catalog

    g = library.game(package) if package else None
    recipe = ""
    if g and g.get("recipe"):
        try:
            recipe = catalog.to_yaml(catalog.entry_from_library(g, status=g.get("status") or "unknown"))
        except Exception:  # noqa: BLE001
            recipe = ""
    return issue.problem_links(g, description, bundle.env_info(frame_info),
                               bundle_path.name if bundle_path else None, recipe, redact.default(frame_info))

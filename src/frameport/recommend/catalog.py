"""Known-good per-game recipes.

Sources, highest priority first:
  1. user entries   <user data>/catalog/games/*.yaml  (written by "Save as known-good" after a successful test)
  2. remote catalog the repo's catalog/games on GitHub `main` (default; or FRAMEPORT_CATALOG_URL, a folder URL serving
                    index.json + <package>.yaml): confirmed configs reach installed apps without a release. Fetched
                    in the background (refresh_remote, at most every 6 h); loading only reads the cache. An entry that
                    needs a newer FramePort (a patch, adapter setting or recipe field this version doesn't know, or
                    min_app above this version) is skipped: the bundled entry stays.
                    catalog/triage.yaml comes the same way (validate/triage.py checks each signature).
  3. bundled        catalog/games/*.yaml in this repo
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..core import cache
from ..core.paths import catalog_dir, user_data_dir


@dataclass
class CatalogEntry:
    package: str
    title: str
    status: str = "unknown"  # works | issues | unsupported | unknown
    notes: str = ""
    details: str = ""
    tested_version: str = ""
    engine: str = ""
    xr: str = ""
    overport_extra: list[str] = field(default_factory=list)
    overport_remove: list[str] = field(default_factory=list)
    alt_overport: list[str] = field(default_factory=list)
    use_alt: bool = False
    frame: list[str] = field(default_factory=list)
    frame_remove: list[str] = field(default_factory=list)
    device: list[str] = field(default_factory=list)  # device.* toggles, e.g. device.text_input_window
    # settings of those toggles that differ from their defaults, e.g. {device.steam_gamepad: {swap_ab: true}}
    device_params: dict = field(default_factory=dict)
    headset_model: str = ""  # device.headset_model: quest3s / questpro / quest2 (empty = FramePort's default, Quest 3)
    adapter: dict = field(default_factory=dict)
    device_files: dict = field(default_factory=dict)
    # device.config_sync: settings file (relative to files/) -> {setting: w | h | expression of the eye-buffer size}
    config_sync: dict = field(default_factory=dict)
    lepton_env: dict = field(default_factory=dict)
    shared_folder: dict = field(default_factory=dict)  # device.shared_folder: {game, folder}
    foveation: str = ""  # device.foveation: tracked / fixed / off
    foveation_radius: float = 0.0  # zero preserves the runtime default
    foveation_test: bool = False
    pcvr_alternative: str | None = None
    # Rift (PC VR) recipes: package is "rift.<slug>"; kind "rift"
    kind: str = "quest"
    headset: str = ""  # the headset the game was made for when it isn't the Quest: gearvr / go (32-bit bridge games)
    quest_package: str | None = None  # the Quest version of the same game (links the two in the UI)
    pcvr: list[str] = field(default_factory=list)  # pcvr.* patches to enable
    pcvr_remove: list[str] = field(default_factory=list)
    proton_env: dict = field(default_factory=dict)
    proton_tool: str = ""
    as_is: bool = False  # install the APK or Rift dump unchanged; device and launch settings still apply
    verified: dict = field(default_factory=dict)
    updated: str = ""  # date of the last maintainer change without a new headset test (e.g. a fix from a report)
    min_app: str = ""  # oldest FramePort version this entry is for (remote entries for a newer app are skipped)
    source_hint: str = ""
    origin: str = "bundled"

    @classmethod
    def from_dict(cls, d: dict, origin: str) -> CatalogEntry:
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known, origin=origin)

    def rev(self) -> str:
        """Fingerprint of the recipe content: library recipes derived from this entry follow it when it changes."""
        import hashlib
        import json

        d = {k: v for k, v in self.to_dict().items() if k != "origin"}
        return hashlib.sha256(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()[:16]

    def to_dict(self) -> dict:
        out = {}
        for k in self.__dataclass_fields__:
            v = getattr(self, k)
            if k == "origin" or v in (None, "", [], {}, False) or (k == "kind" and v == "quest"):
                continue
            out[k] = v
        return out


def user_catalog_dir() -> Path:
    path = user_data_dir() / "catalog" / "games"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load_dir(path: Path, origin: str) -> dict[str, CatalogEntry]:
    out = {}
    for f in sorted(path.glob("*.yaml")):
        try:
            d = yaml.safe_load(f.read_text(encoding="utf-8"))
            out[d["package"]] = CatalogEntry.from_dict(d, origin)
        except Exception:
            continue
    return out


PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")


REMOTE_EVERY = 6 * 3600
GITHUB_TREE = "https://api.github.com/repos/{repo}/git/trees/{ref}?recursive=1"
GITHUB_RAW = "https://raw.githubusercontent.com/{repo}/{ref}/{path}"
GITHUB_DIR = "catalog/games/"


def _repo() -> str:
    from .. import REPO_URL

    return REPO_URL.removeprefix("https://github.com/").strip("/")


def remote_enabled() -> bool:
    """Automatic catalog updates from GitHub (Settings; FRAMEPORT_NO_CATALOG_UPDATE=1 turns them off)."""
    from ..core import library

    if os.environ.get("FRAMEPORT_NO_CATALOG_UPDATE"):
        return False
    try:
        # never library.setting(): load() refreshes recipes from the catalog, which would load the catalog again
        return bool(library.peek_setting("catalog.auto_update", True))
    except Exception:  # noqa: BLE001 - no library yet
        return True


# catalog fields that the engine turns into a patch of the recipe: the patch must exist in this app too
FIELD_PATCHES = {"foveation": "device.foveation", "lepton_env": "device.lepton_env", "device_files": "device.files",
                 "config_sync": "device.config_sync", "shared_folder": "device.shared_folder",
                 "proton_env": "pcvr.proton_env", "proton_tool": "pcvr.proton_tool",
                 "headset_model": "device.headset_model"}
# recipe fields newer than the oldest app versions in use: an entry with one needs this FramePort (older apps skip it
# as an unknown field anyway; min_app says why). entry_from_library and scripts/catalog_from_issue.py set min_app.
FIELD_MIN_APP = {"headset_model": "1.4.2", "device_params": "1.4.2"}


def needed_min_app(entry_dict: dict) -> str:
    """The oldest FramePort that can use these recipe fields: the entry's own min_app or FIELD_MIN_APP's, the newest."""
    from ..updates import parse_version

    versions = [str(entry_dict.get("min_app") or "")] + [v for k, v in FIELD_MIN_APP.items() if entry_dict.get(k)]
    if any(str(k).startswith("internal:") for k in (entry_dict.get("device_files") or {})):
        versions.append("1.4.3")  # device_files in the app's internal data (GitHub #717)
    versions = [v for v in versions if v]
    return max(versions, key=parse_version) if versions else ""


def unusable_reason(entry_dict: dict) -> str | None:
    """Why this FramePort can't use a (remote) entry, or None: a recipe field, patch or adapter setting it doesn't
    know (the entry was written for a newer FramePort), or min_app above this version."""
    from .. import __version__
    from ..patches import base
    from ..updates import parse_version

    unknown = [k for k in entry_dict if k not in CatalogEntry.__dataclass_fields__]
    if unknown:
        return f"unknown field(s) {', '.join(sorted(unknown))}"
    if entry_dict.get("min_app") and parse_version(str(entry_dict["min_app"])) > parse_version(__version__):
        return f"needs FramePort {entry_dict['min_app']}"
    base.load_all()  # every patch registered (overport ids come from this app's OVRPort list)
    known = set(base.REGISTRY)
    ids = [i for key in ("overport_extra", "overport_remove", "alt_overport", "frame", "frame_remove", "device",
                         "pcvr", "pcvr_remove") for i in (entry_dict.get(key) or [])]
    ids += [f"adapter.{k}" for k in (entry_dict.get("adapter") or {})]
    ids += list(entry_dict.get("device_params") or {})
    ids += [patch for field_name, patch in FIELD_PATCHES.items() if entry_dict.get(field_name)]
    missing = [i for i in ids if isinstance(i, str) and i not in known]
    if missing:
        return f"unknown patch(es) {', '.join(missing)}"
    if entry_dict.get("headset_model"):
        from ..patches.frame.headset_model import MODELS

        if entry_dict["headset_model"] not in MODELS:
            return f"unknown headset model {entry_dict['headset_model']}"
    return None


def _remote_index_path() -> Path:
    return cache.cache_dir() / "catalog-github.json"


GITHUB_TRIAGE = "catalog/triage.yaml"


def triage_cache_path(sha: str) -> Path:
    return cache.cache_dir() / f"triage-gh-{sha}.yaml"


def remote_triage_text() -> str | None:
    """The remote catalog/triage.yaml this app may use (no network for GitHub: the copy refresh_remote cached; with
    FRAMEPORT_CATALOG_URL, that folder's optional triage.yaml, cached 6 h), or None: bundled signatures only."""
    import json

    base = os.environ.get("FRAMEPORT_CATALOG_URL")
    if base:
        return cache.cached_text("catalog-triage.yaml", base.rstrip("/") + "/triage.yaml", max_age=REMOTE_EVERY)
    if not remote_enabled():
        return None
    try:
        sha = json.loads(_remote_index_path().read_text(encoding="utf-8")).get("triage")
        return triage_cache_path(sha).read_text(encoding="utf-8") if isinstance(sha, str) and sha.isalnum() else None
    except (OSError, ValueError):
        return None


def refresh_remote(force: bool = False) -> int:
    """Fetch new/changed entries from GitHub main into the cache (one API call for the file list + one raw download
    per changed file). Returns the number of files downloaded. Never raises (offline: the cache stays)."""
    import json
    import time

    if not remote_enabled() or os.environ.get("FRAMEPORT_CATALOG_URL"):
        return 0
    idx_path = _remote_index_path()
    try:
        old = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    if not force and time.time() - old.get("checked", 0) < REMOTE_EVERY:
        return 0
    repo, fetched = _repo(), 0
    try:
        tree = cache.http_get(GITHUB_TREE.format(repo=repo, ref="main"), timeout=20).json()
        files = {t["path"][len(GITHUB_DIR):]: t["sha"] for t in tree.get("tree") or []
                 if t.get("type") == "blob" and t.get("path", "").startswith(GITHUB_DIR)
                 and t["path"].endswith(".yaml") and "/" not in t["path"][len(GITHUB_DIR):]}
        for name, sha in files.items():
            dest = cache.cache_dir() / f"catalog-gh-{sha}.yaml"
            if dest.exists() or not PACKAGE_RE.match(name.removesuffix(".yaml")):
                continue
            text = cache.http_get(GITHUB_RAW.format(repo=repo, ref="main", path=GITHUB_DIR + name), timeout=20).text
            cache.write_atomic(dest, text)
            fetched += 1
        # the triage signatures (validate/triage.py reads them, checked against this app, over the bundled ones)
        triage_sha = next((t["sha"] for t in tree.get("tree") or []
                           if t.get("type") == "blob" and t.get("path") == GITHUB_TRIAGE), None)
        if triage_sha and not (dest := triage_cache_path(triage_sha)).exists():
            cache.write_atomic(dest, cache.http_get(GITHUB_RAW.format(repo=repo, ref="main", path=GITHUB_TRIAGE),
                                                    timeout=20).text)
        for f in cache.cache_dir().glob("catalog-gh-*.yaml"):  # files gone from main (or old versions)
            if f.name.removeprefix("catalog-gh-").removesuffix(".yaml") not in files.values():
                f.unlink(missing_ok=True)
        for f in cache.cache_dir().glob("triage-gh-*.yaml"):
            if f.name != (triage_sha and triage_cache_path(triage_sha).name):
                f.unlink(missing_ok=True)
        cache.write_atomic(idx_path, json.dumps({"checked": time.time(), "files": files, "triage": triage_sha}))
    except Exception:  # noqa: BLE001 - offline / rate limited: keep what we have, try again next time
        return 0
    if fetched or files != old.get("files"):
        load(refresh=True)
    if triage_sha != old.get("triage"):
        from ..validate import triage

        triage.reset()
    if not old.get("files"):  # the first download (a new install): nothing was "updated"
        return 0
    return fetched


def remote_status() -> dict:
    """{checked: time or None, entries: n, skipped: {package: reason}} for Settings."""
    import json

    try:
        idx = json.loads(_remote_index_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        idx = {}
    load()
    return {"checked": idx.get("checked"), "entries": len(idx.get("files") or {}), "skipped": dict(_skipped)}


_skipped: dict[str, str] = {}


def _last_good_path(package: str) -> Path | None:
    return cache.cache_dir() / f"catalog-lastgood-{package}.yaml" if PACKAGE_RE.match(package) else None


def _usable_remote(d: dict, text: str | None = None) -> CatalogEntry | None:
    """The remote entry when this app can use it (and remembered as the last usable one), else the last usable remote
    entry for that game: a newer entry naming patches or settings this app doesn't have must not change its games'
    recipes back to the bundled entry (an older, sometimes broken recipe) while the app waits for its update."""
    pkg = d["package"]
    keep = _last_good_path(pkg)
    reason = unusable_reason(d)
    if not reason:
        try:
            entry = CatalogEntry.from_dict(d, "remote")
        except Exception:  # noqa: BLE001
            return None
        if keep is not None:
            try:
                keep.write_text(text if text is not None else yaml.safe_dump(d, sort_keys=False, allow_unicode=True),
                                encoding="utf-8")
            except OSError:
                pass
        return entry
    _skipped[pkg] = reason
    if keep is None:
        return None
    try:
        old = yaml.safe_load(keep.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(old, dict) or old.get("package") != pkg or unusable_reason(old):
        return None
    try:
        return CatalogEntry.from_dict(old, "remote")
    except Exception:  # noqa: BLE001
        return None


def _load_github() -> dict[str, CatalogEntry]:
    """Cached entries from GitHub main (no network here)."""
    import json

    try:
        files = json.loads(_remote_index_path().read_text(encoding="utf-8")).get("files") or {}
    except (OSError, ValueError):
        return {}
    out = {}
    for sha in files.values():
        path = cache.cache_dir() / f"catalog-gh-{sha}.yaml"
        try:
            d = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(d, dict) or not d.get("package"):
            continue
        entry = _usable_remote(d)
        if entry is not None:
            out[d["package"]] = entry
    return out


def _load_remote() -> dict[str, CatalogEntry]:
    base = os.environ.get("FRAMEPORT_CATALOG_URL")
    if not base:
        return _load_github() if remote_enabled() else {}
    base = base.rstrip("/") + "/"
    index = cache.cached_json("catalog-index.json", base + "index.json", max_age=6 * 3600, fallback=[])
    out = {}
    for pkg in index or []:
        if not isinstance(pkg, str) or not PACKAGE_RE.match(pkg):
            continue  # names become cache file names and URLs: Android package / rift.<slug> ids only
        text = cache.cached_text(f"catalog-{pkg}.yaml", f"{base}{pkg}.yaml", max_age=6 * 3600)
        if text:
            try:
                d = yaml.safe_load(text)
                entry = _usable_remote(d, text) if isinstance(d, dict) and d.get("package") == pkg else None
                if entry is not None:
                    out[pkg] = entry
            except Exception:
                pass
    return out


_cache: dict[str, CatalogEntry] | None = None
_maintained: dict[str, CatalogEntry] = {}  # bundled/remote entries, also those a user recipe stands in for
_conflicts: dict[str, list[tuple]] = {}  # package -> items of the user's recipe that kept the user's value


def load(refresh: bool = False) -> dict[str, CatalogEntry]:
    global _cache, _maintained, _conflicts
    if _cache is None or refresh:
        entries = _load_dir(catalog_dir() / "games", "bundled")
        _skipped.clear()
        for pkg, e in _load_remote().items():
            # main is normally ahead of the bundled copy; a source checkout or dev build may be ahead of main
            if pkg not in entries or _when(e) >= _when(entries[pkg]):
                entries[pkg] = e
        maintained = dict(entries)
        conflicts = {}
        for pkg, e in _load_dir(user_catalog_dir(), "user").items():
            entries[pkg], found = user_recipe(e, maintained.get(pkg), _load_base(pkg))
            if found:
                conflicts[pkg] = found
        _maintained, _conflicts = maintained, conflicts
        _cache = entries
    return _cache


def _when(e: CatalogEntry) -> str:
    return max(str(e.updated or ""), str(e.verified.get("date") or ""))


def _newer(maintained: CatalogEntry | None, user: CatalogEntry) -> bool:
    """True when the bundled/remote entry was verified after the user's (e.g. a fix for a config the user shared)."""
    if maintained is None:
        return False
    when = max(str(maintained.updated or ""), str(maintained.verified.get("date") or ""))
    return when > str(user.verified.get("date") or "")


# ---------------------------------------------------------------------------------- the user's own recipes
# A user's saved recipe ("Save as known-good", "Share working recipe") stands in for the game's catalog entry. With it
# FramePort remembers the catalog entry it was based on (<user data>/catalog/base/<package>.yaml); when the catalog
# entry changes later, the user's recipe is merged with it item by item (a patch, a setting, a field): the catalog's
# changes come in where the user kept the old value, the user's own changes stay, and where both changed the same
# item differently the user's value stays and the game page says so (GitHub #440, #480).
# A recipe saved before FramePort remembered the base (no base file): only when the catalog entry was updated or
# verified after the user's save, the catalog's patches and settings the user's recipe doesn't mention at all are
# added; nothing the recipe sets is changed (whether the user chose it can't be told).

# switched on in the first list, off (removed) in the second: one item per patch id
_PAIRED = {"overport_extra": "overport_remove", "frame": "frame_remove", "pcvr": "pcvr_remove"}
_SETS = ("device", "alt_overport")
_MAPS = ("adapter", "device_files", "config_sync", "lepton_env", "proton_env", "device_params")
# the user's own record of their test: never taken from the catalog
_OWN = ("package", "origin", "verified", "tested_version", "source_hint", "updated", "min_app", "kind")
_MISSING = object()


def _scalar_fields() -> list[str]:
    paired = set(_PAIRED) | set(_PAIRED.values())
    return [k for k in CatalogEntry.__dataclass_fields__
            if k not in paired and k not in _SETS and k not in _MAPS and k not in _OWN]


def _items(e: CatalogEntry) -> dict[tuple, object]:
    out: dict[tuple, object] = {}
    for on, off in _PAIRED.items():
        for pid in getattr(e, on) or []:
            out[(on, pid)] = "on"
        for pid in getattr(e, off) or []:
            out[(on, pid)] = "off"
    for name in _SETS:
        for pid in getattr(e, name) or []:
            out[(name, pid)] = True
    for name in _MAPS:
        for key, value in (getattr(e, name) or {}).items():
            out[(name, key)] = value
    for name in _scalar_fields():
        value = getattr(e, name)
        if value not in (None, "", [], {}, False, 0, 0.0) and not (name == "kind" and value == "quest"):
            out[(name,)] = value
    return out


def _from_items(user: CatalogEntry, items: dict[tuple, object]) -> CatalogEntry:
    import dataclasses

    d = {k: getattr(user, k) for k in _OWN if k != "origin"}
    for on, off in _PAIRED.items():
        d[on] = [k[1] for k, v in items.items() if k[0] == on and v == "on"]
        d[off] = [k[1] for k, v in items.items() if k[0] == on and v == "off"]
    for name in _SETS:
        d[name] = [k[1] for k, v in items.items() if k[0] == name and v]
    for name in _MAPS:
        d[name] = {k[1]: v for k, v in items.items() if k[0] == name}
    fields = CatalogEntry.__dataclass_fields__
    for name in _scalar_fields():
        f = fields[name]
        default = f.default_factory() if f.default_factory is not dataclasses.MISSING else f.default  # type: ignore[misc]
        if default is dataclasses.MISSING:
            default = ""
        d[name] = items.get((name,), default)
    return CatalogEntry.from_dict(d, user.origin)


def merge_entries(base: CatalogEntry, user: CatalogEntry, catalog_entry: CatalogEntry
                  ) -> tuple[CatalogEntry, list[tuple]]:
    """Three-way merge of a user's recipe with the newer catalog entry (base = the catalog entry the user's recipe was
    saved over). Returns the merged recipe and the items both changed differently (the user's value kept)."""
    b, o, t = _items(base), _items(user), _items(catalog_entry)
    merged, conflicts = {}, []
    for key in list(dict.fromkeys([*o, *t, *b])):
        bv, ov, tv = b.get(key, _MISSING), o.get(key, _MISSING), t.get(key, _MISSING)
        if ov == bv:
            value = tv  # the user kept it: the catalog's change (or removal) comes in
        else:
            value = ov  # the user's own change stays
            if tv != bv and tv != ov:
                conflicts.append(key)
        if value is not _MISSING:
            merged[key] = value
    return _from_items(user, merged), conflicts


def _add_missing(user: CatalogEntry, catalog_entry: CatalogEntry) -> CatalogEntry:
    """A user's recipe without a remembered base: the catalog's patches and settings it doesn't mention, added."""
    o = _items(user)
    for key, value in _items(catalog_entry).items():
        o.setdefault(key, value)
    return _from_items(user, o)


def user_recipe(user: CatalogEntry, maintained: CatalogEntry | None, base: CatalogEntry | None
                ) -> tuple[CatalogEntry, list[tuple]]:
    """The recipe a user's saved entry gives with the current catalog entry (see above), and its conflicts."""
    if maintained is None:
        return user, []
    if base is not None:
        if base.rev() == maintained.rev():
            return user, []
        return merge_entries(base, user, maintained)
    if _newer(maintained, user):
        return _add_missing(user, maintained), []
    return user, []


def _user_dir(name: str) -> Path:
    path = user_data_dir() / "catalog" / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load_base(package: str) -> CatalogEntry | None:
    if not PACKAGE_RE.match(package):
        return None
    path = _user_dir("base") / f"{package}.yaml"
    try:
        d = yaml.safe_load(path.read_text(encoding="utf-8"))
        return CatalogEntry.from_dict(d, "bundled") if isinstance(d, dict) else None
    except (OSError, yaml.YAMLError, TypeError):
        return None


def _write_base(package: str, maintained: CatalogEntry | None) -> None:
    """Remember the catalog entry a user's recipe was saved over (none yet: an empty one, so a catalog entry that
    appears later merges in like any change)."""
    if not PACKAGE_RE.match(package):
        return
    d = maintained.to_dict() if maintained is not None else {"package": package, "title": package}
    (_user_dir("base") / f"{package}.yaml").write_text(
        yaml.safe_dump(d, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8")


def maintained_entry(package: str) -> CatalogEntry | None:
    """The bundled/remote catalog entry, also when the user's own recipe stands in for it."""
    load()
    return _maintained.get(package)


def merge_conflicts(package: str) -> list[str]:
    """What the catalog changed in the game's recipe that the user had changed too (their value kept): readable names
    of the patches and settings, for the game page's notice. Empty without a user's recipe or conflicts."""
    from ..patches import base

    load()
    base.load_all()  # the GUI can render the game page before anything registered the patches
    out = []
    for key in _conflicts.get(package) or []:
        if len(key) == 2 and key[0] in (*_PAIRED, *_SETS, "device_params") and key[1] in base.REGISTRY:
            out.append(base.get(key[1]).title)
        elif len(key) == 2 and key[0] == "adapter" and f"adapter.{key[1]}" in base.REGISTRY:
            out.append(base.get(f"adapter.{key[1]}").title)
        elif len(key) == 2:
            out.append(f"{key[0].replace('_', ' ')}: {key[1]}")
        else:
            out.append(key[0].replace("_", " "))
    return list(dict.fromkeys(out))


def keep_user_entry(package: str) -> None:
    """Keep the user's recipe as merged now (their values where both changed) and take the current catalog entry as
    its new base: the notice about the conflicts goes away."""
    entry = load().get(package)
    if entry is None or entry.origin != "user":
        return
    path = user_catalog_dir() / f"{package}.yaml"
    path.write_text(to_yaml(entry), encoding="utf-8")
    _write_base(package, _maintained.get(package))
    load(refresh=True)


def discard_user_entry(package: str) -> bool:
    """Let go of the user's own recipe for a game ("Reset to suggested recipe"): the catalog entry or the heuristics
    apply again. The file is moved to <user data>/catalog/discarded, not deleted. True when there was one."""
    import shutil

    if not PACKAGE_RE.match(package):
        return False
    path = user_catalog_dir() / f"{package}.yaml"
    if not path.exists():
        return False
    shutil.move(str(path), str(_user_dir("discarded") / f"{package}.yaml"))
    (_user_dir("base") / f"{package}.yaml").unlink(missing_ok=True)
    load(refresh=True)
    return True


def lookup(package: str) -> CatalogEntry | None:
    return load().get(package)


# words that say nothing about which game it is
_NOISE = {"the", "vr", "quest", "meta", "oculus", "edition", "a", "of", "and"}


def _norm(text: str) -> str:
    """Lowercase letters and digits, everything else one space ("Batman™: Arkham Shadow" → "batman arkham shadow")."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split())


def _words(text: str) -> list[str]:
    return [w for w in _norm(text).split() if w not in _NOISE] or _norm(text).split()


def package_core(package: str) -> str:
    """A package id without its first (country/company type) part: a repack's "ru.camouflaj.manta" and the store's
    "com.camouflaj.manta" have the same core."""
    parts = (package or "").lower().split(".")
    return ".".join(parts[1:]) if len(parts) > 2 else ".".join(parts)


def _text_score(query: str, title: str) -> float:
    """How well a typed query matches a title, 0..1: whole matches and every query word found first, then typos."""
    from difflib import SequenceMatcher

    q, t = _norm(query), _norm(title)
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    qw, tw = _words(query), _words(title)

    def match(w: str, words: list[str]) -> float:
        """1 when a word starts with `w` (or `w` with most of a word), else its closest spelling (typos)."""
        if any(x.startswith(w) or (len(x) >= 4 and w.startswith(x) and len(x) >= 0.75 * len(w)) for x in words):
            return 1.0
        best = max((SequenceMatcher(None, w, x).ratio() for x in words), default=0.0)
        return best if best >= 0.75 else 0.0
    words = sum(match(w, tw) for w in qw) / len(qw) if qw else 0.0
    # titles that hold more than what was asked rank a little lower ("Batman" → "Batman: Arkham Shadow" before a
    # longer one): covering the title's words counts too
    covered = sum(match(x, qw) for x in tw) / len(tw) if tw else 0.0
    whole = 0.85 * SequenceMatcher(None, q, t).ratio()  # short titles match anything a little: weighed down
    contains = 0.9 if (q in t or t in q) else 0.0
    return max(whole, contains, 0.75 * words + 0.2 * covered)


def _package_score(a: str, b: str) -> float:
    from difflib import SequenceMatcher

    a, b = a.lower(), b.lower()
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ca, cb = package_core(a), package_core(b)
    if ca == cb:
        return 0.98
    return 0.9 * SequenceMatcher(None, ca, cb).ratio()


def search(query: str = "", package: str = "", kind: str = "quest", limit: int = 30,
           entries: dict[str, CatalogEntry] | None = None) -> list[tuple[float, CatalogEntry]]:
    """Catalog entries for a typed query, closest first (the recipe picker, GitHub #508): matched by title and by
    package id, typos and extra words allowed. `package` = the game's own package id: entries with the same id core
    (another build or a repack of the game, e.g. ru.camouflaj.manta ↔ com.camouflaj.manta) rank first. Only entries
    of the same kind (Quest/Android vs PC VR) can be applied to a game. An empty query lists every entry by title."""
    entries = load() if entries is None else entries
    scored = []
    looks_like_package = "." in (query or "") and " " not in (query or "").strip()
    for e in entries.values():
        if (e.kind or "quest") != (kind or "quest"):
            continue
        score = 0.0
        if query.strip():
            score = _text_score(query, e.title)
            if looks_like_package:
                score = max(score, _package_score(query.strip(), e.package))
            else:
                score = max(score, 0.85 * _text_score(query, e.package.replace(".", " ").replace("_", " ")))
        own = _package_score(package, e.package) if package else 0.0
        if own >= 0.9:  # the same game under another id: first, whatever was typed
            score = max(score, own) + 0.05
        elif not query.strip():
            score = 0.0
        if query.strip() and score < 0.5:
            continue
        scored.append((round(score, 4), e))
    scored.sort(key=lambda se: (-se[0], _norm(se[1].title), se[1].package))
    return scored[:limit] if limit else scored


def save_user_entry(entry: CatalogEntry) -> Path:
    """Save the user's own recipe for a game, with the catalog entry it is saved over (its base for later merges)."""
    maintained = maintained_entry(entry.package)
    path = user_catalog_dir() / f"{entry.package}.yaml"
    path.write_text(to_yaml(entry), encoding="utf-8")
    _write_base(entry.package, maintained)
    load(refresh=True)
    return path


# device.* patches a recipe switches on by id (device.files / device.lepton_env carry their own catalog fields). The
# engine drops these heuristic suggestions from a catalog recipe that doesn't choose them
TOGGLED_DEVICE = ("device.text_input_window",)
# device.* toggles a shared recipe carries ("Share working recipe", GitHub #607/#608); with their non-default settings
# in device_params. Not the user's own choices for their Frame (language, extra folder)
EXPORTED_DEVICE = ("device.text_input_window", "device.offline", "device.steam_gamepad", "device.hide_navbar",
                   "device.hybrid_app", "device.display_mode")


def _heuristic_patches(g: dict) -> set[str] | None:
    """The patches FramePort suggests for the game without any catalog entry (what a catalog recipe is applied on top
    of), or None when the library entry has no analysis to tell."""
    from ..core import library
    from . import engine

    a = g.get("analysis") or {}
    if not a.get("package"):
        return None
    try:
        return set(engine.suggest(library.analysis_from_dict(a), use_catalog=False).patches)
    except Exception:  # noqa: BLE001 - a malformed analysis: export as before
        return None


def entry_from_library(g: dict, status: str | None = None, notes: str | None = None,
                       verified: dict | None = None) -> CatalogEntry:
    """A catalog recipe from a library entry (what "Save as known-good" and "Share working recipe" publish). It holds
    everything the engine needs to give this recipe back: patches the heuristic suggestion (no catalog) wouldn't turn
    on, also default-on ones it suggests only for some games (frame.ovr_org_scoped_id, GitHub #681), suggested ones
    the recipe turned off (frame_remove), the device toggles and the headset model (#607, #608, #720)."""
    import time

    from ..core import library
    from ..patches import base
    from ..patches.overport import DEFAULT_OVERPORT

    package = g["package"]
    r = library.recipe_from_dict(g["recipe"])
    a = g.get("analysis") or {}
    if status is None:  # the game's own status ("works with issues" stays that; untested = works, it's being saved)
        status = r.status if r.status in ("works", "issues") else "works"
    common = dict(package=package, title=g.get("title") or package, status=status,
                  notes=r.notes if notes is None else notes,
                  tested_version=a.get("version") or "", engine=a.get("engine") or "", xr=a.get("xr") or "",
                  verified={k: v for k, v in {"date": time.strftime("%Y-%m-%d"),
                                              "known_good_sha256": (g.get("build") or {}).get("sha256"),
                                              **(verified or {})}.items() if v},
                  source_hint=generic_source_hint(g.get("name", "")))
    if g.get("kind") == "rift":
        env = r.params("pcvr.proton_env").get("env") or ""
        return CatalogEntry(
            **common, kind="rift", quest_package=g.get("quest_package"), as_is=r.as_is,
            pcvr=[p for p in r.patches if p not in ("pcvr.proton_env", "pcvr.proton_tool")],
            pcvr_remove=[p for p in ("pcvr.revive",) if p not in r.patches],
            proton_env=dict(line.split("=", 1) for line in env.splitlines() if "=" in line),
            proton_tool=r.params("pcvr.proton_tool").get("tool") or "")

    def cat(p):
        try:
            return base.get(p)
        except KeyError:
            return None
    heuristic = _heuristic_patches(g)

    def suggested(p) -> bool:  # without an analysis: the default-on patches, as before
        return p in heuristic if heuristic is not None else bool(cat(p) and cat(p).default_on)

    def removable(p) -> bool:
        """A suggested patch the recipe turned off that the catalog recipe would keep (the engine drops the other
        suggestions a recipe doesn't choose itself)."""
        c = cat(p)
        if c is None or p in r.patches or p in TOGGLED_DEVICE:
            return False
        return p.startswith("adapter.") or c.category == "device" or (c.category == "frame" and c.default_on)
    device = [p for p in r.patches if p in EXPORTED_DEVICE]
    device_params = {}
    for p in device:
        defaults = {prm.key: prm.default for prm in getattr(cat(p), "params", None) or []}
        changed = {k: v for k, v in (r.patches.get(p) or {}).items() if k in defaults and v != defaults[k]}
        if changed:
            device_params[p] = changed
    headset = str(r.params("device.headset_model").get("model") or "") if "device.headset_model" in r.patches else ""
    entry = CatalogEntry(
        **common, as_is=r.as_is,
        overport_extra=[p for p in r.patches
                        if (c := cat(p)) and c.category == "overport" and p not in DEFAULT_OVERPORT],
        overport_remove=[p for p in DEFAULT_OVERPORT if p not in r.patches],
        alt_overport=r.alt_patches, use_alt=r.use_alt,
        frame=[p for p in r.patches if (c := cat(p)) and c.category == "frame"
               and (not c.default_on or not suggested(p))],
        frame_remove=sorted(p for p in (heuristic or ()) if removable(p)),
        device=device, device_params=device_params, headset_model=headset,
        adapter={p.split(".", 1)[1]: v.get("value") for p, v in r.patches.items() if p.startswith("adapter.")},
        device_files=r.params("device.files").get("files", {}),
        config_sync=r.params("device.config_sync").get("files", {}),
        shared_folder={k: v for k, v in r.params("device.shared_folder").items() if k in ("game", "folder")},
        foveation=r.params("device.foveation").get("mode") or "",
        foveation_radius=float(r.params("device.foveation").get("radius") or 0),
        foveation_test=bool(r.params("device.foveation").get("test", False)))
    entry.min_app = needed_min_app(entry.to_dict())
    return entry


def generic_source_hint(name: str) -> str:
    """The game's title from a download folder name, without what varies between releases: version ("v20022+2.0.22"),
    bracketed notes ("(Pro)", "(English Only)") and release-tag suffixes ("-TAG")."""
    import re

    t = re.sub(r"[\(\[][^)\]]*[\)\]]", " ", name or "")
    t = re.split(r"\s+v\d", t)[0]
    t = re.sub(r"\s+-\s*[A-Za-z0-9]+\s*$", "", t)
    return " ".join(t.split()).strip(" -")


def source_hint_matches(hint: str, folder_name: str) -> bool:
    """Loose match of a recipe's source hint against a download folder name (case, punctuation, version and release
    tags don't matter)."""
    import re

    def norm(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", s.lower())
    want = norm(generic_source_hint(hint))
    return bool(want) and want in norm(folder_name)


def to_yaml(entry: CatalogEntry) -> str:
    return yaml.safe_dump(entry.to_dict(), sort_keys=False, allow_unicode=True, width=110)

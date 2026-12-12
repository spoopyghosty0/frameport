"""A user's saved recipe takes later catalog fixes without losing the user's own changes (GitHub #440, #480)."""
import pytest
import yaml

from frameport.recommend import catalog

PKG = "com.example.merge"


def _e(origin="bundled", **kw):
    return catalog.CatalogEntry.from_dict({"package": PKG, "title": "Merge", **kw}, origin)


def test_catalog_changes_come_in_and_user_changes_stay():
    base = _e(frame=["frame.nodebug"], adapter={"scale": 1.0, "fov": 1}, notes="old")
    user = _e("user", frame=["frame.nodebug", "device.offline"], adapter={"scale": 1.4, "fov": 1}, notes="old",
              verified={"date": "2026-11-01"})
    new = _e(frame=["frame.nodebug", "frame.justdance_local_save"], frame_remove=["frame.ovrstubs"],
             adapter={"scale": 1.0, "fov": 2}, notes="new", shared_folder={"game": "com.drbeef.jkxr", "folder": "J"})
    merged, conflicts = catalog.merge_entries(base, user, new)
    assert merged.frame == ["frame.nodebug", "device.offline", "frame.justdance_local_save"]
    assert merged.frame_remove == ["frame.ovrstubs"]
    assert merged.adapter == {"scale": 1.4, "fov": 2}  # the user's scale, the catalog's new fov
    assert merged.notes == "new" and merged.shared_folder == {"game": "com.drbeef.jkxr", "folder": "J"}
    assert merged.verified == {"date": "2026-11-01"} and merged.origin == "user" and not conflicts


def test_a_real_conflict_keeps_the_users_value():
    base = _e(adapter={"scale": 1.0}, frame=["frame.nodebug"])
    user = _e("user", adapter={"scale": 1.4})  # also turned frame.nodebug off
    new = _e(adapter={"scale": 1.2}, frame=["frame.nodebug"], frame_remove=["frame.ovrstubs"])
    merged, conflicts = catalog.merge_entries(base, user, new)
    assert merged.adapter == {"scale": 1.4} and merged.frame == [] and merged.frame_remove == ["frame.ovrstubs"]
    assert conflicts == [("adapter", "scale")]


def test_a_catalog_removal_reaches_an_untouched_item():
    base = _e(frame=["frame.nodebug", "frame.unity_no_msaa"])
    user = _e("user", frame=["frame.nodebug", "frame.unity_no_msaa"], adapter={"scale": 2})
    new = _e(frame=["frame.nodebug"])
    merged, _ = catalog.merge_entries(base, user, new)
    assert merged.frame == ["frame.nodebug"] and merged.adapter == {"scale": 2}


def test_legacy_user_recipe_only_gets_additions_after_a_newer_catalog_entry():
    user = _e("user", frame=["frame.nodebug"], adapter={"scale": 1.4}, verified={"date": "2026-10-01"})
    older = _e(frame=["frame.unity_no_msaa"], adapter={"scale": 1.0}, verified={"date": "2026-09-01"})
    assert catalog.user_recipe(user, older, None) == (user, [])  # the user's own save is newer: as saved
    newer = _e(frame=["frame.unity_no_msaa"], adapter={"scale": 1.0, "fov": 2},
               shared_folder={"game": "a.b", "folder": "X"}, updated="2026-11-01")
    merged, conflicts = catalog.user_recipe(user, newer, None)
    assert merged.frame == ["frame.nodebug", "frame.unity_no_msaa"] and merged.adapter == {"scale": 1.4, "fov": 2}
    assert merged.shared_folder == {"game": "a.b", "folder": "X"} and not conflicts


@pytest.fixture(autouse=True)
def _fresh_catalog_after():
    """The tests below point the catalog at a temporary folder; drop that cache so later tests see the real one."""
    yield
    catalog._cache = None


def _bundled(tmp_path, monkeypatch, **kw):
    games = tmp_path / "catalog" / "games"
    games.mkdir(parents=True, exist_ok=True)
    (games / f"{PKG}.yaml").write_text(yaml.safe_dump({"package": PKG, "title": "Merge", "status": "works", **kw}))
    monkeypatch.setattr(catalog, "catalog_dir", lambda: tmp_path / "catalog")
    monkeypatch.setenv("FRAMEPORT_NO_CATALOG_UPDATE", "1")
    catalog.load(refresh=True)


def test_saved_recipe_follows_the_catalog_and_reset_lets_it_go(tmp_path, monkeypatch):
    _bundled(tmp_path, monkeypatch, frame=["frame.nodebug"], adapter={"scale": 1.0})
    mine = _e("user", frame=["frame.nodebug"], adapter={"scale": 1.5}, verified={"date": "2026-11-01"})
    catalog.save_user_entry(mine)
    assert catalog.lookup(PKG).adapter == {"scale": 1.5} and catalog.lookup(PKG).origin == "user"
    # the catalog gets a fix (#480: a new patch) and changes the setting the user changed too
    _bundled(tmp_path, monkeypatch, frame=["frame.nodebug", "frame.justdance_local_save"], adapter={"scale": 1.2})
    got = catalog.lookup(PKG)
    assert got.origin == "user" and got.frame == ["frame.nodebug", "frame.justdance_local_save"]
    assert got.adapter == {"scale": 1.5}
    assert catalog.merge_conflicts(PKG) and catalog.maintained_entry(PKG).adapter == {"scale": 1.2}
    catalog.keep_user_entry(PKG)  # "Keep mine": the notice goes, the merged recipe stays
    assert not catalog.merge_conflicts(PKG) and catalog.lookup(PKG).rev() == got.rev()
    # "Reset to suggested recipe": the catalog's, not the user's copy
    assert catalog.discard_user_entry(PKG)
    assert catalog.lookup(PKG).origin == "bundled" and catalog.lookup(PKG).adapter == {"scale": 1.2}
    assert not catalog.discard_user_entry(PKG)


def test_reset_recipe_gives_the_catalog_recipe(tmp_path, monkeypatch):
    from frameport import pipeline
    from frameport.core import library
    from frameport.core.models import Analysis
    from frameport.recommend import engine

    _bundled(tmp_path, monkeypatch, frame=["frame.nodebug", "frame.justdance_local_save"])
    a = Analysis(package=PKG, version="1.0", label="Merge", abis=["arm64-v8a"], engine="Unity", xr="OpenXR",
                 graphics="Vulkan", direct_vrapi=False, libs=["libunity.so", "libOVRPlugin.so"],
                 launcher_activity=None, has_info_category=True, meta_permissions=[], uses_glad_gl=False,
                 unity_msaa_levels=0, oculus_os_classes=False, is_overport_output=False, debuggable=True,
                 extra={"size": 1})
    catalog.save_user_entry(_e("user", frame=["frame.nodebug"], verified={"date": "2026-11-01"}))
    library.upsert_game(PKG, title="Merge", analysis=a.to_dict(),
                        recipe=library.recipe_to_dict(engine.suggest(a)))
    r = pipeline.reset_recipe(PKG)
    assert r.source == "catalog (bundled)" and "frame.justdance_local_save" in r.patches

"""Shared / saved recipes give back the recipe they were made from (GitHub #607, #608, #681, #720)."""
import importlib.util
from pathlib import Path

import pytest

from frameport.core import library
from frameport.core.models import Analysis
from frameport.patches import base
from frameport.recommend import catalog, engine

ROOT = Path(__file__).resolve().parents[1]


def _analysis(**kw):
    d = dict(package="com.example.exported", version="1.0", label="Exported", abis=["arm64-v8a"], engine="Unity",
             xr="OpenXR", graphics="Vulkan (declared in manifest)", direct_vrapi=False,
             libs=["libunity.so", "libil2cpp.so", "libOVRPlugin.so"], launcher_activity=None,
             has_info_category=True, meta_permissions=[], uses_glad_gl=False, unity_msaa_levels=0,
             oculus_os_classes=False, is_overport_output=False, debuggable=True, extra={"size": 1})
    d.update(kw)
    return Analysis(**d)


def _game(analysis, recipe):
    return {"package": analysis.package, "title": "Exported", "analysis": analysis.to_dict(),
            "recipe": library.recipe_to_dict(recipe)}


def test_saved_recipe_round_trips_device_toggles_default_on_patches_and_headset_model():
    a = _analysis()
    base.load_all()
    r = engine.suggest(a, use_catalog=False)
    assert "frame.ovr_org_scoped_id" not in r.patches  # default-on, but only suggested for known games
    r.patches["frame.ovr_org_scoped_id"] = {}
    r.patches["device.offline"] = {}
    r.patches["device.steam_gamepad"] = {"swap_ab": True, "swap_sticks": False}
    r.patches["device.headset_model"] = {"model": "quest2"}
    off = next(p for p in r.patches if base.get(p).category == "frame" and base.get(p).default_on
               and p not in ("frame.adapter", "frame.ovr_org_scoped_id") and not base.get(p).requires)
    r.patches.pop(off)
    e = catalog.entry_from_library(_game(a, r))
    assert "frame.ovr_org_scoped_id" in e.frame and off in e.frame_remove
    assert e.device == ["device.offline", "device.steam_gamepad"]
    assert e.device_params == {"device.steam_gamepad": {"swap_ab": True}}  # only what differs from the default
    assert e.headset_model == "quest2" and e.min_app == catalog.FIELD_MIN_APP["headset_model"]
    catalog.save_user_entry(e)
    back = engine.suggest(a)
    assert back.source == "catalog (user)"
    r.patches["device.steam_gamepad"].pop("swap_sticks")  # a default setting isn't written down
    assert back.patches == r.patches


def test_unchanged_suggestion_exports_no_extras():
    a = _analysis(package="com.example.plain")
    r = engine.suggest(a, use_catalog=False)
    e = catalog.entry_from_library(_game(a, r))
    assert not e.frame_remove and not e.headset_model and not e.device_params and not e.min_app
    assert not [p for p in e.frame if base.get(p).default_on]


def test_new_fields_need_a_newer_app():
    assert catalog.needed_min_app({"headset_model": "quest2"}) == "1.4.2"
    assert catalog.needed_min_app({"headset_model": "quest2", "min_app": "2.0.0"}) == "2.0.0"
    assert catalog.needed_min_app({"frame": ["frame.nodebug"]}) == ""
    assert catalog.needed_min_app({"device_files": {"internal:files/config.ini": "x"}}) == "1.4.3"  # GitHub #717
    assert catalog.needed_min_app({"device_files": {"user.cfg": "x"}}) == ""
    assert catalog.unusable_reason({"package": "a.b", "title": "x", "headset_model": "quest9"}) is not None


def _script():
    spec = importlib.util.spec_from_file_location("catalog_from_issue", ROOT / "scripts/catalog_from_issue.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_issue_validator_sets_min_app_for_the_headset_model():
    s = _script()
    e = s.validate({"package": "com.example.acc", "title": "Acc", "headset_model": "quest2"})
    assert e.headset_model == "quest2" and e.min_app == "1.4.2"
    with pytest.raises(s.Invalid):
        s.validate({"package": "com.example.acc", "title": "Acc", "headset_model": "quest9"})
    with pytest.raises(s.Invalid):
        s.validate({"package": "com.example.acc", "title": "Acc", "device_params": {"device.offline": {"x": 1}}})

"""YouTube VR's catalog entry: adding the APK is enough, and the optional 8K parts stay off."""
from types import SimpleNamespace

import yaml

from frameport.patches import base
from frameport.patches.frame.manifest_fixes import KNOWN_START_ACTIVITIES, _start_activity

PACKAGE = "com.google.android.apps.youtube.vr.oculus"
OPTIONAL_8K = {"device.build_identity", "frame.youtube_8k_list"}
NEEDED = {"frame.youtube_hybrid_mode", "frame.start_activity", "frame.impress_view_display_size",
          "frame.media_surface_retry", "frame.static_openxr_loader", "frame.keep_system_libraries",
          "device.text_input_window", "device.keep_keystore", "device.hybrid_app", "device.headset_model"}


def _entry():
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "catalog" / "games" / f"{PACKAGE}.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_entry_names_every_youtube_patch_and_they_exist():
    entry = _entry()
    chosen = set(entry["frame"]) | set(entry["device"])
    assert NEEDED <= chosen
    for pid in chosen:
        assert base.get(pid) is not None, pid


def test_optional_8k_and_sign_in_patches_are_not_in_the_entry():
    entry = _entry()
    chosen = set(entry["frame"]) | set(entry["device"])
    assert not chosen & (OPTIONAL_8K | {"frame.youtube_signin_passthrough"})
    for pid in OPTIONAL_8K:
        assert base.get(pid) is not None and not base.get(pid).default_on, pid


def test_start_activity_defaults_to_youtubes_immersive_activity():
    analysis = SimpleNamespace(package=PACKAGE, extra={"vr_activity": "other.Activity"})
    assert _start_activity({}, analysis) == KNOWN_START_ACTIVITIES[PACKAGE]
    assert _start_activity({"activity": "x.Y"}, analysis) == "x.Y"
    other = SimpleNamespace(package="com.example.game", extra={"vr_activity": "a.B"})
    assert _start_activity({}, other) == "a.B"

"""device.files with an "internal:" path (GitHub #717): files in the app's internal storage, never over the game's or
the user's own version."""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[1] / "agent" / "frameport_agent.py"
PKG = "org.gt4revisited.gt4r"
CONFIG = "[game]\ndisc = /sdcard/GT4.iso\n"


def load_agent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("FRAMEPORT_SAVES_NS", raising=False)
    spec = importlib.util.spec_from_file_location("internal_files_agent", AGENT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "as_owner", lambda: [])
    return mod


def game(a, tmp_path, files, managed=None, folder=True):
    base = tmp_path / "games" / PKG
    anchor = Path(a.ANCHORS) / PKG
    anchor.mkdir(parents=True)
    if folder:
        (base / "lepton-data/internal" / PKG).mkdir(parents=True)
    dep = {"package": PKG, "base": str(base), "appid": 1, "title": "GT4", "internal_files": files,
           "managed_internal_files": managed or {}}
    (anchor / "deployment.json").write_text(json.dumps(dep))
    return base / "lepton-data/internal" / PKG


def test_split_device_files(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    ext, internal = a.split_device_files({"user.cfg": "x", "internal:files/config.ini": CONFIG})
    assert ext == {"user.cfg": "x"} and internal == {"files/config.ini": CONFIG}
    for bad in ("internal:", "internal:/etc/passwd", "internal:../x", "internal:files/../../x", "internal:."):
        with pytest.raises(a.AgentError):
            a.split_device_files({bad: "x"})


def test_written_when_absent_then_kept_once_the_game_or_user_changed_it(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    root = game(a, tmp_path, {"files/config.ini": CONFIG})
    res = a.apply_internal_files(PKG)
    target = root / "files/config.ini"
    assert res["written"] == ["files/config.ini"] and target.read_text() == CONFIG
    assert oct(target.stat().st_mode & 0o777) == "0o660"
    sha = hashlib.sha256(CONFIG.encode()).hexdigest()
    assert a.deployment(PKG)["managed_internal_files"] == {"files/config.ini": sha}
    # a new recipe version replaces FramePort's own copy
    dep = a.deployment(PKG)
    dep["internal_files"] = {"files/config.ini": CONFIG + "extra = 1\n"}
    a.write_deployment(PKG, dep)
    assert a.apply_internal_files(PKG)["written"] == ["files/config.ini"]
    # the user (or the game) edits it: never overwritten again, and not removed when the recipe drops it
    target.write_text("[game]\ndisc = /sdcard/other.iso\n")
    dep = a.deployment(PKG)
    dep["internal_files"] = {"files/config.ini": CONFIG}
    a.write_deployment(PKG, dep)
    res = a.apply_internal_files(PKG)
    assert res["kept"] == ["files/config.ini"] and "other.iso" in target.read_text()
    dep = a.deployment(PKG)
    dep["internal_files"] = {}
    a.write_deployment(PKG, dep)
    assert not a.apply_internal_files(PKG).get("removed") and target.exists()


def test_the_games_own_file_is_never_replaced(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    root = game(a, tmp_path, {"files/config.ini": CONFIG})
    (root / "files").mkdir()
    (root / "files/config.ini").write_text("[game]\nlanguage = en\n")
    assert a.apply_internal_files(PKG)["kept"] == ["files/config.ini"]
    assert (root / "files/config.ini").read_text() == "[game]\nlanguage = en\n"


def test_dropped_from_the_recipe_removes_frameports_unchanged_copy(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    root = game(a, tmp_path, {"files/config.ini": CONFIG})
    a.apply_internal_files(PKG)
    dep = a.deployment(PKG)
    dep["internal_files"] = {}
    a.write_deployment(PKG, dep)
    assert a.apply_internal_files(PKG)["removed"] == ["files/config.ini"]
    assert not (root / "files/config.ini").exists() and a.deployment(PKG)["managed_internal_files"] == {}


def test_links_are_never_followed(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    root = game(a, tmp_path, {"files/config.ini": CONFIG})
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "files").symlink_to(outside)
    with pytest.raises(a.AgentError, match="link"):
        a.apply_internal_files(PKG)
    assert not list(outside.iterdir())


def test_waits_for_the_apps_folder_on_the_first_start(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    game(a, tmp_path, {"files/config.ini": CONFIG}, folder=False)
    assert a.apply_internal_files(PKG) == {"waiting": True}
    assert a.deployment(PKG)["managed_internal_files"] == {}


@pytest.mark.skipif(sys.platform == "win32", reason="runs the agent as the launcher does")
def test_launcher_step_writes_once_the_folder_appears(tmp_path):
    """The worker returns at once and its background helper writes the file when Android makes the folder."""
    import time

    home = tmp_path
    anchor = home / "Applications/quest-frame" / PKG
    anchor.mkdir(parents=True)
    base = home / "games" / PKG
    (anchor / "deployment.json").write_text(json.dumps({"package": PKG, "base": str(base), "appid": 1,
                                                        "internal_files": {"files/config.ini": CONFIG}}))
    env = {"HOME": str(home), "PATH": "/nonexistent"}  # no podman: written directly
    start = time.time()
    log = tmp_path / "internal-files.log"
    with open(log, "w") as f:  # as the launcher runs it: output into a log file
        code = subprocess.run([sys.executable, str(AGENT), "_internal_files", PKG], env=env, stdout=f,
                              stderr=subprocess.STDOUT, timeout=30).returncode
    assert code == 0 and time.time() - start < 10 and '"waiting": true' in log.read_text()
    (base / "lepton-data/internal" / PKG).mkdir(parents=True)
    target = base / "lepton-data/internal" / PKG / "files/config.ini"
    for _ in range(100):
        if target.exists():
            break
        time.sleep(0.1)
    assert target.read_text() == CONFIG


def test_launcher_line_follows_the_deployment(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    a.write_launcher(str(anchor), "/b", PKG, "GT4", 1, "/lepton/lepton", {}, internal_files=True)
    text = (anchor / "launch.sh").read_text()
    line = next(x for x in text.splitlines() if " _internal_files " in x)
    assert text.index(line) < text.index("\nsetsid ")
    assert a.set_internal_files_line(text, PKG, True) == text
    assert " _internal_files " not in a.set_internal_files_line(text, PKG, False)
    assert subprocess.run(["bash", "-n", str(anchor / "launch.sh")]).returncode == 0
    os.remove(anchor / "launch.sh")
    a.write_launcher(str(anchor), "/b", PKG, "GT4", 1, "/lepton/lepton", {})
    assert " _internal_files " not in (anchor / "launch.sh").read_text()  # no deployment with internal files

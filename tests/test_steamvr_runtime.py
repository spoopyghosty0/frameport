"""pcvr.steamvr_runtime (GitHub #694): SteamVR's Windows OpenXR manifest + the prefix's ActiveRuntime before a start."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[1] / "agent" / "frameport_agent.py"

SYSTEM_REG = ('WINE REGISTRY Version 2\n;; All keys relative to \\\\Machine\n\n#arch=win64\n\n'
              '[Software\\\\Khronos\\\\OpenXR\\\\1] 1764000000\n#time=1dc5e2b7c7a1b2c\n'
              '"ActiveRuntime"="C:\\\\openxr\\\\wineopenxr64.json"\n\n'
              '[Software\\\\Wine\\\\VR] 1764000000\n"state"=dword:00000001\n')


def load_agent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("steamvr_runtime_agent", AGENT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "ANCHORS", str(tmp_path / "apps"))
    return mod


def test_reg_set_string_replaces_adds_and_keeps_the_rest(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    value = "Z:\\home\\u\\.local\\share\\Steam\\steamapps\\common\\SteamVR\\steamxr_win64.json"
    new, prev = a.reg_set_string(SYSTEM_REG, a.OPENXR_REG_KEY, "ActiveRuntime", value)
    assert prev == "C:\\openxr\\wineopenxr64.json"
    assert '"ActiveRuntime"="Z:\\\\home\\\\u\\\\.local\\\\share\\\\Steam\\\\steamapps\\\\common\\\\SteamVR\\\\' \
           'steamxr_win64.json"\n' in new
    assert new.replace(new.splitlines()[7], SYSTEM_REG.splitlines()[7]) == SYSTEM_REG  # only that line changed
    assert a.reg_set_string(new, a.OPENXR_REG_KEY, "ActiveRuntime", value) == (new, value)  # idempotent
    # a key without the value: added after its #time line, the next key untouched
    without = SYSTEM_REG.replace('"ActiveRuntime"="C:\\\\openxr\\\\wineopenxr64.json"\n', "")
    new, prev = a.reg_set_string(without, a.OPENXR_REG_KEY, "ActiveRuntime", value)
    assert prev is None and new.count('"ActiveRuntime"=') == 1
    assert "#time=1dc5e2b7c7a1b2c\n\"ActiveRuntime\"=" in new and new.endswith('"state"=dword:00000001\n')
    # no such key yet: appended as a new key with a timestamp
    bare = "WINE REGISTRY Version 2\n\n#arch=win64\n"
    new, prev = a.reg_set_string(bare, a.OPENXR_REG_KEY, "ActiveRuntime", value, now=1764000000)
    assert prev is None and new.startswith(bare)
    assert "\n\n[Software\\\\Khronos\\\\OpenXR\\\\1] 1764000000\n#time=" in new
    assert a.reg_set_string(new, a.OPENXR_REG_KEY, "ActiveRuntime", value)[0] == new


def _game(a, tmp_path, reg=SYSTEM_REG):
    base = tmp_path / "games/rift.vrkanojo"
    pfx = base / "compatdata/pfx"
    pfx.mkdir(parents=True)
    if reg is not None:
        (pfx / "system.reg").write_text(reg)
    (pfx / "drive_c/openxr").mkdir(parents=True)
    (pfx / "drive_c/openxr/wineopenxr64.json").write_text(json.dumps(
        {"file_format_version": "1.0.0", "runtime": {"name": "Wine OpenXR",
                                                     "library_path": "C:\\windows\\system32\\wineopenxr.dll"}}))
    steam = tmp_path / ".local/share/Steam"
    (steam / "steamapps").mkdir(parents=True, exist_ok=True)
    (steam / "steamapps/libraryfolders.vdf").write_text(
        f'"libraryfolders"\n{{\n\t"0"\n\t{{\n\t\t"path"\t\t"{steam}"\n\t}}\n}}\n')
    return {"package": "rift.vrkanojo", "kind": "pcvr", "base": str(base), "appid": 1, "proton": "proton"}


def test_apply_writes_the_manifest_and_active_runtime(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    dep = _game(a, tmp_path)
    res = a.apply_steamvr_runtime(dep)
    manifest = tmp_path / ".local/share/Steam/steamapps/common/SteamVR/steamxr_win64.json"
    assert res["manifest"] == str(manifest) and res["previous"] == "C:\\openxr\\wineopenxr64.json"
    data = json.loads(manifest.read_text())
    assert data["runtime"] == {"name": "SteamVR", "library_path": "C:\\windows\\system32\\wineopenxr.dll",
                               "VALVE_runtime_is_steamvr": True}
    reg = (Path(dep["base"]) / "compatdata/pfx/system.reg").read_text()
    assert '"ActiveRuntime"="' + a.reg_escape(a.windows_path(str(manifest))) + '"' in reg
    assert a.windows_path(str(manifest)).startswith("Z:\\")
    again = a.apply_steamvr_runtime(dep)  # the next start: nothing to change
    assert not again.get("manifest_written") and not again.get("registry_written") and "error" not in again


def test_someone_elses_manifest_is_left_alone(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    dep = _game(a, tmp_path)
    manifest = Path(a.steamvr_win_manifest())
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"runtime": {"library_path": "..\\\\bin\\\\vrclient_x64.dll"}}')
    res = a.apply_steamvr_runtime(dep)
    assert "error" in res and "vrclient" in manifest.read_text()
    assert (Path(dep["base"]) / "compatdata/pfx/system.reg").read_text() == SYSTEM_REG


def test_first_start_creates_the_prefix(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    dep = _game(a, tmp_path, reg=None)
    calls = []

    def fake_run_tree(cmd, env, cwd, log, timeout):
        calls.append((cmd, env))
        (Path(dep["base"]) / "compatdata/pfx/system.reg").write_text(SYSTEM_REG)
        return "", 0
    monkeypatch.setattr(a, "compat_command", lambda d, verb="waitforexitandrun": ["/proton", verb])
    monkeypatch.setattr(a, "run_tree", fake_run_tree)
    monkeypatch.setattr(a, "stop_prefix", lambda tool, prefix: None)
    monkeypatch.setattr(a, "session_env", lambda: {})
    monkeypatch.setenv("SteamGameId", "1")
    res = a.apply_steamvr_runtime(dep, tool={"dir": "/p", "name": "proton"})
    assert res.get("prefix_created") and res.get("registry_written")
    cmd, env = calls[0]
    assert cmd[-3:] == ["c:\\windows\\system32\\cmd.exe", "/c", "exit"] and "SteamGameId" not in env
    assert env["STEAM_COMPAT_DATA_PATH"] == str(Path(dep["base"]) / "compatdata")


def test_launcher_runs_the_step_only_with_the_patch(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    monkeypatch.setattr(a, "compat_command", lambda d: ["/proton", "waitforexitandrun"])
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    tool = {"dir": "/p", "name": "proton"}
    a.write_proton_launcher(str(anchor), "/b", "rift.vrkanojo", "X", 1, tool, "X.exe", False, {})
    plain = (anchor / "launch.sh").read_text()
    a.write_proton_launcher(str(anchor), "/b", "rift.vrkanojo", "X", 1, tool, "X.exe", False, {},
                            steamvr_runtime=True)
    text = (anchor / "launch.sh").read_text()
    assert "_steamvr_runtime" not in plain
    step = next(line for line in text.splitlines() if "_steamvr_runtime" in line)
    assert step.endswith(' _steamvr_runtime rift.vrkanojo >>"$base/launch.log" 2>&1 || true')
    assert text.index(step) < text.index("exec /proton") and text.replace(step + "\n", "") == plain


@pytest.mark.skipif(sys.platform == "win32", reason="runs the agent as the launcher does")
def test_step_never_fails_the_launch(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    out = subprocess.run([sys.executable, str(AGENT), "_steamvr_runtime", "rift.missing"], env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0


def test_patch_is_registered_for_rift_games_only():
    from frameport.patches import base as patches_base
    from frameport.patches import pcvr  # noqa: F401 - registers the patches

    patch = patches_base.get("pcvr.steamvr_runtime")
    assert patch.category == "pcvr" and patch.stage == "install"

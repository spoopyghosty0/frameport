"""Agent: Steam's keyboard opened for an app's text field (KEYBOARD_REQUEST lines in launch.log)."""
import importlib.util
import os
import threading
import time
from pathlib import Path

AGENT = Path(__file__).resolve().parents[1] / "agent" / "frameport_agent.py"


def _agent():
    spec = importlib.util.spec_from_file_location("frameport_agent_kb", AGENT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_keyboard_requests_only_new_lines_and_debounced(tmp_path):
    a = _agent()
    log = tmp_path / "launch.log"
    log.write_text("before the worker: fp_keyboard: open\n")
    calls, stop = [], [False]
    t = threading.Thread(target=a.keyboard_requests, args=(str(log), lambda: not stop[0]),
                         kwargs=dict(poll=0.02, gap=0.5, opener=lambda: calls.append(1)))
    t.start()
    time.sleep(0.1)
    with open(log, "a") as f:
        f.write("I fp_keyboard: open\nI fp_keyboard: open\n")
    time.sleep(0.2)
    stop[0] = True
    t.join()
    assert calls == [1]


def test_keyboard_chars_and_forwarding():
    a = _agent()
    raw = (1201).to_bytes(4, "little") + bytes(8) + b"g" + bytes(51)
    assert a.keyboard_chars(raw) == "g"
    typed = []
    kb = type("KB", (), {"type_text": lambda self, s: typed.append(s)})()
    a.forward_keyboard_chars("a\x7f\r", kb)
    assert typed == ["a\b\n"]
    assert {"\b", "\n"} <= set(a.TEXT_KEYS)


def test_keyboard_transform_centres_on_the_head_yaw():
    a = _agent()
    # head at (1, 1.6, 2), looking down -Z (identity rotation)
    m = a.keyboard_transform([1, 0, 0, 1, 0, 1, 0, 1.6, 0, 0, 1, 2], distance=0.8, drop=0.4, tilt=30)
    pos = (m[3], m[7], m[11])
    assert abs(pos[0] - 1) < 1e-6 and abs(pos[1] - 1.2) < 1e-6 and abs(pos[2] - 1.2) < 1e-6
    normal = (m[2], m[6], m[10])  # the keyboard's +Z faces back up towards the eyes
    assert normal[1] > 0.4 and normal[2] > 0.8
    # turned 90 degrees left (forward = -X): the keyboard goes to the left, the pitch of the head doesn't matter
    m = a.keyboard_transform([0, 0.7, 0.7, 0, 0, 0.7, -0.7, 1.6, -1, 0, 0, 0], distance=1, drop=0, tilt=0)
    assert abs(m[3] + 1) < 1e-6 and abs(m[11]) < 1e-6


def test_steam_start_menu_seen_in_the_dashboard_log(tmp_path):
    a = _agent()
    ui = tmp_path / "vrwebhelper_systemui.txt"
    ui.write_bytes(b"old line ShowGame/ShowOverlay bOpenDashboard true\n")
    found, pos = a.dashboard_log_has(str(ui), None, a.STEAM_START_MENU_MARKERS)
    assert not found  # only what comes after the first look
    with open(ui, "ab") as f:
        f.write(b"| [Dashboard] [ShowDashboardOverlay] CAppInfoManager::NoMoreSceneAppTransition bOpenDashboard true\n")
    found, pos2 = a.dashboard_log_has(str(ui), pos, a.STEAM_START_MENU_MARKERS)
    assert found and pos2 > pos


def test_start_menu_closed_when_steamvr_makes_the_game_the_scene_app(tmp_path):
    a = _agent()
    game, ui, server = tmp_path / "launch.log", tmp_path / "ui.txt", tmp_path / "vrserver.txt"
    for f in (game, ui):
        f.write_bytes(b"")
    server.write_bytes(b"old StartSceneApplicationTransitionFromProcess( 1, x, steam.app.1)\n")
    calls, visible = [], [True]

    def steam_js(expr):
        calls.append(expr)
        if "IsDashboardVisible" in expr:
            return visible[0]
        visible[0] = False

    a.steam_js = steam_js
    t = threading.Thread(target=a.close_start_dashboard, args=(str(game), lambda: True),
                         kwargs=dict(wait_start=5, window=0.3, poll=0.02, ui_log=str(ui), server_log=str(server)))
    t.start()
    time.sleep(0.1)
    assert not calls  # the old line doesn't count
    with open(server, "ab") as f:  # launch.log still has nothing from the game
        f.write(b"StartSceneApplicationTransitionFromProcess( 2, /system/bin/app_process64, steam.app.2)\n")
    t.join(3)
    assert not t.is_alive()
    assert "SteamClient.OpenVR.VROverlay.HideDashboard()" in calls

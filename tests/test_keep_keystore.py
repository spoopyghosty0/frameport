"""device.keep_keystore: Lepton deletes an app's /data overlay (with its Android keystore keys) when the APK changes;
FramePort's Podman wrapper keeps a copy of the key files and puts them back (YouTube VR's sign-in, 2026-12-07)."""
import os

from test_steam_gamepad import agent_module

from frameport.patches import base
from frameport.patches.base import InstallContext

APPID = "2555120070"
NAME = f"lepton-steamlaunch-{APPID}"
RUN = ["run", "--name", NAME, "--rootfs", "/x:O", "image"]


def env(data, on=True):
    return {"SteamAppId": APPID, "STEAM_COMPAT_DATA_PATH": str(data), **({"FRAMEPORT_KEEP_KEYSTORE": "1"} if on else {})}


def test_patch_sets_the_launcher_env():
    ctx = InstallContext(package="com.example", params={}, files={}, env={}, adapter_settings={})
    base.get("device.keep_keystore").install(ctx)
    assert ctx.env == {"FRAMEPORT_KEEP_KEYSTORE": "1"}


def test_keys_saved_and_restored_after_lepton_cleared_the_overlay(monkeypatch, tmp_path):
    agent = agent_module(monkeypatch, tmp_path)
    data = tmp_path / "lepton-data"
    live = data / "baked/data_overlay/misc/keystore/user_0"
    live.mkdir(parents=True)
    (live / "10014_USRPKEY_AccountName").write_bytes(b"key")
    (live / ".10014_chr_USRPKEY_AccountName").write_bytes(b"chr")
    # normal start: copied out; nothing again while unchanged
    assert agent.keep_keystore(RUN, env(data)) == "saved"
    assert agent.keep_keystore(["stop", NAME], env(data)) is None
    copy = data / "frameport-keystore"
    assert sorted(os.listdir(copy)) == [".10014_chr_USRPKEY_AccountName", "10014_USRPKEY_AccountName"]
    # a key made during the session (sign-in) is saved when Lepton stops the container
    (live / "10014_USRPKEY_Other").write_bytes(b"new")
    assert agent.keep_keystore(["kill", NAME], env(data)) == "saved"
    # APK update: Lepton deleted the baked folder and makes a new one; the start puts the keys back
    import shutil
    shutil.rmtree(data / "baked")
    (data / "baked").mkdir()
    assert agent.keep_keystore(RUN, env(data)) == "restored"
    assert (live / "10014_USRPKEY_Other").read_bytes() == b"new"


def test_only_the_games_own_container_and_only_when_asked(monkeypatch, tmp_path):
    agent = agent_module(monkeypatch, tmp_path)
    data = tmp_path / "lepton-data"
    live = data / "baked/data_overlay/misc/keystore/user_0"
    live.mkdir(parents=True)
    (live / "10014_USRPKEY_A").write_bytes(b"k")
    assert agent.keep_keystore(RUN, env(data, on=False)) is None
    assert agent.keep_keystore(["run", "--name", "other", "image"], env(data)) is None
    assert agent.keep_keystore(["exec", NAME, "true"], env(data)) is None
    assert not (data / "frameport-keystore").exists()
    # podman_run_args does it too and leaves the arguments alone
    assert agent.podman_run_args(RUN, env(data)) == RUN
    assert (data / "frameport-keystore/10014_USRPKEY_A").exists()


def test_launcher_line_puts_the_wrapper_on_path_for_the_keystore(monkeypatch, tmp_path):
    agent = agent_module(monkeypatch, tmp_path)
    assert "FRAMEPORT_KEEP_KEYSTORE" in agent.FEATURES_LINE
    old = agent.OLD_FEATURES_LINES[0]
    text = f"#!/bin/bash\nexport FRAMEPORT_KEEP_KEYSTORE=1\n{old}\nchild=''\n"
    new = agent.set_features_line(text, True)
    assert agent.FEATURES_LINE in new and old + "\n" not in new

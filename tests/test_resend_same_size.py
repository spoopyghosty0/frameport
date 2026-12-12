"""GitHub #742/#722: an update re-sends a data file the Frame has with the same size when it changed. The owner's rule:
size differs → send; same size and not changed on the PC since the last install → keep; same size and newer (or the
last install unknown) → compare a sampled hash computed on both sides, send when it differs."""
import contextlib
import importlib.util
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from frameport.core.events import Reporter
from frameport.core.models import Recipe
from frameport.install import installer

AGENT = Path(__file__).resolve().parents[1] / "agent" / "frameport_agent.py"
MiB = 1 << 20


@pytest.fixture
def agent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("frameport_agent_sample", AGENT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _file(path: Path, size: int, seed: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes((i * 7 + seed) % 251 for i in range(size)))
    return path


@pytest.mark.parametrize("size", [0, 5, 16 * MiB, 16 * MiB + 1, 40 * MiB + 3])
def test_pc_and_agent_hash_the_same_ranges(agent, tmp_path, size):
    assert installer.sample_ranges(size) == agent.sample_ranges(size)
    f = _file(tmp_path / "f.bin", size)
    assert installer.sample_sha256(f) == agent.sample_sha256(f)


def test_sampled_hash_sees_head_tail_and_inner_chunks(tmp_path):
    size = 40 * MiB
    ranges = installer.sample_ranges(size)
    assert ranges[0] == (0, 4 * MiB) and ranges[-1] == (size - 4 * MiB, 4 * MiB) and len(ranges) == 10
    assert all(a[0] + a[1] <= b[0] for a, b in zip(ranges, ranges[1:], strict=False))  # ordered, no overlap
    f = _file(tmp_path / "f.bin", size)
    base = installer.sample_sha256(f)
    for offset in (0, ranges[4][0] + 10, size - 1):
        data = bytearray(f.read_bytes())
        data[offset] ^= 0xFF
        g = tmp_path / "g.bin"
        g.write_bytes(bytes(data))
        assert installer.sample_sha256(g) != base
    small = _file(tmp_path / "s.bin", 1000)  # small files: the whole content
    data = bytearray(small.read_bytes())
    data[500] ^= 1
    (tmp_path / "t.bin").write_bytes(bytes(data))
    assert installer.sample_sha256(small) != installer.sample_sha256(tmp_path / "t.bin")


def test_agent_sample_hashes_prefers_incoming_and_reads_unpacked_images(agent, tmp_path):
    inc, app = tmp_path / "incoming" / "obb", tmp_path / "lepton-app" / "obb"
    new = _file(inc / "main.obb", 100, seed=1)
    _file(app / "main.obb", 100, seed=2)
    old = _file(app / "patch.obb", 50)
    image = app / "data.obb"
    image.mkdir()
    (image / agent.OBB_MARKER).write_text(json.dumps({"size": 9, "sample": "abc"}))
    legacy = app / "old.obb"
    legacy.mkdir()
    (legacy / agent.OBB_MARKER).write_text(json.dumps({"size": 9}))  # unpacked before the hash was recorded

    def paths(rel):
        return [str(inc / rel), str(app / rel)]
    got = agent.cmd_sample_hashes({"files": {r: paths(r) for r in
                                             ("main.obb", "patch.obb", "data.obb", "old.obb", "gone.obb")}})
    assert got["hashes"] == {"main.obb": agent.sample_sha256(new), "patch.obb": agent.sample_sha256(old),
                             "data.obb": "abc", "old.obb": None, "gone.obb": None}
    assert "sample_hashes" in agent.COMMANDS


class HashFrame:
    """Answers sample_hashes from files standing in for the Frame's copies (or fails like an older agent)."""

    def __init__(self, copies: dict[str, Path] | None = None, old_agent: bool = False):
        self.copies, self.old_agent, self.calls = copies or {}, old_agent, []

    def agent(self, command, timeout=None, **args):
        self.calls.append((command, args))
        assert command == "sample_hashes"
        if self.old_agent:
            raise RuntimeError("usage: frameport_agent.py <...>")
        return {"hashes": {rel: installer.sample_sha256(self.copies[rel]) if rel in self.copies else None
                           for rel in args["files"]}}


def test_decision(tmp_path):
    same_a = _file(tmp_path / "pc" / "a.obb", 64)
    changed = _file(tmp_path / "pc" / "b.obb", 64, seed=1)
    frame_copies = {"obb/a.obb": _file(tmp_path / "frame" / "a.obb", 64),
                    "obb/b.obb": _file(tmp_path / "frame" / "b.obb", 64, seed=9)}
    items = [(same_a, "obb/a.obb"), (changed, "obb/b.obb")]
    # not changed on this PC since the last install: kept without asking the Frame
    frame = HashFrame(frame_copies)
    assert installer.resend_same_size(frame, items, "/i", "/b/lepton-app", time.time() + 60, Reporter()) == set()
    assert installer.resend_same_size(frame, items, "/i", "/b/lepton-app", None, Reporter()) == set()
    assert frame.calls == []
    # newer than the last install (or no record): only the one whose content differs
    for since in (time.time() - 60, 0):
        assert installer.resend_same_size(frame, items, "/i", "/b/lepton-app", since, Reporter()) == {"obb/b.obb"}
    assert frame.calls[-1][1]["files"]["obb/a.obb"] == ["/i/obb/a.obb", "/b/lepton-app/obb/a.obb"]
    # only the newer file is hashed (a ctime can't be set: since is after a's)
    frame.calls.clear()
    since = same_a.stat().st_ctime + 1
    os.utime(changed, (since + 10, since + 10))
    assert installer.resend_same_size(frame, items, "/i", "/b", since, Reporter()) == {"obb/b.obb"}
    assert list(frame.calls[0][1]["files"]) == ["obb/b.obb"]
    # the Frame has no file / no hash to compare: sent
    assert installer.resend_same_size(HashFrame({}), items, "/i", "/b", 0, Reporter()) == {"obb/a.obb", "obb/b.obb"}
    # an older agent without the command: every newer file is sent
    assert installer.resend_same_size(HashFrame(old_agent=True), items, "/i", "/b", 0, Reporter()) == {
        "obb/a.obb", "obb/b.obb"}


def test_last_install_time():
    frame = SimpleNamespace(target=SimpleNamespace(label="Frame"))
    assert installer.last_install_time({"installs": {"Frame": {"time": 12.5}}}, frame) == 12.5
    assert installer.last_install_time({"installs": {"Other": {"time": 12.5}}}, frame) == 0
    assert installer.last_install_time(None, frame) == 0


# ------------------------------------------------------------------------------------------ Quest installs
PKG = "com.x.nomad"


class QuestFrame(HashFrame):
    def __init__(self, existing, copies):
        super().__init__(copies)
        self.existing, self.target = existing, SimpleNamespace(host="10.0.0.5", label="Frame")

    def agent(self, command, timeout=None, **args):
        if command == "sample_hashes":
            return super().agent(command, timeout, **args)
        self.calls.append((command, args))
        if command == "prepare":
            return {"base": "/g", "incoming": "/g/incoming", "existing_obb": self.existing, "same_apk": True,
                    "free_bytes": 1 << 40, "lepton": "/l", "installed": True}
        return {"base": "/g", "appid": 1}


def _quest(tmp_path, monkeypatch, since):
    data = tmp_path / "data"
    _file(data / f"main.1.{PKG}.obb", 64)
    _file(data / "content" / "level.bundle", 32, seed=3)  # changed in the update, same size
    _file(data / "content" / "music.bundle", 16)
    copies = {f"obb/main.1.{PKG}.obb": _file(tmp_path / "frame" / "main", 64),
              "obb/content/level.bundle": _file(tmp_path / "frame" / "level", 32),
              "obb/content/music.bundle": _file(tmp_path / "frame" / "music", 16)}
    apk = tmp_path / "game.apk"
    apk.write_bytes(b"apk")
    sent = []
    monkeypatch.setattr(installer, "upload_files", lambda xfer, items, *a, **k: sent.extend(rel for _, rel, _ in items))
    monkeypatch.setattr(installer, "transfer_link", lambda frame, reporter, need: contextlib.nullcontext(frame))
    monkeypatch.setattr(installer, "_tags", lambda pkg: [])
    monkeypatch.setattr(installer, "configuration_args", lambda entry, recipe: {})
    monkeypatch.setattr(installer, "unpack_obb_images", lambda *a: 0)
    from frameport.core import library

    library.upsert_game(PKG, title="Nomad", apk=str(apk), data_dir=str(data),
                        installs={"Frame": {"time": since}})
    existing = {f"main.1.{PKG}.obb": 64, "content/level.bundle": 32, "content/music.bundle": 16}
    return QuestFrame(existing, copies), sent, data, apk


def test_quest_install_sends_the_changed_file_of_the_same_size(tmp_path, monkeypatch):
    frame, sent, data, apk = _quest(tmp_path, monkeypatch, time.time() - 60)
    installer.install(frame, installer.InstallPlan(PKG, "Nomad", apk, data, Recipe(PKG)), Reporter())
    assert sent == ["obb/content/level.bundle"]
    assert dict((c, a) for c, a in frame.calls)["finalize"]["obb_manifest"]["content/level.bundle"] == 32


def test_quest_install_keeps_files_older_than_the_last_install(tmp_path, monkeypatch):
    frame, sent, data, apk = _quest(tmp_path, monkeypatch, time.time() + 60)
    installer.install(frame, installer.InstallPlan(PKG, "Nomad", apk, data, Recipe(PKG)), Reporter())
    assert sent == [] and "sample_hashes" not in [c for c, _ in frame.calls]


def test_quest_data_update_sends_the_changed_file_of_the_same_size(tmp_path, monkeypatch):
    frame, sent, data, apk = _quest(tmp_path, monkeypatch, time.time() - 60)
    from frameport.core import library

    entry = library.game(PKG)
    local = installer.local_data_manifest(data)
    installer.update_existing(frame, entry, {"sha256": "x"}, SimpleNamespace(data=True), Recipe(PKG), Reporter(),
                              local)
    assert sent == ["obb/content/level.bundle"]


def test_update_check_sees_a_same_size_file_changed_after_the_last_install(tmp_path):
    """Update on Frame doesn't call the game current when a data file kept its size but changed on the PC after the
    last install there (stat only; the installer's sampled hash decides what is sent)."""
    from frameport import pipeline
    from frameport.game_update import plan_update

    data = tmp_path / "data"
    _file(data / f"main.1.{PKG}.obb", 64)
    manifest = installer.local_data_manifest(data)
    entry = {"package": PKG, "data_dir": str(data), "installs": {"Frame": {"time": time.time() + 60}}}
    assert not pipeline._data_newer(entry, manifest, "Frame")  # installed after the file was written
    entry["installs"]["Frame"]["time"] = time.time() - 60
    assert pipeline._data_newer(entry, manifest, "Frame")
    assert not pipeline._data_newer(entry, manifest, "Other Frame")  # no record there: the sizes decide
    assert not pipeline._data_newer({**entry, "data_dir": None}, manifest, "Frame")
    game = {"package": PKG, "data_manifest": manifest}
    dep = {"data_manifest": dict(manifest)}
    assert not plan_update(game, dep).data
    plan = plan_update(game, dep, data_newer=True)
    assert plan.data and "Game data differs" in plan.reasons
    assert not plan_update(game, dep, apk_only=True, data_newer=True).data

"""GitHub #696: FramePort's shortcuts.vdf writer never destroys entries it didn't make (hand-written files with unusual
value types, duplicate indexes), and a library update that keeps failing stops re-running at every Steam start."""
import importlib.util
import json
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

AGENT = Path(__file__).resolve().parents[1] / "agent" / "frameport_agent.py"


def load_agent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("vdf_safety_agent", AGENT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def field(kind, key, payload):
    return bytes([kind]) + key.encode() + b"\0" + payload


def s(key, value):
    return field(1, key, value.encode() + b"\0")


def i32(key, value):
    return field(2, key, struct.pack("<I", value))


def entry(index, *fields):
    return field(0, str(index), b"".join(fields) + b"\x08")


def vdf(*entries):
    return field(0, "shortcuts", b"".join(entries) + b"\x08") + b"\x08"


def hand_written(index=0, name="Hand"):
    """A hand-written entry using every binary type."""
    return entry(index, i32("appid", 0x80001234), s("AppName", name), s("Exe", f'"/home/u/{name}.sh"'),
                 field(3, "Volume", struct.pack("<f", 0.1)), field(3, "NaN", b"\x01\x00\xc0\x7f"),
                 field(4, "Ptr", struct.pack("<I", 7)), field(5, "Wide", "Größe ✓".encode("utf-16-le") + b"\0\0"),
                 field(6, "Color", b"\x11\x22\x33\x44"), field(7, "Big", struct.pack("<Q", 2**64 - 2)),
                 field(10, "Signed", struct.pack("<q", -5)), field(0, "tags", s("0", "Mine") + b"\x08"))


def test_every_binary_type_round_trips(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    data = vdf(hand_written(0), hand_written(1, "Other"))
    root = a.vdf_decode(data)
    assert a.vdf_encode(root) == data
    e = root["shortcuts"]["0"]
    assert e["Wide"] == "Größe ✓" and e["Big"] == 2**64 - 2 and e["Signed"] == -5 and abs(e["Volume"] - 0.1) < 1e-6
    assert e["appid"] & 0xFFFFFFFF == 0x80001234 and e["Color"] == 0x44332211


def test_upsert_keeps_unusual_hand_written_entries_byte_exact(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    path = tmp_path / "shortcuts.vdf"
    hand = [hand_written(n, f"Hand{n}") for n in range(10)]
    path.write_bytes(vdf(*hand))
    exe = f'"{a.ANCHORS}/com.x.y/launch.sh"'
    appid = a.upsert_shortcut(str(path), exe, "X", "/x")
    out = path.read_bytes()
    for e in hand:
        assert e[e.index(b"\0") + 1:] in out  # every hand-written entry, unchanged
    a.upsert_shortcut(str(path), exe, "Renamed", "/x")  # frameport rename
    assert a.remove_shortcut(str(path), exe)
    assert path.read_bytes() == vdf(*hand)
    assert appid & 0x80000000


def test_duplicate_indexes_keep_both_entries(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    path = tmp_path / "shortcuts.vdf"
    path.write_bytes(vdf(hand_written(0, "A"), hand_written(0, "B"), hand_written(1, "C")))
    a.upsert_shortcut(str(path), f'"{a.ANCHORS}/com.x.y/launch.sh"', "X", "/x")
    names = [e.get("AppName") for e in a.vdf_decode(path.read_bytes())["shortcuts"].values()]
    assert names == ["A", "B", "C", "X"]


def test_entry_that_cant_be_reproduced_leaves_the_file_untouched(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    path = tmp_path / "shortcuts.vdf"
    # a foreign entry with twin keys: decoding merges them, so it can't be written back exactly
    twin = entry(0, i32("appid", 5), s("AppName", "A"), s("appname", "B"), s("Exe", '"/a"'))
    data = vdf(twin)
    path.write_bytes(data)
    with pytest.raises(a.AgentError, match="left unchanged"):
        a.upsert_shortcut(str(path), f'"{a.ANCHORS}/com.x.y/launch.sh"', "X", "/x")
    assert path.read_bytes() == data and not list(tmp_path.glob("shortcuts.vdf.backup-*"))
    # an unknown value type: refused before anything is written
    odd = vdf(entry(0, field(11, "x", b"")))
    path.write_bytes(odd)
    with pytest.raises(a.AgentError):
        a.upsert_shortcut(str(path), f'"{a.ANCHORS}/com.x.y/launch.sh"', "X", "/x")
    assert path.read_bytes() == odd
    # truncated file
    path.write_bytes(data[:-6])
    with pytest.raises(a.AgentError):
        a.upsert_shortcut(str(path), f'"{a.ANCHORS}/com.x.y/launch.sh"', "X", "/x")
    assert path.read_bytes() == data[:-6]


def test_frameport_entries_may_still_be_cleaned(monkeypatch, tmp_path):
    """#263: an older agent's twin keys in another FramePort game's entry are merged, not refused."""
    a = load_agent(monkeypatch, tmp_path)
    path = tmp_path / "shortcuts.vdf"
    other = entry(0, i32("appid", 5), s("appname", "Old"), s("AppName", "New"), s("Exe", f'"{a.ANCHORS}/o/launch.sh"'))
    path.write_bytes(vdf(other, hand_written(1)))
    a.upsert_shortcut(str(path), f'"{a.ANCHORS}/com.x.y/launch.sh"', "X", "/x")
    names = [e.get("AppName") for e in a.vdf_decode(path.read_bytes())["shortcuts"].values()]
    assert names == ["New", "Hand", "X"]


def test_failing_library_update_is_dropped_after_bounded_steam_starts(monkeypatch, tmp_path):
    a = load_agent(monkeypatch, tmp_path)
    a._write_json(a.PENDING_FILE, {"packages": ["com.x.y"], "remove": []})
    monkeypatch.setattr(a, "deployment", lambda _: {"title": "X"})
    monkeypatch.setattr(a, "library_users", lambda: ["42"])
    monkeypatch.setattr(a, "shortcuts_lost", lambda *args: ["com.x.y"])
    monkeypatch.setattr(a, "devkit_register", lambda _: (_ for _ in ()).throw(a.AgentError("test")))
    monkeypatch.setattr(a, "run", lambda *x, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    for attempt in range(1, a.PENDING_MAX_ATTEMPTS):
        res = a.cmd_library_pending_verify({})
        assert res["attempts"] == attempt and a.pending_library()["packages"] == ["com.x.y"]
    res = a.cmd_library_pending_verify({})
    assert res["gave_up"]["packages"] == ["com.x.y"] and res["state"] == "failed"
    assert a.pending_library()["packages"] == [] and "attempts" not in json.loads(Path(a.PENDING_FILE).read_text())
    assert json.loads(Path(a.STATUS_FILE).read_text())["gave_up"]

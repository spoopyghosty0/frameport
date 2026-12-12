"""`frameport youtube-8k` / the game menu's "YouTube 8K (experimental)…": the 8K codec bundle and the switch."""
import base64
import hashlib
import io
import json
import zipfile

from frameport import youtube8k as y8
from frameport.ui.menus import MenuState, labels, menu_sections


def test_both_codecs_bundle_and_differ():
    for eight_k in (True, False):
        digest, encoded = y8.bundle(y8.codec_dir(eight_k))
        assert digest == y8.digest(eight_k)
        names = zipfile.ZipFile(io.BytesIO(base64.b64decode(encoded))).namelist()
        manifest = json.loads((y8.codec_dir(eight_k) / "manifest.json").read_text(encoding="utf-8"))
        assert set(names) == {"manifest.json", *manifest["files"]}
    assert y8.digest(True) != y8.digest(False)
    eight_k = json.loads((y8.codec_dir(True) / "manifest.json").read_text(encoding="utf-8"))
    assert eight_k["build"]["experimental"] == "8k" and "video/av01" in eight_k["codecs"]
    normal = json.loads((y8.codec_dir(False) / "manifest.json").read_text(encoding="utf-8"))
    assert eight_k["revision"] == normal["revision"]  # the same revision: the Frame keeps the 8K one (put_codec)


def test_describe_names_the_codec():
    assert y8.describe({"digest": y8.digest(True), "revision": 19}).startswith("the 8K video codec")
    assert y8.describe({"digest": y8.digest(False), "revision": 19}).startswith("FramePort's normal video codec")
    assert y8.describe({}).startswith("no FramePort video codec")


class FakeFrame:
    def __init__(self):
        self.calls, self.codec = [], None

    def agent(self, command, **args):
        self.calls.append(command)
        if command == "install_video_codec":
            self.codec = args["digest"]
            return {"digest": args["digest"]}
        if command == "video_codec_status":
            return {"digest": self.codec, "revision": 19}
        return {}

    def run(self, command):
        self.calls.append(command.split()[0])


class FakeTarget:
    def __init__(self):
        self.frame = FakeFrame()


class Reporter:
    def stage(self, text):
        pass


def test_switch_sets_the_patch_installs_and_puts_the_codec(monkeypatch):
    from frameport import pipeline
    from frameport.core import library

    saved, installs = {}, []
    entry = {"recipe": {"package": y8.YOUTUBE, "patches": {"frame.impress_view_display_size": {}}, "reasons": {}}}
    monkeypatch.setattr(library, "game", lambda pkg: entry if pkg == y8.YOUTUBE else None)
    monkeypatch.setattr(pipeline, "set_recipe", lambda pkg, r: saved.update(patches=dict(r.patches)))
    monkeypatch.setattr(pipeline, "install_game", lambda pkg, target, rep: installs.append(pkg))
    target = FakeTarget()

    assert y8.switch(True, target, Reporter()).startswith("the 8K video codec")
    assert "frame.youtube_8k_list" in saved["patches"] and "frame.impress_view_display_size" in saved["patches"]
    assert installs == [y8.YOUTUBE] and target.frame.codec == y8.digest(True)
    assert target.frame.calls[0] == "stop"  # YouTube closed first

    entry["recipe"]["patches"]["frame.youtube_8k_list"] = {}
    assert y8.switch(False, target, Reporter()).startswith("FramePort's normal video codec")
    assert "frame.youtube_8k_list" not in saved["patches"]

    installs.clear()
    y8.switch(True, target, Reporter(), codec_only=True)
    assert installs == [] and target.frame.codec == y8.digest(True)


def test_menu_item_only_for_youtube_on_a_connected_frame():
    state = MenuState(on_frame=True, connected=True)
    youtube = labels(menu_sections({"package": y8.YOUTUBE}, state, lambda k: k))
    other = labels(menu_sections({"package": "com.example.game"}, state, lambda k: k))
    offline = labels(menu_sections({"package": y8.YOUTUBE}, MenuState(on_frame=True), lambda k: k))
    assert "YouTube 8K (experimental)…" in youtube
    assert "YouTube 8K (experimental)…" not in other and "YouTube 8K (experimental)…" not in offline


def test_sums_list_the_8k_codec():
    from frameport.core.paths import artifacts_dir

    sums = (artifacts_dir() / "SHA256SUMS").read_text(encoding="utf-8")
    for f in sorted((artifacts_dir() / "hevc-8k-experimental").iterdir()):
        assert f"{hashlib.sha256(f.read_bytes()).hexdigest()}  ./hevc-8k-experimental/{f.name}" in sums

"""Smash Hit VR Remastered's community patch on the 32-bit bridge (frame.smashhit_remastered): the patch's VrApi
wrapper kept as guest code, the bridge's per-game settings, the Frame's field of view in the Quest 3 engine."""
import zipfile
from types import SimpleNamespace

from test_a32_bridge import _manifest, _ovrport, _prebuilt

from frameport.apk.workspace import ApkWorkspace
from frameport.core.events import Reporter
from frameport.patches import base
from frameport.patches.base import ApkContext
from frameport.patches.frame import a32_bridge
from frameport.patches.frame import smashhit_remastered as sh
from frameport.validate.triage import triage

WRAPPER = b"\x7fELF-wrapper32\0libvrapi_real.so\0vrapi_SubmitFrame2\0"
REAL_LOADER = b"\x7fELF-loader32\0VrApi Loader Version: %s\0"


def _engine(h=0.9325, v=0.8655) -> bytes:
    """A stand-in Quest 3 engine: the two movw/movt pairs at their v0.16 offsets."""
    data = bytearray(b"\x7fELF" + b"\0" * (sh.FOV[1][0] + 16))
    data[sh.FOV[0][0]:sh.FOV[0][0] + 8] = sh._movw_movt(h)
    data[sh.FOV[1][0]:sh.FOV[1][0] + 8] = sh._movw_movt(v)
    return bytes(data)


def _apk(tmp_path, engine=None):
    p = tmp_path / "smashhit.apk"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("AndroidManifest.xml", _manifest())
        z.writestr("classes.dex", b"dex\n035\0")
        z.writestr("lib/armeabi-v7a/libentry.so", b"\x7fELF-entry32")
        z.writestr("lib/armeabi-v7a/libsmashhit_q3.so", engine or _engine())
        z.writestr("lib/armeabi-v7a/libvrapi.so", WRAPPER)
        z.writestr("lib/armeabi-v7a/libvrapi_real.so", REAL_LOADER)
    return p


def _analysis():
    return SimpleNamespace(package=sh.PACKAGE, libs=["libentry.so", "libsmashhit_q3.so", "libvrapi.so",
                                                     "libvrapi_real.so"], only_32bit=True)


def _converted(tmp_path, engine=None):
    ws = ApkWorkspace(_apk(tmp_path, engine))
    a32_bridge.convert(ws, _prebuilt, _ovrport)
    ctx = ApkContext(ws, _analysis(), {}, Reporter(), {"frame.a32_bridge": {}, sh.SmashHitRemastered.id: {}})
    return ws, ctx


def test_projection_constants():
    """The two movw/movt pairs decode to the Quest 3 values and are rewritten to the Frame's."""
    quest3 = _engine()
    assert abs(sh._movw_movt_value(quest3[0x1E4860:0x1E4868]) - 0.9325) < 1e-4
    fixed = sh.frame_fov(quest3, check_hash=False)
    assert fixed and len(fixed) == len(quest3)
    assert abs(sh._movw_movt_value(fixed[0x1E4860:0x1E4868]) - 0.695) < 1e-4
    assert abs(sh._movw_movt_value(fixed[0x1E4870:0x1E4878]) - 0.691) < 1e-4
    assert sh.frame_fov(fixed, check_hash=False) is None  # already the Frame's: not the expected Quest 3 values
    assert sh.frame_fov(_engine(0.9474, 0.9072), check_hash=False) is None  # the Pro engine's
    assert sh.frame_fov(quest3) is None  # not v0.16's engine file (SHA-256)


def test_the_wrapper_runs_and_the_game_gets_its_settings(tmp_path):
    ws, ctx = _converted(tmp_path)
    try:
        assert ws.has("lib/arm64-v8a/libvrapi_real.a32.so")  # the plain conversion runs Oculus' loader as guest code
        assert sh.SmashHitRemastered().apply(ctx)
        assert ws.read("lib/arm64-v8a/libvrapi.a32.so") == WRAPPER
        assert not ws.has("lib/arm64-v8a/libvrapi_real.a32.so") and not ws.has("lib/arm64-v8a/libvrapi_real.so")
        assert ws.read("lib/arm64-v8a/libfp_a32_props.so") == sh.GAME_SETTINGS
        assert ws.read("lib/arm64-v8a/libvrapi.so").startswith(b"\x7fELF\x02")  # Java's placeholder stays
        # a stand-in engine isn't v0.16's file: it keeps the Quest 3 values, and the build says so
        assert ws.read("lib/arm64-v8a/libsmashhit_q3.a32.so") == _engine()
        assert any("isn't v0.16's" in detail for _, _, detail in ctx.checks)
        out = ws.write(tmp_path / "out.apk")
    finally:
        ws.close()
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
    assert "lib/arm64-v8a/libvrapi.a32.so" in names and "lib/arm64-v8a/libvrapi_real.a32.so" not in names


def test_v016_engine_gets_the_frame_fov(tmp_path, monkeypatch):
    engine = _engine()
    monkeypatch.setattr(sh, "ENGINE_SHA256", __import__("hashlib").sha256(engine).hexdigest())
    ws, ctx = _converted(tmp_path, engine)
    try:
        assert sh.SmashHitRemastered().apply(ctx)
        fixed = ws.read("lib/arm64-v8a/libsmashhit_q3.a32.so")
        assert abs(sh._movw_movt_value(fixed[0x1E4870:0x1E4878]) - 0.691) < 1e-4
        assert not ctx.checks
    finally:
        ws.close()


def test_other_libvrapi_is_left_alone(tmp_path):
    """Oculus' own loader as libvrapi.so (a stock game): nothing changes."""
    p = tmp_path / "stock.apk"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("AndroidManifest.xml", _manifest())
        z.writestr("lib/armeabi-v7a/libmain.so", b"\x7fELF-main32")
        z.writestr("lib/armeabi-v7a/libvrapi.so", REAL_LOADER)
        z.writestr("lib/armeabi-v7a/libvrapi_real.so", REAL_LOADER)
    ws = ApkWorkspace(p)
    try:
        a32_bridge.convert(ws, _prebuilt, _ovrport)
        ctx = ApkContext(ws, _analysis(), {}, Reporter(), {})
        assert not sh.SmashHitRemastered().apply(ctx)
        assert not ws.has("lib/arm64-v8a/libfp_a32_props.so") and not ws.has("lib/arm64-v8a/libvrapi.a32.so")
    finally:
        ws.close()


def test_only_the_community_patch():
    patch = base.get(sh.SmashHitRemastered.id)
    assert base.works_on_a32(patch)
    assert patch.applies(_analysis())
    assert not patch.applies(SimpleNamespace(package=sh.PACKAGE, libs=["libvrapi.so"], only_32bit=True))  # the original
    assert not patch.applies(SimpleNamespace(package="com.example.other", libs=["libvrapi_real.so"], only_32bit=True))


def test_triage_suggests_the_patch():
    log = ("12-05 14:24:31.100  1292  1292 I SHPRO   : WARNING: could not access VrApi shim state; using "
           "ro.product.model for render profile\n")
    r = triage(log, "RUNNING", sh.PACKAGE)
    finding = next(f for f in r.findings if f.id == "smashhit-remastered-wrapper")
    assert sh.SmashHitRemastered.id in finding.suggest

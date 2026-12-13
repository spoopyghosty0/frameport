"""gl_gamma_space (GL shim): games that render in gamma colour space get their colours converted to sRGB a second
time on the Frame, which takes only sRGB eye images (PLAY'A VR: washed out, grey instead of black)."""
from frameport.core.models import Analysis
from frameport.patches import base
from frameport.validate.triage import triage

PKG = "com.swearl.playa"
REFUSED = ("10-28 19:43:41.257  1211  1239 I FrameBridge: xrCreateSwapchain 1728x1728 format=32856 samples=1 array=2 "
           "faces=1 usage=0x21 flags=0x0 mips=1 next=0 result=-26 handle=0x0\n"
           "10-28 19:43:41.271  1211  1239 I FrameBridge:   retry format=35907 result=0\n")
FIXED = ("10-28 20:43:56.646  1211  1239 I GLShim  : GL shim per-game fixes: gl_int_attribs=0 "
         "gl_highp_markers=(none) gl_gamma_space=1\n")


def test_setting_registered_for_gles_games():
    base.load_all()
    p = base.get("adapter.gl_gamma_space")
    assert p.key == "gl_gamma_space" and p.default == 0


def test_linear_eye_images_refused_suggests_gamma_space():
    r = triage(REFUSED, "RUNNING", PKG)
    found = [f for f in r.findings if f.id == "gles-gamma-space"]
    assert [f.suggest for f in found] == [["adapter.gl_gamma_space"]]
    assert not [f for f in r.findings if f.id == "swapchain-format"]  # the fallback worked: no format error


def test_no_suggestion_once_the_shim_applies_it():
    r = triage(REFUSED + FIXED, "RUNNING", PKG)
    assert not [f for f in r.findings if f.id == "gles-gamma-space"]


def _analysis(**kw):
    d = dict(package=PKG, version="3.1.10", label="PLAY'A VR", abis=["arm64-v8a"], engine="Unity", xr="OpenXR",
             graphics="GLES or unknown (no Vulkan declaration)", direct_vrapi=False,
             libs=["libunity.so", "libOVRPlugin.so", "libopenxr_loader.so"], launcher_activity=None,
             has_info_category=False, meta_permissions=[], uses_glad_gl=False, unity_msaa_levels=0,
             oculus_os_classes=False, is_overport_output=False, debuggable=False, extra={"unity_color_space": 0})
    d.update(kw)
    return Analysis(**d)


def test_offered_for_unity_gamma_gles_games():
    base.load_all()
    p = base.get("adapter.gl_gamma_space")
    s = p.detect(_analysis())
    assert s is not None and s.recommended is False and s.params == {"value": 1}
    assert p.detect(_analysis(extra={"unity_color_space": 1})) is None  # Linear
    assert p.detect(_analysis(extra={})) is None  # older analysis: not known
    assert p.detect(_analysis(graphics="Vulkan (declared in manifest)")) is None
    assert p.detect(_analysis(engine="Unreal")) is None


def test_colour_space_read_from_player_settings(monkeypatch):
    import sys
    import types

    from frameport.patches.frame import unity_no_msaa

    class Obj:
        def __init__(self, name, tree):
            self.type = types.SimpleNamespace(name=name)
            self._tree = tree

        def read_typetree(self):
            return self._tree

    objs = [Obj("QualitySettings", {}), Obj("PlayerSettings", {"m_ActiveColorSpace": 0})]
    monkeypatch.setitem(sys.modules, "UnityPy", types.SimpleNamespace(load=lambda b: types.SimpleNamespace(
        objects=objs)))
    assert unity_no_msaa.color_space(b"") == 0
    objs[1] = Obj("PlayerSettings", {"m_ActiveColorSpace": 1})
    assert unity_no_msaa.color_space(b"") == 1
    objs.pop()
    assert unity_no_msaa.color_space(b"") is None


def test_gl_shim_gamma_space_against_a_stand_in_gl(tmp_path):
    """glshim.c built for the host: GL_FRAMEBUFFER_SRGB_EXT goes off at eglMakeCurrent and glBindFramebuffer, the
    game's glEnable of it is dropped, only in contexts with GL_EXT_sRGB_write_control (read once per context), and
    never leaves GL_INVALID_ENUM pending. With the setting off, nothing changes."""
    import os
    import subprocess

    from test_blazerush import FIXTURES, ROOT, _cc, _khronos_headers

    cc = _cc()
    inc = _khronos_headers(tmp_path / "include")
    src, out = FIXTURES / "src", tmp_path / "lib"
    out.mkdir()
    warn = ["-Wall", "-Wextra", "-Werror"]
    subprocess.run([cc, "-std=gnu11", *warn, "-shared", "-fPIC", "-fvisibility=hidden", "-I", str(inc),
                    str(src / "glshim_fake_gles.c"), "-Wl,-soname,libglshim_fake.so", "-ldl",
                    "-o", str(out / "libglshim_fake.so")], check=True)
    subprocess.run([cc, "-std=gnu11", *warn, "-Wno-unused-function", "-Wno-unused-variable",
                    "-Wno-unused-but-set-variable", "-Wno-incompatible-pointer-types", "-shared", "-fPIC",
                    "-fvisibility=hidden", "-DEGL_NO_X11", '-DGLSHIM_GLES_LIB="libglshim_fake.so"',
                    '-DGLSHIM_EGL_LIB="libglshim_fake.so"', "-I", str(src / "host_include"), "-I", str(inc),
                    str(ROOT / "native/glshim/glshim.c"), "-Wl,--no-as-needed", "-L", str(out), "-lglshim_fake",
                    "-Wl,--as-needed", "-Wl,-rpath,$ORIGIN", "-ldl", "-lpthread",
                    "-o", str(out / "libglshim_host.so")], check=True)
    subprocess.run([cc, "-std=gnu11", *warn, "-I", str(inc), str(src / "glshim_gamma_host_test.c"), "-ldl",
                    "-o", str(out / "glshim_gamma_host_test")], check=True)
    conf = tmp_path / "settings.conf"
    conf.write_text("gl_hide_msrtt=0\ngl_gamma_space=1\n")
    env = {k: v for k, v in os.environ.items() if k != "FRAMEBRIDGE_CONFIG"}
    cmd = [str(out / "glshim_gamma_host_test"), str(out / "libglshim_host.so"), str(out / "libglshim_fake.so")]
    run = subprocess.run([*cmd, "on"], capture_output=True, text=True, env={**env, "FRAMEBRIDGE_CONFIG": str(conf)})
    assert run.returncode == 0, run.stdout + run.stderr
    assert "gl_gamma_space=1" in run.stderr and "no sRGB write conversion" in run.stderr
    assert "has no GL_EXT_sRGB_write_control" in run.stderr
    run = subprocess.run([*cmd, "off"], capture_output=True, text=True, env=env)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "sRGB" not in run.stderr

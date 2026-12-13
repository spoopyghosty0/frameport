"""FrameBridge fixes from the 2026-12-12 triage: srgb_twin_linear (#603), color_fade_drop (#686), GLES
alpha_blend_emul (#710), cube stand-in diagnostics and projection order (#747), fdm views of symmetric-projection
games (#520)."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from frameport.patches import base
from frameport.patches.settings import UI, adapter_settings

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "native/adapter"
SRC = (ADAPTER / "frame_adapter.c").read_text()
CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
INC = next(iter(sorted((ROOT / "native/.cache").glob("openxr-*"))), None)


def _needs_cc():
    if not CC or os.name == "nt":
        pytest.skip("needs a POSIX host C compiler")


def _run_c(tmp_path, source, *flags):
    src = tmp_path / "test.c"
    src.write_text(source)
    binary = tmp_path / "test"
    built = subprocess.run([CC, "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function", "-I",
                            str(ADAPTER), *flags, str(src), "-o", str(binary), "-lm", "-lpthread"],
                           capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    run = subprocess.run([str(binary)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    return run


def _body(marker):
    return SRC.split(marker, 1)[1].split("\n}\n", 1)[0]


# ---------------------------------------------------------------- srgb_twin_linear (#603)
FAKE_GL = r"""
int srgb_write = 1, enables, disables;
const char *extensions = "GL_EXT_foo GL_EXT_sRGB_write_control GL_EXT_bar";
void glEnable(unsigned cap) { if (cap == 0x8DB9) srgb_write = 1, ++enables; }
void glDisable(unsigned cap) { if (cap == 0x8DB9) srgb_write = 0, ++disables; }
unsigned char glIsEnabled(unsigned cap) { return cap == 0x8DB9 ? (unsigned char)srgb_write : 0; }
const unsigned char *glGetString(unsigned name) { return name == 0x1F03 ? (const unsigned char *)extensions : 0; }
"""
FAKE_EGL = r"""
void *current = (void *)0x1234;
void *eglGetCurrentContext(void) { return current; }
"""
SRGB_HARNESS = r"""
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#define LOG(...) (fprintf(stderr, __VA_ARGS__), fputc('\n', stderr))
static int srgb_twin_linear = 1, gles_session = 1;
#include "srgb_twin.c"
extern int srgb_write, enables, disables;
extern void *current;
#define CHECK(c) do { if (!(c)) { fprintf(stderr, "FAILED line %d: %s\n", __LINE__, #c); return 1; } } while (0)
static void call(void) { srgb_twin_enter(); srgb_twin_leave(); }
int main(void) {
    srgb_session_context = (void *)0x1234;
    call();                                   // no twin yet: nothing changes
    CHECK(srgb_write == 1 && disables == 0);
    srgb_note_swapchain(0x8058, 0x8C43);      // GL_RGBA8 created as GL_SRGB8_ALPHA8
    srgb_twin_enter();
    CHECK(srgb_write == 1);                   // FrameBridge's / the runtime's work: GL's default
    srgb_twin_enter();                        // nested (xrEndFrame -> xrEndFrame)
    srgb_twin_leave();
    CHECK(srgb_write == 1);
    srgb_twin_leave();
    CHECK(srgb_write == 0);                   // back to the game: off
    { int s __attribute__((cleanup(srgb_twin_scope_end))) = srgb_twin_enter_scope(); (void)s; CHECK(srgb_write == 1); }
    CHECK(srgb_write == 0);
    current = (void *)0x9999;                 // another context (a loading thread's): never touched
    srgb_twin_enter(); srgb_twin_leave();
    CHECK(srgb_write == 0 && disables == 2);
    current = (void *)0x1234;
    srgb_write = 1;                           // the game turned it on itself: stand down, leave it on
    srgb_twin_enter(); srgb_twin_leave();
    CHECK(srgb_write == 1 && srgbt.stood_down);
    srgb_twin_enter(); srgb_twin_leave();
    CHECK(srgb_write == 1);
    puts("ok");
    return 0;
}
"""


def _fake_gl(tmp_path, extensions=None):
    lib = tmp_path / "lib"
    lib.mkdir()
    gl = FAKE_GL if extensions is None else FAKE_GL.replace("GL_EXT_foo GL_EXT_sRGB_write_control GL_EXT_bar",
                                                           extensions)
    for name, src in (("libGLESv3.so", gl), ("libEGL.so", FAKE_EGL)):
        (tmp_path / f"{name}.c").write_text(src)
        subprocess.run([CC, "-shared", "-fPIC", f"-Wl,-soname,{name}", str(tmp_path / f"{name}.c"), "-o",
                        str(lib / name)], check=True)
    return ("-L", str(lib), f"-Wl,-rpath,{lib}", "-Wl,--no-as-needed", "-l:libGLESv3.so", "-l:libEGL.so", "-ldl")


def test_srgb_twin_turns_srgb_write_off_only_for_the_game(tmp_path):
    _needs_cc()
    out = _run_c(tmp_path, SRGB_HARNESS, *_fake_gl(tmp_path))
    assert out.stdout.strip() == "ok", out.stderr
    assert "sRGB write off in the game's GL context" in out.stderr
    assert "the game turns sRGB write on itself" in out.stderr


def test_srgb_twin_stands_down_without_the_extension_or_with_srgb_swapchains(tmp_path):
    _needs_cc()
    source = SRGB_HARNESS.split("int main(void) {", 1)[0] + r"""
int main(void) {
    srgb_session_context = (void *)0x1234;
    srgb_note_swapchain(0x8058, 0x8C43);
    srgb_twin_enter(); srgb_twin_leave();
    CHECK(srgb_write == 1 && disables == 0 && srgbt.stood_down);
    puts("ok");
    return 0;
}
"""
    out = _run_c(tmp_path, source, *_fake_gl(tmp_path, extensions="GL_EXT_foo"))
    assert "lacks GL_EXT_sRGB_write_control" in out.stderr
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    source = source.replace("srgb_note_swapchain(0x8058, 0x8C43);",
                            "srgb_note_swapchain(0x8058, 0x8C43); srgb_note_swapchain(0x8C43, 0x8C43);")
    out = _run_c(mixed, source, *_fake_gl(mixed))
    assert "uses sRGB swapchains as well" in out.stderr


def test_srgb_twin_linear_is_an_opt_in_gles_setting():
    base.load_all()
    p = base.REGISTRY["adapter.srgb_twin_linear"]
    assert p.default == 0  # changes GL state in the game's context: opt-in, per game
    assert adapter_settings({"adapter.srgb_twin_linear": {"value": 1}})["srgb_twin_linear"] == 1
    assert UI["srgb_twin_linear"]["control"] == ("switch",)
    assert 'sscanf(line, "srgb_twin_linear=%f"' in SRC
    # every runtime call FrameBridge guards (and xrEndFrame's own GL work) runs with sRGB write back on
    gl_state = (ADAPTER / "gl_state.c").read_text()
    assert "GLS_AROUND_ENTER()" in gl_state and "GLS_AROUND_LEAVE()" in gl_state
    assert SRC.index("#define GLS_AROUND_ENTER() srgb_twin_enter()") < SRC.index('#include "gl_state.c"')
    assert "__attribute__((cleanup(srgb_twin_scope_end))) = srgb_twin_enter_scope();" in _body(
        "XRAPI_ATTR XrResult XRAPI_CALL xrEndFrame(")
    assert SRC.count("srgb_note_swapchain(info->format, fixed.format);") == 2  # both xrCreateSwapchain paths


# ---------------------------------------------------------------- color_fade_drop (#686)
LAYER_RULES_TEST = r"""
#include <assert.h>
#include <math.h>
#include <stdint.h>
#include "layer_rules.h"
int main(void) {
    const float one[4] = {1, 1, 1, 1}, zero[4] = {0, 0, 0, 0}, half[4] = {.5f, .5f, .5f, .5f};
    const float alpha0[4] = {1, 1, 1, 0}, nan4[4] = {NAN, NAN, NAN, NAN}, lift[4] = {0, 0, 0, .2f};
    assert(!lr_faded_out(0x7, one, zero));          // shown
    assert(lr_faded_out(0x7, alpha0, zero));        // Arken Age: unpremultiplied, alpha scale 0
    assert(lr_faded_out(0x3, zero, zero));          // premultiplied: every channel 0
    assert(!lr_faded_out(0x3, alpha0, zero));       // premultiplied with colour left: adds light, still visible
    assert(!lr_faded_out(0x7, half, zero));         // half faded: shown
    assert(!lr_faded_out(0x7, alpha0, lift));       // a bias keeps it visible
    assert(!lr_faded_out(0x0, zero, zero));         // opaque layer (no source alpha): black, not hidden
    assert(!lr_faded_out(0x7, nan4, zero));         // garbage: shown
    return 0;
}
"""


def test_faded_out_layers_follow_the_colour_scale(tmp_path):
    _needs_cc()
    _run_c(tmp_path, LAYER_RULES_TEST)


def test_color_fade_drop_is_a_default_on_setting_wired_before_the_runtime():
    base.load_all()
    assert base.REGISTRY["adapter.color_fade_drop"].default == 1
    assert adapter_settings({"adapter.color_fade_drop": {"value": 0}})["color_fade_drop"] == 0
    assert UI["color_fade_drop"]["control"] == ("switch",)
    assert 'sscanf(line, "color_fade_drop=%f"' in SRC and "static int color_fade_drop = 1;" in SRC
    end = _body("XRAPI_ATTR XrResult XRAPI_CALL xrEndFrame(")
    assert "color_fade_drop && layer_faded_out(layer)" in end
    rule = _body("static int layer_faded_out(")
    assert "XR_TYPE_COMPOSITION_LAYER_COLOR_SCALE_BIAS_KHR" in rule and "lr_faded_out(" in rule
    assert "XR_TYPE_COMPOSITION_LAYER_PROJECTION" not in rule  # the eye layers are never left out


# ---------------------------------------------------------------- GLES alpha_blend_emul (#710)
def test_alpha_blend_emul_has_a_gles_path():
    gl = (ADAPTER / "alpha_blend_gl.c").read_text()
    vk = (ADAPTER / "alpha_blend_vk.c").read_text()
    assert "if (!vk.device) return abgl_invert_view(sub);" in vk
    assert "alpha_blend_emul && passthrough_emul && gles_session" in gl  # same conditions as Vulkan + GLES
    assert "BlendFuncSeparate(GL_ZERO, GL_ONE, GL_ONE_MINUS_DST_ALPHA, GL_ZERO)" in gl  # a' = 1 - a, colour kept
    assert "ColorMask(GL_FALSE, GL_FALSE, GL_FALSE, GL_TRUE)" in gl
    assert 'dlopen("libGLESv3.so", RTLD_NOW | RTLD_NOLOAD)' in gl and "RTLD_DEFAULT" not in gl.split("//")[0]
    for restored in ("abgl.UseProgram((GLuint)program)", "abgl.BindVertexArray((GLuint)vao)",
                     "abgl.BindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)draw_fb)", "abgl.ColorMask(mask[0]"):
        assert restored in gl, restored
    assert SRC.index('#include "alpha_blend_gl.c"') < SRC.index('#include "alpha_blend_vk.c"')
    assert SRC.count("abgl_on_create(*swapchain, &fixed);") == 2
    for hook in ("abgl_on_enumerate(swapchain,", "abgl_on_acquire(swapchain, *index);", "abgl_on_destroy(swapchain);"):
        assert hook in SRC, hook


# ---------------------------------------------------------------- cube stand-ins (#747)
def test_cube_quads_keep_cubes_under_later_projections_only():
    cube = (ADAPTER / "cube_standin.c").read_text()
    quads = cube.split("static int cube_layer_quads(", 1)[1].split("\n}\n", 1)[0]
    assert "skipping a cube under a projection layer" in quads
    assert "skipping cube with projection" not in cube  # a background cube before the eye layers stays
    assert "return -1;" in quads  # the right eye of a LEFT/RIGHT pair: left out, the left one shown to both
    assert "static void cube_diag(" in cube and "glReadPixels" in cube
    end = _body("XRAPI_ATTR XrResult XRAPI_CALL xrEndFrame(")
    assert "cube_diag(info, i);" in end and "cube_result < 0" in end


# ---------------------------------------------------------------- fdm views of symmetric projection (#520)
FDM_HARNESS = r"""
#include <math.h>
#include <stdio.h>
#include <string.h>
#include <openxr/openxr.h>
#define LOG(...) (fprintf(stderr, __VA_ARGS__), fputc('\n', stderr))
static struct { void *device; } vk;
static unsigned fdm_bin_w, fdm_bin_h;
static int swapchain_size(XrSwapchain s, uint32_t *w, uint32_t *h) { (void)s; *w = 2784; *h = 2768; return 1; }
#include "fdm_views.c"
void fp_fdm_set_views(const fdm_view_info *views, uint32_t count) { (void)views; (void)count; }
#define CHECK(c) do { if (!(c)) { fprintf(stderr, "FAILED line %d: %s\n", __LINE__, #c); return 1; } } while (0)
int main(void) {
    XrCompositionLayerProjectionView pv = {0};
    pv.subImage.imageRect.extent.width = 2784, pv.subImage.imageRect.extent.height = 2768;
    pv.fov = (XrFovf){-1.03f, 1.03f, 0.95f, -0.95f};   // Demeo: Unity's symmetric projection
    fdm_view_info o;
    int rebased;
    CHECK(fdm_view_of(&pv, 0, 0, &o, &rebased) && !rebased && o.x == 0 && o.w == 2784);  // runtime FOV unknown
    XrView eyes[2] = {{.fov = {-1.03f, 0.88f, 0.95f, -0.95f}}, {.fov = {-0.88f, 1.03f, 0.95f, -0.95f}}};
    fdm_note_located(2, eyes);
    CHECK(fdm_view_of(&pv, 0, 0, &o, &rebased) && rebased);
    CHECK(o.x == 0 && o.w > 2380 && o.w < 2440 && o.y == 0 && o.h == 2768);  // the left eye: its outer part
    // Valve's gaze straight ahead in the eye's FOV (+184 of a 2448 render area) lands on the image's centre
    float dx = (float)o.x + (float)o.w / 2.0f + 184.0f * (float)o.w / 2448.0f;
    CHECK(fabsf(dx - 1392.0f) < 16.0f);
    CHECK(fabsf(o.cx - 1392.0f) < 1.0f);  // Fixed: the straight-ahead direction, unchanged
    CHECK(fdm_view_of(&pv, 1, 0, &o, &rebased) && rebased && o.x > 340 && o.x + o.w == 2784);  // the right eye
    pv.fov = eyes[0].fov;  // a game rendering the eye's own FOV: the rect, as before
    CHECK(fdm_view_of(&pv, 0, 0, &o, &rebased) && !rebased && o.x == 0 && o.w == 2784);
    puts("ok");
    return 0;
}
"""


def test_fdm_views_rebase_the_gaze_for_games_rendering_another_fov(tmp_path):
    _needs_cc()
    if INC is None:
        pytest.skip("needs the cached OpenXR headers (native/build.py)")
    out = _run_c(tmp_path, FDM_HARNESS, "-I", str(INC))
    assert out.stdout.strip() == "ok"
    assert "fdm_note_located(" in _body("XRAPI_ATTR XrResult XRAPI_CALL xrLocateViews(")

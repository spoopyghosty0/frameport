"""GL shim: Mesa has no textureLod(samplerExternalOES, ...) (GLES drivers on Quest accept it), so the shader failed to
compile and the game crashed (Realms of Flow, Unreal: SIGSEGV in FOpenGLDynamicRHI::BindPendingShaderState)."""
import os
import subprocess

from test_blazerush import FIXTURES, ROOT, _cc, _khronos_headers

from frameport.patches.frame import artifact


def test_external_texture_lod_against_a_stand_in_gl(tmp_path):
    """glshim.c built for the host: textureLod on samplerExternalOES uniforms becomes texture (nested arguments,
    arrays, several strings), for the direct glShaderSource import and the eglGetProcAddress one; textureLod on
    other samplers and all other shaders are left as they are."""
    cc = _cc()
    inc = _khronos_headers(tmp_path / "include")
    src, out = FIXTURES / "src", tmp_path / "lib"
    out.mkdir()
    warn = ["-Wall", "-Wextra", "-Werror", "-DUSE_OZONE"]  # (the NDK's EGL headers on a host without X11)
    subprocess.run([cc, "-std=gnu11", *warn, "-shared", "-fPIC", "-fvisibility=hidden", "-I", str(inc),
                    str(src / "glshim_fake_gles.c"), "-Wl,-soname,libglshim_fake.so", "-ldl",
                    "-o", str(out / "libglshim_fake.so")], check=True)
    subprocess.run([cc, "-std=gnu11", *warn, "-Wno-unused-function", "-Wno-unused-variable",
                    "-Wno-unused-but-set-variable", "-Wno-incompatible-pointer-types", "-shared", "-fPIC",
                    "-fvisibility=hidden", '-DGLSHIM_GLES_LIB="libglshim_fake.so"',
                    '-DGLSHIM_EGL_LIB="libglshim_fake.so"', "-I", str(src / "host_include"), "-I", str(inc),
                    str(ROOT / "native/glshim/glshim.c"), "-Wl,--no-as-needed", "-L", str(out), "-lglshim_fake",
                    "-Wl,--as-needed", "-Wl,-rpath,$ORIGIN", "-ldl", "-lpthread",
                    "-o", str(out / "libglshim_host.so")], check=True)
    subprocess.run([cc, "-std=gnu11", *warn, "-I", str(inc), str(src / "glshim_external_host_test.c"), "-ldl",
                    "-o", str(out / "glshim_external_host_test")], check=True)
    env = {k: v for k, v in os.environ.items() if k != "FRAMEBRIDGE_CONFIG"}  # no setting needed
    run = subprocess.run([str(out / "glshim_external_host_test"), str(out / "libglshim_host.so"),
                          str(out / "libglshim_fake.so")], capture_output=True, text=True, env=env)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "GLShim: external textures: shader 5: 8 textureLod -> texture" in run.stderr
    assert "external textures: shader 6" not in run.stderr


def test_artifact_carries_the_external_texture_fix():
    assert b"external textures: shader %u" in artifact("arm64-v8a", "libglshim.so")

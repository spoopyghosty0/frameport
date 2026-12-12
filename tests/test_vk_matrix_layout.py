"""Vulkan shim (GitHub #349, johnny9): MatrixStride/RowMajor/ColMajor decorations on non-matrix struct members are
removed from every SPIR-V module (Turnip refused Transformers Beyond Reality's spiregg shaders); matrices keep theirs
and valid modules pass through unchanged."""
import os
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ROW_MAJOR, COL_MAJOR, OFFSET, MATRIX_STRIDE = 4, 5, 35, 7


def _op(code, *words):
    return [(len(words) + 1) << 16 | code, *words]


def _module(bad: bool) -> bytes:
    """A compute shader with a uniform block {mat4 m; vec4 v; float a[2]}; `bad` adds spiregg's layout decorations on
    the vector and the float array."""
    main, arr, s, u, void, fn, f32, v4, m4, u32, c2, ptr, label = range(1, 14)
    deco = [*_op(72, s, 0, OFFSET, 0), *_op(72, s, 0, COL_MAJOR), *_op(72, s, 0, MATRIX_STRIDE, 16),
            *_op(72, s, 1, OFFSET, 64)]
    if bad:
        deco += [*_op(72, s, 1, COL_MAJOR), *_op(72, s, 1, MATRIX_STRIDE, 16)]
    deco += _op(72, s, 2, OFFSET, 80)
    if bad:
        deco += _op(72, s, 2, ROW_MAJOR)
    name = struct.unpack("<2I", b"main\0\0\0\0")
    words = [0x07230203, 0x00010000, 0x000E0000, 14, 0,
             *_op(17, 1), *_op(14, 0, 1), *_op(15, 5, main, *name), *_op(16, main, 17, 1, 1, 1),
             *_op(71, arr, 6, 16), *deco, *_op(71, s, 2), *_op(71, u, 34, 0), *_op(71, u, 33, 0),
             *_op(19, void), *_op(33, fn, void), *_op(22, f32, 32), *_op(23, v4, f32, 4), *_op(24, m4, v4, 4),
             *_op(21, u32, 32, 0), *_op(43, u32, c2, 2), *_op(28, arr, f32, c2), *_op(30, s, m4, v4, arr),
             *_op(32, ptr, 2, s), *_op(59, ptr, u, 2), *_op(54, void, main, 0, fn), *_op(248, label), *_op(253),
             *_op(56)]
    return struct.pack(f"<{len(words)}I", *words)


@pytest.fixture(scope="module")
def strip(tmp_path_factory):
    cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not cc or os.name == "nt":
        pytest.skip("needs a POSIX host C compiler")
    exe = tmp_path_factory.mktemp("matrix-layout") / "matrix-layout-test"
    subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT / "native/vkshim"),
                    str(ROOT / "tests/fixtures/src/matrix_layout_test.c"), "-o", str(exe)], check=True)

    def run(data: bytes) -> tuple[bytes, int]:
        p = subprocess.run([str(exe)], input=data, capture_output=True, check=True)
        return p.stdout, int(p.stderr)
    return run


def test_strips_only_non_matrix_layout_decorations(strip):
    out, removed = strip(_module(bad=True))
    assert removed == 3
    assert out == _module(bad=False)  # the matrix member keeps ColMajor + MatrixStride, nothing else moves


def test_valid_and_foreign_modules_pass_through(strip):
    good = _module(bad=False)
    assert strip(good) == (good, 0)
    for data in (b"", b"\x00" * 24, good[:-2], good[:20] + struct.pack("<I", 0)):  # short, not SPIR-V, truncated
        assert strip(data) == (data, 0)


def test_stripped_module_is_valid_spirv(strip, tmp_path):
    if not shutil.which("spirv-val"):
        pytest.skip("needs spirv-val")
    fixed = tmp_path / "fixed.spv"  # (spirv-val doesn't flag the decorations themselves; Turnip does)
    fixed.write_bytes(strip(_module(bad=True))[0])
    subprocess.run(["spirv-val", "--target-env", "vulkan1.0", str(fixed)], check=True)


def test_shim_always_runs_it():
    src = (ROOT / "native/vkshim/vkshim.c").read_text()
    assert '#include "matrix_layout.h"' in src and "strip_matrix_layout(" in src
    assert "case FN_CSM: return (PFN_vkVoidFunction)vkCreateShaderModule;" in src  # no setting gates the detour
    assert b"matrix layout decoration" in (ROOT / "artifacts/arm64-v8a/libfp_vk.so").read_bytes()

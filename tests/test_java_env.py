"""GitHub #487: FramePort on the Frame (C/POSIX locale) started Java without UTF-8, so `LEGO® Bricktales/x.apk`
reached OVRPort as `LEGO?? Bricktales/x.apk`. GitHub #743: an inherited UTF-8 locale that isn't installed
(cs_CZ.UTF-8) did the same to `Stažené`."""
import sys

import pytest

from frameport.tools import toolchain

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")


@linux
def test_java_always_gets_c_utf8_on_linux(monkeypatch):
    monkeypatch.setattr(toolchain, "_c_utf8_available", lambda: True)
    for env in ({"PATH": "/bin"}, {"LC_ALL": "C", "LANG": "en_US.UTF-8"}, {"LANG": "cs_CZ.UTF-8"},
                {"LC_CTYPE": "de_DE.utf8"}):
        out = toolchain.java_env(env)
        assert out["LC_ALL"] == out["LANG"] == "C.UTF-8" and "LC_CTYPE" not in out
    assert toolchain.java_env({"PATH": "/bin"})["PATH"] == "/bin"


@linux
def test_old_glibc_without_c_utf8_keeps_an_inherited_utf8_locale(monkeypatch):
    monkeypatch.setattr(toolchain, "_c_utf8_available", lambda: False)
    assert toolchain.java_env({"LANG": "en_US.UTF-8"}) is None
    assert toolchain.java_env({"LC_ALL": "C"})["LC_ALL"] == "C.UTF-8"


@linux
def test_java_reads_paths_as_utf8_under_a_missing_locale():
    """The real thing, when this machine has Java: with LANG naming a locale that isn't installed Java's path
    encoding (sun.jnu.encoding) was ASCII; java_env makes it UTF-8."""
    import shutil
    import subprocess

    try:
        java = toolchain.java_path() or shutil.which("java")
    except Exception:  # noqa: BLE001
        java = shutil.which("java")
    if not java:
        pytest.skip("no Java")
    env = toolchain.java_env({"LANG": "xx_XX.UTF-8", "PATH": "/usr/bin:/bin"})
    p = subprocess.run([str(java), "-XshowSettings:properties", "-version"], capture_output=True, text=True, env=env,
                       timeout=120)
    assert "sun.jnu.encoding = UTF-8" in p.stderr + p.stdout


def test_other_systems_inherit_the_environment(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert toolchain.java_env({"LC_ALL": "C"}) is None
    monkeypatch.setattr(sys, "platform", "darwin")
    assert toolchain.java_env({"LC_ALL": "C"}) is None

"""device.build_identity: the dex rename and the helper class (synthetic dex, no app code)."""
from frameport.apk import dexgen
from frameport.apk.dex import Dex
from frameport.patches.frame import build_identity as bi


def _app_dex() -> bytes:
    """A class that reads Build.MODEL and Build.SUPPORTED_ABIS, and uses android.os.Bundle (sorts after the helper)."""
    a = dexgen.Asm()
    a.sget("object", 0, dexgen.F(bi.BUILD_T, "MODEL", bi.STR))
    a.sget("object", 0, dexgen.F(bi.BUILD_T, "SUPPORTED_ABIS", "[Ljava/lang/String;"))
    a.const_class(0, "Landroid/os/Bundle;")
    a.ret("void")
    cls = dexgen.ClassDef("Lcom/example/App;")
    cls.methods = [dexgen.Method("read", "()V", dexgen.ACC_PUBLIC | dexgen.ACC_STATIC, 1, 0, a)]
    return dexgen.build([cls])


def test_redirects_build_and_lists_what_the_app_reads():
    dex = Dex(_app_dex())
    methods, fields = bi.dex_refs(dex)
    assert methods == set() and fields == {"MODEL": bi.STR, "SUPPORTED_ABIS": "[Ljava/lang/String;"}
    assert bi.redirect_dex(dex)
    out = dex.finish()
    assert bi.HELPER_T.encode() in out and bi.BUILD_T.encode() not in out
    assert not bi.redirect_dex(Dex(out))  # already redirected


def test_helper_sets_the_identity_after_copying():
    helper = bi.helper_dex(bi.IDENTITIES["quest3"], set(), {"MODEL": bi.STR, "TAGS": bi.STR})
    for text in (b"Landroid/os/Buile;", b"eureka", b"Quest 3", b"Oculus", b"TAGS", b"fp_build_identity"):
        assert text in helper
    assert bi.IDENTITIES["quest3"][5] == "eureka"  # YouTube VR's Build.HARDWARE for Quest 3

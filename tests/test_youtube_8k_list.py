"""frame.youtube_8k_list: only the method that reads flag 45616824 changes (synthetic dex, no app code)."""
from frameport.apk import dexgen
from frameport.apk.dex import Dex
from frameport.patches.frame import youtube_8k_list as y


def _flag_method(name: str, flag: int, read=y.FLAG_READ, regs=(0, 1)) -> dexgen.Method:
    a = dexgen.Asm()
    a.op(0x17, flag & 0xFFFF, flag >> 16)  # const-wide/32 v0
    a.invoke("static", dexgen.M(*read), list(regs))
    a.move_result("", 0)
    a.ret("", 0)
    return dexgen.Method(name, "()Z", dexgen.ACC_PUBLIC | dexgen.ACC_STATIC, 3, 3, a)


def test_turns_on_only_the_8k_flag():
    cls = dexgen.ClassDef(y.FLAGS_CLASS)
    cls.methods = [_flag_method("ca", y.FLAG), _flag_method("cb", y.FLAG + 1)]
    dex = Dex(dexgen.build([cls]))
    assert y.patch_dex(dex) == [f"{y.FLAGS_CLASS}.ca"]
    assert y.patch_dex(Dex(dex.finish())) == []  # already returns early


def test_renamed_flag_reader_with_newer_read_call_is_found():
    """YouTube 1.92.11: another class and method name, and the read takes an extra int before the flag id."""
    cls = dexgen.ClassDef("Lqmf;")
    cls.methods = [_flag_method("cN", y.FLAG, ("Loiw;", "j", "(IJ)Z"), (2, 0, 1))]
    dex = Dex(dexgen.build([cls]))
    assert y.patch_dex(dex) == ["Lqmf;.cN"]



def test_client_info_reports_the_quests_android_version():
    ver = "Landroid/os/Build$VERSION;"
    a = dexgen.Asm()
    a.const_string(0, y.CLIENT_RELEASE)  # the string the patch loads must be in the dex
    a.sget("object", 0, dexgen.F(ver, "RELEASE", "Ljava/lang/String;"))
    a.op(0x5B | 1 << 12, dexgen.F(y.CLIENT_INFO, "w", "Ljava/lang/String;"))  # iput-object v0, v1
    a.sget("", 0, dexgen.F(ver, "SDK_INT", "I"))
    a.op(0x59 | 1 << 12, dexgen.F(y.CLIENT_INFO, "p", "I"))  # iput v0, v1
    a.sget("", 0, dexgen.F(ver, "SDK_INT", "I"))  # an API-level check: stays
    a.ret("void")
    cls = dexgen.ClassDef(y.CLIENT_INFO_BUILDER)
    cls.methods = [dexgen.Method("c", "()Lwwx;", dexgen.ACC_PUBLIC | dexgen.ACC_STATIC, 2, 0, a)]
    dex = Dex(dexgen.build([cls]))
    assert y.client_info_version(dex) == [f"{y.CLIENT_INFO_BUILDER}.c"]
    code = dex.class_methods(y.CLIENT_INFO_BUILDER)[0][1]
    ops = [(u[0] & 0xFF, u[1] if len(u) > 1 else None) for _p, u in dex._insns(code)]
    assert ops[1] == (0x1A, dex.find_string(y.CLIENT_RELEASE)) and ops[3] == (0x13, y.CLIENT_SDK)
    assert ops[5][0] == 0x60
    assert y.client_info_version(Dex(dex.finish())) == []  # nothing left to change

"""YouTube VR's hybrid panel can enter immersive mode on Lepton's Valve Android identity."""
import struct
from pathlib import Path

from frameport.apk.dex import Dex
from frameport.apk.dexgen import ACC_PUBLIC, ACC_STATIC, Asm, ClassDef, F, M, Method, build
from frameport.patches.frame.youtube_hybrid_mode import (ACTIVITY, BUILD, DEVICE_CLASS, IMPRESS_ACTIVITY, SELECTOR_FLAG,
                                                       PANEL_SWITCH_STRINGS, SELECTOR_CLASS,
                                                       patch_dex)


def _identity_dex(include_cpu=True):
    code = Asm()
    code.sget("object", 0, F(BUILD, "MANUFACTURER", "Ljava/lang/String;"))
    code.const_string(0, "Oculus")
    code.const_string(0, "Meta")
    if include_cpu:
        code.sget("object", 0, F(BUILD, "CPU_ABI", "Ljava/lang/String;"))
    code.const_string(0, "x86")
    code.const4(0, 0)
    code.ret("", 0)
    method = Method("isQuest", "()Z", ACC_PUBLIC | ACC_STATIC, 1, 0, code)
    return build([ClassDef(DEVICE_CLASS, methods=[method])])


def _units(dex):
    code = dex.code_items(DEVICE_CLASS, "isQuest")[0]
    count = struct.unpack_from("<I", dex.data, code + 12)[0]
    return list(struct.unpack_from(f"<{count}H", dex.data, code + 16))


def test_youtube_meta_arm_identity_check_returns_true_in_place():
    raw = _identity_dex()
    dex = Dex(raw)
    assert patch_dex(dex) == [f"{DEVICE_CLASS}.isQuest"]
    assert _units(dex)[:2] == [0x1012, 0x000F]  # const/4 v0, true; return v0
    out = dex.finish()
    assert len(out) == len(raw) and patch_dex(Dex(out)) == []


def test_similar_method_without_cpu_abi_check_is_not_patched():
    dex = Dex(_identity_dex(include_cpu=False))
    before = _units(dex)
    assert patch_dex(dex) == [] and _units(dex) == before


def test_legacy_renderer_selector_chooses_impress():
    code = Asm()
    code.op(0x17, SELECTOR_FLAG & 0xFFFF, SELECTOR_FLAG >> 16)  # const-wide/32 v0
    code.invoke("static", M(SELECTOR_CLASS, "g", f"({ACTIVITY})Z"), [0])
    code.invoke("static", M(SELECTOR_CLASS, "l", f"({ACTIVITY})Z"), [0])
    code.invoke("static", M("Logc;", "h", "(JZ)Z"), [0, 1, 0])
    code.const4(0, 0)
    code.ret("", 0)
    method = Method("m", f"({ACTIVITY})Z", ACC_PUBLIC, 2, 3, code)
    dex = Dex(build([ClassDef(SELECTOR_CLASS, methods=[method, _impress_name()])]))
    assert patch_dex(dex) == [f"{SELECTOR_CLASS}.m"]
    off = dex.code_items(SELECTOR_CLASS, "m")[0]
    assert list(struct.unpack_from("<2H", dex.data, off + 16)) == [0x1012, 0x000F]


def _impress_name():
    code = Asm()
    code.const_string(0, IMPRESS_ACTIVITY)
    code.const4(0, 1)
    code.ret("", 0)
    return Method("g", f"({ACTIVITY})Z", ACC_PUBLIC, 2, 2, code)


def test_renamed_selector_with_newer_flag_call_is_found():
    """YouTube 1.92.11: other class and method names, and the server flag takes an extra int."""
    cls = "Lgpx;"
    code = Asm()
    code.op(0x17, SELECTOR_FLAG & 0xFFFF, SELECTOR_FLAG >> 16)  # const-wide/32 v0
    code.invoke("virtual", M(cls, "g", f"({ACTIVITY})Z"), [1, 2])
    code.invoke("static", M(cls, "n", f"({ACTIVITY})Z"), [2])
    code.invoke("virtual", M("Lzzz;", "i", "(IJZ)Z"), [0, 0, 0, 0, 0])
    code.const4(0, 0)
    code.ret("", 0)
    method = Method("e", f"({ACTIVITY})Z", ACC_PUBLIC, 3, 5, code)
    dex = Dex(build([ClassDef(cls, methods=[method, _impress_name()])]))
    assert patch_dex(dex) == [f"{cls}.e"]


def test_selector_in_a_class_without_the_impress_activity_is_left_alone():
    code = Asm()
    code.op(0x17, SELECTOR_FLAG & 0xFFFF, SELECTOR_FLAG >> 16)  # const-wide/32 v0
    code.invoke("static", M(SELECTOR_CLASS, "g", f"({ACTIVITY})Z"), [0])
    code.invoke("static", M(SELECTOR_CLASS, "l", f"({ACTIVITY})Z"), [0])
    code.invoke("static", M("Logc;", "h", "(JZ)Z"), [0, 1, 0])
    code.const4(0, 0)
    code.ret("", 0)
    method = Method("m", f"({ACTIVITY})Z", ACC_PUBLIC, 2, 3, code)
    assert patch_dex(Dex(build([ClassDef(SELECTOR_CLASS, methods=[method])]))) == []


def test_glshim_source_contains_external_oes_bias_fix():
    source = (Path(__file__).parents[1] / "native" / "glshim" / "glfix.h").read_text()
    assert "glfix_external_oes_bias" in source
    assert "samplerExternalOES" in source


def _panel_switch_dex(strings):
    code = Asm()
    for text in strings:
        code.const_string(0, text)
    code.ret("void")
    method = Method("b", f"({ACTIVITY})V", ACC_PUBLIC, 2, 2, code)
    return Dex(build([ClassDef(SELECTOR_CLASS, methods=[method])]))


def test_go_to_panel_mode_stays_immersive():
    dex = _panel_switch_dex(sorted(PANEL_SWITCH_STRINGS) + ["android.intent.category.HOME"])
    assert patch_dex(dex) == [f"{SELECTOR_CLASS}.b"]
    off = dex.code_items(SELECTOR_CLASS, "b")[0]
    assert struct.unpack_from("<H", dex.data, off + 16)[0] == 0x000E  # return-void
    assert patch_dex(Dex(dex.finish())) == []


def test_other_selector_void_method_is_left_alone():
    dex = _panel_switch_dex(["extra_launch_in_home_pending_intent"])
    assert patch_dex(dex) == []

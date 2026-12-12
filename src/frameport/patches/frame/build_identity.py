"""Show an app the Android device identity of a Quest headset (android.os.Build) instead of Lepton's.

Lepton's Android reports `Build.MANUFACTURER` Valve, `Build.MODEL` Lepton and `Build.HARDWARE` unknown. Quest apps that
choose features or content by headset see an unknown device: YouTube VR files every playback report under brand
"Valve", model "unknown" (its `cbrand`/`cmodel` parameters) and maps its device type from `Build.HARDWARE` (eureka =
Quest 3, panther = Quest 3S), so it treats the Frame as an unknown Android device.

The patch works like frame.stable_android_id: the type name `Landroid/os/Build;` in the app's dex is renamed in place
to `Landroid/os/Buile;` (same length and the same place in the sorted string table, so the dex stays valid and every
other byte stays as it was), and an extra classesN.dex defines that class. It copies every `Build` field the app uses
from the real class when it loads (reflection), sets the identity fields to the chosen headset's, and forwards every
`Build` method the app calls. Only the app's Java code sees it: native code reading system properties and Android
itself still see Lepton. Off by default: only the optional 8K setup of YouTube VR uses it.
"""
from __future__ import annotations

import re

from ...apk import dexgen
from ...apk.dex import Dex
from ...apk.dexgen import ACC_CONSTRUCTOR, ACC_PUBLIC, ACC_STATIC, Asm, F, M
from ..base import ApkContext, Param, Patch, register

BUILD_T = "Landroid/os/Build;"
HELPER_T = "Landroid/os/Buile;"  # same length; sorts right after BUILD_T
STR = "Ljava/lang/String;"
LOG_TAG = "fp_build_identity"

# Values of the retail headsets' android.os.Build (MANUFACTURER, BRAND, MODEL, DEVICE, PRODUCT, HARDWARE)
IDENTITIES = {
    "quest3": ("Oculus", "oculus", "Quest 3", "eureka", "eureka", "eureka"),
    "quest3s": ("Oculus", "oculus", "Quest 3S", "panther", "panther", "panther"),
    "questpro": ("Oculus", "oculus", "Quest Pro", "seacliff", "seacliff", "seacliff"),
}
IDENTITY_FIELDS = ("MANUFACTURER", "BRAND", "MODEL", "DEVICE", "PRODUCT", "HARDWARE")


def dex_refs(dex: Dex) -> tuple[set[tuple[str, str]], dict[str, str]] | None:
    """(methods (name, descriptor), fields {name: type}) the dex uses on android.os.Build, or None when one can't be
    forwarded (a constructor or an instance method)."""
    methods = {(dex.method(i)[1], dex.descriptor(i)) for i in range(dex.methods_n) if dex.method(i)[0] == BUILD_T}
    if any(name.startswith("<") for name, _d in methods):
        return None
    fields = {}
    for i in range(dex.fields_n):
        cls, typ, name = dex.field(i)
        if cls == BUILD_T:
            fields[name] = typ
    return methods, fields


def redirect_dex(dex: Dex) -> bool:
    """Rename the type `Landroid/os/Build;` to the helper's in place, only when the new name keeps its place in the
    sorted string table and isn't there already."""
    idx = dex.find_string(BUILD_T)
    if idx is None or dex.find_string(HELPER_T) is not None:
        return False
    if idx + 1 < dex.strings_n and list(dex.string(idx + 1).encode("utf-16-be")) <= list(HELPER_T.encode("utf-16-be")):
        return False
    at = dex.string_data_offset(idx)
    dex.data[at:at + len(HELPER_T)] = HELPER_T.encode()
    return True


def _kind(t: str) -> str:
    return "void" if t == "V" else "wide" if t in ("J", "D") else "object" if t[0] in "L[" else ""


def _forward(name: str, desc: str) -> dexgen.Method:
    """A static method of Build, forwarded (all of Build's public methods are static)."""
    params, ret = dexgen.parse_descriptor(desc)
    ins, res = dexgen.words(params), {"void": 0, "wide": 2}.get(_kind(ret), 1)
    a = Asm()
    a.invoke_static_range(M(BUILD_T, name, desc), res, ins)
    if ret != "V":
        a.move_result(_kind(ret), 0)
    a.ret(_kind(ret), 0)
    return dexgen.Method(name, desc, ACC_PUBLIC | ACC_STATIC, res + ins, ins, a)


def _clinit(names: list[str], identity: tuple[str, ...]) -> dexgen.Method:
    """Copy each field's value from android.os.Build (reflection; one that is missing, hidden or of another type is
    skipped), then set the identity fields and log the identity once."""
    cls, fld = "Ljava/lang/Class;", "Ljava/lang/reflect/Field;"
    get_field = M(cls, "getField", f"({STR}){fld}")
    a = Asm()
    a.const_class(0, BUILD_T)
    a.const_class(1, HELPER_T)
    a.const16(2, len(names))
    a.new_array(2, 2, f"[{STR}")
    for i, name in enumerate(names):
        a.const16(3, i)
        a.const_string(4, name)
        a.aput_object(4, 2, 3)
    a.array_length(6, 2)
    a.const4(7, 0)
    a.label("loop")
    a.if_ge(7, 6, "done")
    a.aget_object(3, 2, 7)
    a.label("try")
    a.invoke("virtual", get_field, [0, 3])
    a.move_result("object", 4)
    a.invoke("virtual", get_field, [1, 3])
    a.move_result("object", 5)
    a.const4(8, 0)
    a.invoke("virtual", M(fld, "get", "(Ljava/lang/Object;)Ljava/lang/Object;"), [4, 8])
    a.move_result("object", 4)
    a.invoke("virtual", M(fld, "set", "(Ljava/lang/Object;Ljava/lang/Object;)V"), [5, 8, 4])
    a.label("next")
    a.add_int_lit8(7, 7, 1)
    a.goto("loop")
    a.label("done")
    for name, value in zip(IDENTITY_FIELDS, identity):
        a.const_string(3, value)
        a.sput("object", 3, F(HELPER_T, name, STR))
    a.const_string(0, LOG_TAG)
    a.const_string(1, "android.os.Build as the app sees it: " + ", ".join(
        f"{n}={v}" for n, v in zip(IDENTITY_FIELDS, identity)))
    a.invoke("static", M("Landroid/util/Log;", "i", f"({STR}{STR})I"), [0, 1])
    a.ret("void")
    a.try_range("try", "next", "next")
    return dexgen.Method("<clinit>", "()V", ACC_STATIC | ACC_CONSTRUCTOR, 9, 3, a)


def helper_dex(identity: tuple[str, ...], methods: set[tuple[str, str]], fields: dict[str, str]) -> bytes:
    """classesN.dex with `android.os.Buile`: `fields` (plus the identity fields) copied, `methods` forwarded."""
    all_fields = dict(fields)
    all_fields.update((name, STR) for name in IDENTITY_FIELDS)
    cls = dexgen.ClassDef(HELPER_T)
    cls.static_fields = [(n, t, ACC_PUBLIC | ACC_STATIC) for n, t in sorted(all_fields.items())]
    cls.methods = [_forward(*m) for m in sorted(methods)]
    cls.methods.append(_clinit(sorted(all_fields), identity))
    return dexgen.build([cls])


def _dex_names(ws) -> list[str]:
    return sorted((n for n in ws.names() if re.fullmatch(r"classes\d*\.dex", n)), key=lambda n: int(n[7:-4] or 1))


class BuildIdentity(Patch):
    id = "device.build_identity"
    title = "Report a Quest headset as the Android device"
    description = ("The app's Java code sees a Quest headset's android.os.Build identity (manufacturer Oculus, "
                   "model, device and hardware name) instead of Lepton's (Valve, Lepton, unknown). For apps that "
                   "pick features or content by headset. Native code and Android itself still see Lepton. "
                   "Experimental.")
    category = "device"
    stage = "apk"
    order = 51  # after frame.youtube_hybrid_mode (49), which finds its gate by android.os.Build reads
    needs_vr = False
    default_on = False
    summary = "The app's Java code sees a Quest headset's Android identity instead of Lepton's."
    CHOICES = (("quest3", "Quest 3"), ("quest3s", "Quest 3S"), ("questpro", "Quest Pro"))
    params = [Param("model", "str", "quest3", "Headset the app's Android identity matches.")]

    def apply(self, ctx: ApkContext) -> bool:
        key = (ctx.params or {}).get("model") or "quest3"
        if key not in IDENTITIES:
            raise ValueError(f"unknown headset model {key!r}")
        ws = ctx.ws
        changed: list[str] = []
        fields: dict[str, str] = {}
        methods: set[tuple[str, str]] = set()
        dexes = _dex_names(ws)
        for name in dexes:
            data = ws.read(name)
            if BUILD_T.encode() not in data:
                continue
            dex = Dex(data)
            refs = dex_refs(dex)
            if refs is None or not redirect_dex(dex):
                ctx.checks.append(("Android identity", None, f"{name}: android.os.Build left as it is"))
                continue
            methods |= refs[0]
            fields.update(refs[1])
            ws.put(name, dex.finish())
            changed.append(name)
        if not changed:
            return False
        helper = f"classes{len(dexes) + 1}.dex"
        ws.put(helper, helper_dex(IDENTITIES[key], methods, fields))
        ctx.notes.append(f"android.os.Build reads as {IDENTITIES[key][2]} ({helper}: android.os.Buile; "
                         f"redirected in {', '.join(changed)})")
        return True

    def validate(self, ctx: ApkContext):
        if any(HELPER_T.encode() in ctx.ws.read(n) for n in _dex_names(ctx.ws)):
            return [("Android identity", True, "android.os.Build reads go through android.os.Buile")]
        return []


register(BuildIdentity)

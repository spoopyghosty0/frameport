"""Let YouTube VR's hybrid panel enter its immersive activity on Lepton.

YouTube checks both the `oculus.software.vr.app.hybrid` system feature (provided by device.hybrid_app) and whether
Android's Build identity says Meta/Oculus on ARM. Lepton reports Valve, even when FramePort's OpenXR identity is
Quest 3, so the app rejects its own VR button. Patch only the app-local boolean device-family test. The current
methods are found by what they do, never by their obfuscated names (which change between YouTube releases: Lgnc;/Lgnl;
in 1.88.10, Lgpp;/Lgpx; in 1.92.11): each must be the only match, so a changed app fails safe.
"""
from __future__ import annotations

import struct

from ...analysis import elf
from ...apk.dex import Dex
from ..base import ApkContext, Patch, Suggestion, register
from . import artifact

PACKAGE = "com.google.android.apps.youtube.vr.oculus"
FEATURE = "oculus.software.vr.app.hybrid"
BUILD = "Landroid/os/Build;"
# Class names used by the tests only (YouTube 1.88.10's); the patch doesn't look for them.
DEVICE_CLASS = "Lgnc;"
SELECTOR_CLASS = "Lgnl;"
ACTIVITY = "Landroid/app/Activity;"
REQUIRED_FIELDS = {(BUILD, "Ljava/lang/String;", "MANUFACTURER"),
                   (BUILD, "Ljava/lang/String;", "CPU_ABI")}
REQUIRED_STRINGS = {"Oculus", "Meta", "x86"}
# The legacy-vs-Impress selector: an (Activity)Z method of the class that names the Impress activity, asking two of
# its own (Activity)Z methods (is the Impress activity there, is the legacy one) and a server flag
# (1.88.10: h(JZ)Z, 1.92.11: i(IJZ)Z).
IMPRESS_ACTIVITY = "com.google.android.apps.youtube.vr.activities.impress.InternalYouTubeVrImpressActivity"
# YouTube's server flag for the Impress renderer, read by the selector in 1.88.10 and 1.92.11 (a cheap byte search
# before decoding: YouTube's dexes hold ~50 000 methods).
SELECTOR_FLAG = 45811114
FLAG_DESCRIPTORS = {"(JZ)Z", "(IJZ)Z"}
# "Go to panel mode" in immersive view: starts the 2D panel activity (or asks Meta's shell to, through a HOME intent
# carrying it as a PendingIntent) and finishes the immersive task. Lepton has no such shell (Android's launcher came
# up, YouTube gone, 2026-12-07), and the panel -> immersive handoff is where the Frame's kernel faulted twice, so the
# switch does nothing: immersive view stays. Matched by its own strings, never by name alone.
PANEL_SWITCH_STRINGS = {"extra_launch_in_home_pending_intent",
                        "com.google.android.apps.youtube.vr.activities.InternalYouTubeVrPanel2Activity"}
IMPRESS_LIB = "libyoutube_vr_impress_jni.so"
GL_SHIM = "libglshim.so"


def _references(dex: Dex, code: int) -> tuple[set[tuple[str, str, str]], set[str]]:
    fields: set[tuple[str, str, str]] = set()
    strings: set[str] = set()
    for _pos, units in dex._insns(code):
        op = units[0] & 0xFF
        if op == 0x1A:  # const-string vAA, string@BBBB
            strings.add(dex.string(units[1]))
        elif op == 0x1B:  # const-string/jumbo vAA, string@BBBBBBBB
            strings.add(dex.string(units[1] | units[2] << 16))
        elif 0x52 <= op <= 0x6D:  # iget..sput-short: field@BBBB is the second code unit
            fields.add(dex.field(units[1]))
    return fields, strings


def _strings_of(dex: Dex, cls: str) -> set[str]:
    out: set[str] = set()
    for _idx, code in dex.class_methods(cls):
        if code:
            out |= _references(dex, code)[1]
    return out


def _string_needles(dex: Dex, text: str) -> tuple[bytes, ...]:
    idx = dex.find_string(text)
    if idx is None:
        return ()
    return (struct.pack("<I", idx),) if idx > 0xFFFF else (struct.pack("<H", idx),)


def find_targets(dex: Dex) -> dict[str, list[tuple[str, int]]]:
    """Candidate methods by role: device (Meta/Oculus Build check), selector (legacy vs Impress renderer) and switch
    ("Go to panel mode"). Each value lists (Class.method, code offset)."""
    found: dict[str, list[tuple[str, int]]] = {"device": [], "selector": [], "switch": []}
    manufacturer = dex.field_index((BUILD, "Ljava/lang/String;", "MANUFACTURER"))
    device_needle = struct.pack("<H", manufacturer) if manufacturer is not None and manufacturer <= 0xFFFF else None
    selector_needle = SELECTOR_FLAG.to_bytes(4, "little")
    switch_needles = _string_needles(dex, "extra_launch_in_home_pending_intent")
    impress_classes: dict[str, bool] = {}
    for cls, idx, code in dex.all_methods():
        raw = dex.code_bytes(code)
        device = device_needle is not None and device_needle in raw
        selector = selector_needle in raw
        switch = any(n in raw for n in switch_needles)
        if not (device or selector or switch):
            continue
        desc = dex.descriptor(idx)
        name = f"{cls}.{dex.method(idx)[1]}"
        if device and desc == "()Z" and dex.code_header(code)[1] == 0:
            fields, strings = _references(dex, code)
            if REQUIRED_FIELDS <= fields and REQUIRED_STRINGS <= strings:
                found["device"].append((name, code))
        if switch and desc == f"({ACTIVITY})V":
            if PANEL_SWITCH_STRINGS <= _references(dex, code)[1]:
                found["switch"].append((name, code))
        if selector and desc == f"({ACTIVITY})Z":
            calls = [(dex.method(i)[0], dex.method(i)[1], dex.descriptor(i)) for i in dex.invoked(code)]
            own = {c for c in calls if c[0] == cls and c[2] == f"({ACTIVITY})Z"}
            if len(own) >= 2 and any(c[2] in FLAG_DESCRIPTORS for c in calls):
                if cls not in impress_classes:
                    impress_classes[cls] = IMPRESS_ACTIVITY in _strings_of(dex, cls)
                if impress_classes[cls]:
                    found["selector"].append((name, code))
    return found


def patch_roles(dex: Dex) -> list[tuple[str, str]]:
    """Patch every role that has exactly one candidate; returns (role, Class.method) of what was patched."""
    done = []
    for role, candidates in find_targets(dex).items():
        if len(candidates) != 1:
            continue
        name, code = candidates[0]
        ok = dex.return_void(code) if role == "switch" else dex.return_early(code, "Z", boolean_value=True)
        if ok:
            done.append((role, name))
    return done


def patch_dex(dex: Dex) -> list[str]:
    """Patch YouTube's Quest identity gate, its legacy-vs-Impress immersive renderer selector and its immersive ->
    panel switch (see PANEL_SWITCH_STRINGS)."""
    return [name for _role, name in patch_roles(dex)]


class YouTubeHybridMode(Patch):
    id = "frame.youtube_hybrid_mode"
    title = "YouTube VR: allow panel to enter immersive mode"
    description = ("YouTube's panel checks for a Meta/Oculus Android build before it starts its immersive activity. "
                   "Lepton reports Valve even when the OpenXR headset identity is Quest 3, and YouTube's unavailable "
                   "server flag otherwise selects its obsolete renderer. The app-local checks report supported and "
                   "select Impress, while Android's global identity remains unchanged. Its Impress video shaders also "
                   "use a Qualcomm-only bias argument with external-OES textures; the GL shim removes only that invalid "
                   "argument so Mesa can compile the immersive video materials. 'Go to panel mode' stays in immersive "
                   "view: it would hand over to Meta's home shell, which Lepton doesn't have, and leave only Android's "
                   "launcher.")
    order = 49
    revision = 5  # 5: methods found by role, not by obfuscated class name (YouTube 1.92.11)
    needs_vr = False
    requires = ("device.hybrid_app",)

    def applies(self, a):
        return a.package == PACKAGE and FEATURE in ((a.extra or {}).get("features") or {})

    def detect(self, a):
        if self.applies(a):
            return Suggestion(True, "YouTube's panel otherwise rejects its immersive activity on Lepton's Valve "
                                    "Android identity.")
        return None

    def apply(self, ctx: ApkContext) -> bool:
        changed = False
        patched: dict[str, list[str]] = {}
        for name in sorted(n for n in ctx.ws.names() if n.startswith("classes") and n.endswith(".dex")):
            data = ctx.ws.read(name)
            if FEATURE.encode() not in data or any(s.encode() not in data for s in REQUIRED_STRINGS):
                continue
            dex = Dex(data)
            roles = patch_roles(dex)
            if roles:
                ctx.ws.put(name, dex.finish())
                ctx.notes.append(f"{name}: YouTube hybrid device gate patched ({', '.join(n for _r, n in roles)})")
                for role, method in roles:
                    patched.setdefault(role, []).append(method)
                changed = True
        missing = [r for r in ("device", "selector") if len(patched.get(r, [])) != 1]
        complete = not missing
        detail = (f"Meta/Oculus device check {patched['device'][0]} and Impress selector {patched['selector'][0]}"
                  if complete else "not found exactly once: " + ", ".join(missing))
        ctx.checks.append(("YouTube hybrid immersive gate", complete, detail))
        switch = patched.get("switch", [])
        ctx.checks.append(("YouTube stays in immersive view", len(switch) == 1,
                           switch[0] if len(switch) == 1 else f"{len(switch)} panel switch methods found"))
        shader_ok = False
        if ctx.ws.abi == "arm64-v8a" and ctx.ws.has(ctx.ws.lib(IMPRESS_LIB)):
            data = ctx.ws.read_lib(IMPRESS_LIB)
            if GL_SHIM not in elf.needed(data):
                ctx.ws.put(ctx.ws.lib(IMPRESS_LIB), elf.add_needed(data, GL_SHIM))
                ctx.notes.append(f"{IMPRESS_LIB}: GL shim loaded for external-OES video shaders")
                changed = True
            shim = artifact(ctx.ws.abi, GL_SHIM)
            if not ctx.ws.has(ctx.ws.lib(GL_SHIM)) or ctx.ws.read_lib(GL_SHIM) != shim:
                ctx.ws.put(ctx.ws.lib(GL_SHIM), shim)
                changed = True
            shader_ok = GL_SHIM in elf.needed(ctx.ws.read_lib(IMPRESS_LIB))
        ctx.checks.append(("YouTube immersive video shaders", shader_ok,
                           "external-OES texture bias handled by GL shim" if shader_ok else IMPRESS_LIB + " missing"))
        return changed


register(YouTubeHybridMode)

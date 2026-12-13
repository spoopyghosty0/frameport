"""Smash Hit VR Remastered (com.mediocre.smashhit.vr 1.1.2 with the community patch "SmashHitVR_Remastered.apk",
github.com/mawikoeur/SmashHit_VR_Quest3_Pro v0.16) on the 32-bit bridge (frame.a32_bridge, which runs first).

The patch replaces the game's libvrapi.so with a wrapper (Oculus' loader renamed libvrapi_real.so) that adjusts the eye
separation, reads the controllers and drives an IPD watcher, and ships one engine per headset (libsmashhit_q2/_q3/_q3s/
_pro.so, picked by libentry.so from ro.product.model). On the Frame:

1. The bridge's conversion drops libvrapi.so as Oculus' loader, so the wrapper never ran ("could not access VrApi shim
   state"): it goes back in as guest code (lib/arm64-v8a/libvrapi.a32.so) and the renamed loader is left out. The
   bridge answers a missing libvrapi* with its own VrApi when a game ships a wrapper (guest/loader.c), with lookups
   that never return the wrapper's own vrapi_* functions (they recursed until the stack ran out).
2. Game settings for the bridge (lib/arm64-v8a/libfp_a32_props.so, read by its guest runtime and its VrApi):
   - ro.product.model = Quest 3: Lepton's is "Lepton", and the patch then picks its Quest Pro engine; the Quest 3 one is
     the one item 4 adjusts for the Frame.
   - fp.a32.soname_match = 1: all five engines have SONAME libsmashhit.so and list it as needed, and the wrapper
     dlopens it to reach the running engine. Bionic matches by SONAME; by file name the bridge loaded a second,
     unused engine, where the wrapper's trigger presses went.
   - fp.a32.back_short_press = 0.25: the engine counts a Back press as short (pause) only under
     vrapi_GetSystemPropertyFloat(13), which the 64-bit bridge answers 0 (Oculus' runtime: 0.25 s). Back comes from the
     left controller's menu button (the game reads the right controller as its remote).
3. (bridge) vrapi_GetCurrentInputState2, which Oculus' 1.1.x loader exports and the wrapper resolves.
4. The Frame's field of view: the Quest 3 engine renders with a fixed projection (0.9325 / 0.8655 = about 94 x 98
   degrees, two movw/movt pairs at 0x1e4860 / 0x1e4870), while the Frame shows about 0.695 / 0.691 per eye (about 110 x
   109 degrees): the picture was stretched and swam when turning or tilting the head. Those two constants become the
   Frame's. The profile's vertical shift (0.193) already matches the Frame's (about 0.19). Only the v0.16 engine (its
   SHA-256) is edited; another build keeps the Quest 3 values (build note).

The patch's own radial correction can't load in v0.16 on any headset: its hook in the wrapper calls the PLT slots
before dlopen and dlsym (__cxa_atexit, __android_log_print), so libsmashradial.so never loads.
"""
from __future__ import annotations

import hashlib
import struct

from ..base import ApkContext, Patch, Suggestion, register

PACKAGE = "com.mediocre.smashhit.vr"
HOST = "arm64-v8a"
GUEST_ABI = "armeabi-v7a"
WRAPPER = "libvrapi.so"            # the patch's wrapper
REAL_LOADER = "libvrapi_real.so"   # Oculus' loader, renamed by the patch
SETTINGS = "libfp_a32_props.so"    # the bridge's per-game settings (guest/compat.c, host/vrapi.c)
GAME_SETTINGS = b"ro.product.model=Quest 3\nfp.a32.soname_match=1\nfp.a32.back_short_press=0.25\n"
ENGINE = "libsmashhit_q3.a32.so"   # the Quest 3 engine as guest code (frame.a32_bridge)
# v0.16's libsmashhit_q3.so (as shipped; the bridge's conversion copies it unchanged)
ENGINE_SHA256 = "0fabb6f02f4f249b2d79517f8ef5890d9e2d497efaa29343dffee478994fed0c"
# (file offset of a movw r0 / movt r0 pair, the Quest 3 value, the Frame's): the projection's horizontal and vertical
# scale (cot of the half angle), measured from the per-eye projection the Frame gives the game
FOV = ((0x1E4860, 0.9325, 0.695), (0x1E4870, 0.8655, 0.691))


def _movw_movt_value(words: bytes) -> float:
    """The float a `movw r0, #lo; movt r0, #hi` pair (ARM A1 encoding) loads."""
    w, t = struct.unpack("<II", words)
    lo = (w >> 4) & 0xF000 | w & 0xFFF
    hi = (t >> 4) & 0xF000 | t & 0xFFF
    return struct.unpack("<f", struct.pack("<I", hi << 16 | lo))[0]


def _movw_movt(value: float) -> bytes:
    bits = struct.unpack("<I", struct.pack("<f", value))[0]
    lo, hi = bits & 0xFFFF, bits >> 16
    return struct.pack("<II", 0xE3000000 | (lo >> 12) << 16 | lo & 0xFFF, 0xE3400000 | (hi >> 12) << 16 | hi & 0xFFF)


def frame_fov(engine: bytes, check_hash: bool = True) -> bytes | None:
    """The Quest 3 engine with the Frame's projection; None when it isn't v0.16's (or the words aren't the expected
    movw/movt pairs with the Quest 3 values)."""
    if check_hash and hashlib.sha256(engine).hexdigest() != ENGINE_SHA256:
        return None
    out = bytearray(engine)
    for offset, quest3, frame in FOV:
        words = engine[offset:offset + 8]
        if len(words) != 8 or struct.unpack("<II", words)[0] & 0x0FF0F000 != 0x03000000:
            return None
        if abs(_movw_movt_value(words) - quest3) > 1e-4:
            return None
        out[offset:offset + 8] = _movw_movt(frame)
    return bytes(out)


def _drop(ws, name: str) -> None:
    ws.add.pop(name, None)
    ws.replace.pop(name, None)
    if name in ws.infos:
        ws.remove.add(name)


class SmashHitRemastered(Patch):
    id = "frame.smashhit_remastered"
    title = "Smash Hit VR Remastered: community patch on the Frame"
    description = ("For the community patch of Smash Hit VR (SmashHitVR_Remastered.apk): keeps the patch's own VrApi "
                   "wrapper (eye separation, controllers, IPD), makes the game choose its Quest 3 version, gives the "
                   "Frame's field of view to that version (v0.16) so the picture no longer warps when you turn your "
                   "head, and makes the left controller's menu button pause the game.")
    category = "frame"
    order = 6  # after frame.a32_bridge (5), which converts the APK to the bridge layout
    a32 = True

    def applies(self, a):
        return a.package == PACKAGE and REAL_LOADER in (a.libs or []) and a.only_32bit

    def detect(self, a):
        if self.applies(a):
            return Suggestion(True, "Smash Hit VR's community patch: its VrApi wrapper and the Frame's field of view.")
        return None

    def apply(self, ctx: ApkContext) -> bool:
        ws = ctx.ws
        if ws.abi != HOST or not ws.has(f"lib/{HOST}/liba32rt.so"):
            ctx.checks.append((self.id, None, "Needs the 32-bit bridge (frame.a32_bridge)."))
            return False
        original = f"lib/{GUEST_ABI}/{WRAPPER}"
        try:
            wrapper = ws.read(original)  # the conversion only marked the 32-bit libraries removed
        except KeyError:
            return False
        if b"VrApi Loader Version" in wrapper or REAL_LOADER.encode() not in wrapper:
            ctx.checks.append((self.id, None, "libvrapi.so isn't the community patch's wrapper: nothing changed."))
            return False
        ws.put(f"lib/{HOST}/libvrapi.a32.so", wrapper)
        for name in (f"lib/{HOST}/libvrapi_real.a32.so", f"lib/{HOST}/{REAL_LOADER}"):
            _drop(ws, name)  # the bridge answers it with its own VrApi
        ws.put(f"lib/{HOST}/{SETTINGS}", GAME_SETTINGS)
        ctx.notes.append("community patch: its libvrapi.so wrapper runs; ro.product.model Quest 3, engine found by "
                         "SONAME, back button short press 0.25 s")
        engine_name = f"lib/{HOST}/{ENGINE}"
        if ws.has(engine_name):
            fixed = frame_fov(ws.read(engine_name))
            if fixed:
                ws.put(engine_name, fixed)
                ctx.notes.append("libsmashhit_q3.so: the Frame's field of view (projection 0.695 / 0.691)")
            else:
                ctx.checks.append((self.id, None, "libsmashhit_q3.so isn't v0.16's: it keeps the Quest 3 field of "
                                                  "view (the picture may warp when you turn your head)."))
        return True


register(SmashHitRemastered)

"""Meta's Avatar SDK loader (libovravatarloader.so) needs Meta's Horizon app for its driver. On the Frame it fails
(ovrAvatar_Initialize: Failed to load AvatarSDK driver), tries to start Meta's SystemActivities error screen, which
doesn't exist either, and aborts the game ("OVRAvatar-Loader: DisplayErrorAndExit: Failed to launch
SystemActivities", e.g. BlazeRush). The loader is replaced by a library with the same functions, each doing nothing:
the game gets no avatar (no message ever arrives, every handle is NULL) and goes on without one.

32-bit games on the a32 bridge (frame.a32_bridge, which runs first) get a 32-bit ARM stand-in as the guest library
(lib/arm64-v8a/libovravatarloader.a32.so, e.g. First Steps, GitHub #746); the arm64 libovravatarloader.so there is the
bridge's stub, which Java loads and which hands the guest library to the translator, and stays as it is.
"""
from __future__ import annotations

from ...analysis import elf
from ...analysis.stubgen import build_stub_library
from ..base import ApkContext, Patch, register

AVATAR = "libovravatarloader.so"
GUEST = "libovravatarloader.a32.so"  # the 32-bit loader in a bridge build (a32_bridge.convert)


class AvatarStub(Patch):
    id = "frame.avatar_stub"
    title = "Skip Meta avatars"
    description = ("Meta's avatar library needs Meta's Horizon app, which the Frame doesn't have; it then stops the "
                   "game at start (\"Failed to launch SystemActivities\", for example BlazeRush). Replaces it with a "
                   "library that does nothing, so the game runs without Meta avatars.")
    order = 58  # after frame.a32_bridge (5), which moves a 32-bit loader to GUEST
    a32 = True  # also replaces the guest library of a 32-bit game on the bridge

    def applies(self, a):
        return AVATAR in a.libs and ("arm64-v8a" in a.abis or a.only_32bit)

    def detect(self, a):
        return None  # triage avatar-driver-missing: games that ship the library without starting it at launch run fine

    def apply(self, ctx: ApkContext) -> bool:
        ws = ctx.ws
        if ws.abi != "arm64-v8a":
            return False  # a 32-bit game without the bridge: nothing of it runs on the Frame
        name, abi = (GUEST, "armeabi-v7a") if ws.has(ws.lib(GUEST)) else (AVATAR, "arm64-v8a")
        if not ws.has(ws.lib(name)):
            return False
        data = ws.read_lib(name)
        if not elf.is_elf(data) or elf.is_64bit(data) != (abi == "arm64-v8a"):
            return False
        exports = sorted(s for s in elf.dyn_symbols(data, True) if s.startswith("ovr"))
        stub = build_stub_library(exports, soname=AVATAR, abi=abi)
        if not exports or data == stub:
            return False
        ws.put(ws.lib(name), stub)
        ctx.notes.append(f"{AVATAR}: {len(exports)} avatar functions do nothing (Meta's avatar driver isn't available)")
        return True


register(AvatarStub)

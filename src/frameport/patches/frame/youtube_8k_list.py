"""YouTube VR: use the 4320p (8K) quality list.

YouTube VR (1.88) keeps two quality ranges: 144-2160 and 144-4320. Which one a video gets is a server-controlled flag
(45616824, read by one small `()Z` method on the flags class) that the Frame's sessions don't get, even when the app
reports a Quest 3: playback reports show `lmq.2160` and no 4320 entry in the menu. This patch makes that one method
return true. It also reports Android 12 (SDK 32), as a Quest 3 does, in the client info YouTube sends its servers
with every request (InnerTube ClientInfo osVersion/androidSdkVersion; Lepton is Android 11, SDK 30); Android itself
and the app's own API checks keep the real values. With both, YouTube's servers send 8K AV1 streams, which the experimental 8K video codec decodes. Off by
default: an optional setup together with the experimental 8K codec.

Both methods are found by what they do, in any class: their obfuscated names change between YouTube releases
(1.88.10: Lqjs;.ca reading the flag with Logc;.i(J)Z, Lorl;.c filling ClientInfo; 1.92.11: Lqmf;.cN with
Loiw;.j(IJ)Z, Lovb;.c). Each must be found exactly once, or nothing is reported as patched.
"""
from __future__ import annotations

import struct

from ...apk.dex import Dex
from ..base import ApkContext, Patch, register

PACKAGE = "com.google.android.apps.youtube.vr.oculus"
# Names in YouTube 1.88.10, used by the tests only.
FLAGS_CLASS = "Lqjs;"
FLAG = 45616824  # 0x2b80eb8
FLAG_READ = ("Logc;", "i", "(J)Z")
# The flag reader's one call: (J)Z in 1.88.10, (IJ)Z in 1.92.11 (an extra int before the flag id).
FLAG_READ_DESCRIPTORS = {"(J)Z", "(IJ)Z"}
CLIENT_INFO = "Lcom/google/protos/youtube/api/innertube/InnertubeContext$ClientInfo;"
SDK_INT = ("Landroid/os/Build$VERSION;", "I", "SDK_INT")
RELEASE = ("Landroid/os/Build$VERSION;", "Ljava/lang/String;", "RELEASE")
CLIENT_SDK, CLIENT_RELEASE = 32, "12"
CLIENT_INFO_BUILDER = "Lorl;"


def _reads_flag(dex: Dex, code: int) -> bool:
    for _pos, units in dex._insns(code):
        if units[0] & 0xFF == 0x17 and (units[1] | units[2] << 16) == FLAG:  # const-wide/32
            calls = {dex.descriptor(i) for i in dex.invoked(code)}
            return len(dex.invoked(code)) == 1 and calls <= FLAG_READ_DESCRIPTORS
    return False


def client_info_version(dex: Dex) -> list[str]:
    """In the method that fills ClientInfo (it reads SDK_INT and RELEASE once each and stores into ClientInfo), load
    the Quest's values instead: sget (2 units) -> const/16 / const-string (2 units), in place."""
    done = []
    release = dex.find_string(CLIENT_RELEASE)
    if release is None or release > 0xFFFF:
        return done
    sdk_field = dex.field_index(SDK_INT)
    if sdk_field is None or sdk_field > 0xFFFF:
        return done
    needle = struct.pack("<H", sdk_field)
    for cls, idx, code in dex.all_methods():
        if needle not in dex.code_bytes(code) or not dex.descriptor(idx).startswith("()L"):
            continue
        insns = list(dex._insns(code))
        sdk, rel = [], []
        for i, (pos, units) in enumerate(insns):
            op, reg = units[0] & 0xFF, units[0] >> 8
            if op not in (0x60, 0x62) or dex.field(units[1]) not in (SDK_INT, RELEASE):
                continue
            # only a value the method stores into ClientInfo next (a later SDK_INT read is an API-level check)
            stored = any(u[0] & 0xFF in (0x59, 0x5B) and (u[0] >> 8) & 0xF == reg
                         and dex.field(u[1])[0] == CLIENT_INFO for _p, u in insns[i + 1:i + 10])
            if stored:
                (sdk if dex.field(units[1]) == SDK_INT else rel).append((pos, reg))
        if len(sdk) != 1 or len(rel) != 1:
            continue
        base = code + 16
        (sp, sa), (rp, ra) = sdk[0], rel[0]
        struct.pack_into("<2H", dex.data, base + 2 * sp, 0x13 | sa << 8, CLIENT_SDK)  # const/16 vAA, #32
        struct.pack_into("<2H", dex.data, base + 2 * rp, 0x1A | ra << 8, release)  # const-string vAA, "12"
        done.append(f"{cls}.{dex.method(idx)[1]}")
    return done



def patch_dex(dex: Dex) -> list[str]:
    done = []
    needle = FLAG.to_bytes(4, "little")
    for cls, idx, code in dex.all_methods():
        if needle in dex.code_bytes(code) and dex.descriptor(idx) == "()Z" and _reads_flag(dex, code):
            if dex.return_early(code, "Z", boolean_value=True):
                done.append(f"{cls}.{dex.method(idx)[1]}")
    return done


class YouTube8kList(Patch):
    id = "frame.youtube_8k_list"
    title = "YouTube VR: offer the 8K quality list"
    description = ("YouTube VR picks between a quality list that ends at 2160p and one that goes to 4320p with a "
                   "server-controlled flag. This patch turns that one flag on in the app. Needs a video codec that "
                   "lists 8K (FramePort's experimental 8K build). Experimental.")
    summary = "YouTube VR uses its quality list that goes up to 8K (4320p)."
    order = 50
    revision = 2  # 2: methods found in any class (YouTube 1.92.11 renamed them)
    needs_vr = False
    default_on = False

    def applies(self, a):
        return a.package == PACKAGE

    def apply(self, ctx: ApkContext) -> bool:
        patched: list[str] = []
        client: list[str] = []
        for name in sorted(n for n in ctx.ws.names() if n.startswith("classes") and n.endswith(".dex")):
            data = ctx.ws.read(name)
            if FLAG.to_bytes(4, "little") not in data and CLIENT_INFO.encode() not in data:
                continue
            dex = Dex(data)
            methods = patch_dex(dex)
            versions = client_info_version(dex)
            if versions:
                ctx.notes.append(f"{name}: YouTube client info says Android {CLIENT_RELEASE} (SDK {CLIENT_SDK}) "
                                 f"({', '.join(versions)})")
                client += versions
            if versions and not methods:
                ctx.ws.put(name, dex.finish())
            if methods:
                ctx.ws.put(name, dex.finish())
                ctx.notes.append(f"{name}: YouTube 8K quality list flag on ({', '.join(methods)})")
                patched += methods
        ctx.checks.append(("YouTube 8K quality list", len(patched) == 1,
                           ", ".join(patched) if len(patched) == 1 else f"flag reader found {len(patched)} times"))
        ctx.checks.append(("YouTube client info Android version", len(client) == 1,
                           ", ".join(client) if len(client) == 1 else f"client info builder found {len(client)} times"))
        return bool(patched or client)


register(YouTube8kList)

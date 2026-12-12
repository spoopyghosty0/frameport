"""Retry a video decoder's start when its output Surface is still held by an earlier software decoder.

Seen with YouTube VR in Lepton (2026-12-06, logcat of a running session): after a hardware-path hiccup YouTube plays a
video with its own software VP9 decoder (libvpx, `vpx_jni`), which draws into the video Surface with the CPU
(`ANativeWindow_lock` connects the Surface's BufferQueue with NATIVE_WINDOW_API_CPU). That connection stays until the
Surface object that made it is destroyed. YouTube wraps the same SurfaceTexture in new Surface objects for later
videos, so the next `MediaCodec.configure` / `setOutputSurface` fails:
`BufferQueueProducer [SurfaceTexture-…] connect: already connected (cur=2 req=3)` →
`IllegalArgumentException` → "Decoder init failed" → the player spins forever.

This patch sends YouTube's `MediaCodec.configure(…, Surface, …)` and `setOutputSurface(Surface)` calls through a small
helper. When the call throws IllegalArgumentException and a Surface was given, the helper frees the stale connection
and tries once more: first `Surface.forceScopedDisconnect()` (a hidden Android API that disconnects whatever API this
process has connected to the BufferQueue; it may be refused by the hidden-API policy), else a garbage collection with
finalization (an unreachable old Surface disconnects when it is finalized). A second failure is thrown as before.
Nothing changes while the calls succeed. Logcat tag `fp_media` says what happened.
"""
from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

from ...tools import toolchain
from ..base import ApkContext, Patch, Suggestion, register

PACKAGE = "com.google.android.apps.youtube.vr.oculus"
HELPER = "Lcom/frameport/media/SurfaceRetry;"
CODEC = "Landroid/media/MediaCodec;"
CONFIGURE_ARGS = "Landroid/media/MediaFormat;Landroid/view/Surface;Landroid/media/MediaCrypto;I"
CONFIGURE = f"{CODEC}->configure({CONFIGURE_ARGS})V"
SET_SURFACE = f"{CODEC}->setOutputSurface(Landroid/view/Surface;)V"
STATIC_CONFIGURE = f"{HELPER}->configure({CODEC}{CONFIGURE_ARGS})V"
STATIC_SET_SURFACE = f"{HELPER}->setOutputSurface({CODEC}Landroid/view/Surface;)V"

_CALL = re.compile(r"invoke-virtual(?P<range>/range)? \{(?P<regs>[^}]*)\}, (?P<m>"
                   + re.escape(CONFIGURE) + "|" + re.escape(SET_SURFACE) + r")$", re.M)

HELPER_SMALI = f""".class public final {HELPER}
.super Ljava/lang/Object;
.source "FramePort"

.method public static configure({CODEC}{CONFIGURE_ARGS})V
    .registers 7
    :try_start_0
    invoke-virtual {{p0, p1, p2, p3, p4}}, {CONFIGURE}
    :try_end_0
    .catch Ljava/lang/IllegalArgumentException; {{:try_start_0 .. :try_end_0}} :retry
    return-void

    :retry
    move-exception v0
    invoke-static {{p2}}, {HELPER}->free(Landroid/view/Surface;)Z
    move-result v1
    if-eqz v1, :rethrow
    invoke-virtual {{p0, p1, p2, p3, p4}}, {CONFIGURE}
    const-string v0, "fp_media"
    const-string v1, "decoder started after freeing its surface"
    invoke-static {{v0, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    return-void

    :rethrow
    throw v0
.end method

.method public static setOutputSurface({CODEC}Landroid/view/Surface;)V
    .registers 4
    :try_start_0
    invoke-virtual {{p0, p1}}, {SET_SURFACE}
    :try_end_0
    .catch Ljava/lang/IllegalArgumentException; {{:try_start_0 .. :try_end_0}} :retry
    return-void

    :retry
    move-exception v0
    invoke-static {{p1}}, {HELPER}->free(Landroid/view/Surface;)Z
    move-result v1
    if-eqz v1, :rethrow
    invoke-virtual {{p0, p1}}, {SET_SURFACE}
    const-string v0, "fp_media"
    const-string v1, "decoder moved to its surface after freeing it"
    invoke-static {{v0, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    return-void

    :rethrow
    throw v0
.end method

# frees a connection left on the surface's BufferQueue (true = worth one retry)
.method public static free(Landroid/view/Surface;)Z
    .registers 6
    if-nez p0, :have
    const/4 v0, 0x0
    return v0

    :have
    const-string v0, "fp_media"
    :try_start_0
    const-class v1, Landroid/view/Surface;
    const-string v2, "forceScopedDisconnect"
    const/4 v3, 0x0
    new-array v3, v3, [Ljava/lang/Class;
    invoke-virtual {{v1, v2, v3}}, Ljava/lang/Class;->getDeclaredMethod(Ljava/lang/String;[Ljava/lang/Class;)Ljava/lang/reflect/Method;
    move-result-object v1
    const/4 v3, 0x1
    invoke-virtual {{v1, v3}}, Ljava/lang/reflect/Method;->setAccessible(Z)V
    const/4 v3, 0x0
    new-array v3, v3, [Ljava/lang/Object;
    invoke-virtual {{v1, p0, v3}}, Ljava/lang/reflect/Method;->invoke(Ljava/lang/Object;[Ljava/lang/Object;)Ljava/lang/Object;
    :try_end_0
    .catch Ljava/lang/Throwable; {{:try_start_0 .. :try_end_0}} :collect
    const-string v1, "surface busy: freed its old connection (forceScopedDisconnect), retrying"
    invoke-static {{v0, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    const/4 v1, 0x1
    return v1

    :collect
    move-exception v1
    const-string v2, "surface busy: forceScopedDisconnect unavailable, collecting unused surfaces, retrying"
    invoke-static {{v0, v2, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;Ljava/lang/Throwable;)I
    invoke-static {{}}, Ljava/lang/System;->gc()V
    invoke-static {{}}, Ljava/lang/System;->runFinalization()V
    const/4 v1, 0x1
    return v1
.end method
"""


def patch_smali(text: str) -> str | None:
    """The class with its MediaCodec surface calls sent through the helper, or None (none here / already done)."""
    def swap(m: re.Match) -> str:
        target = STATIC_CONFIGURE if m["m"] == CONFIGURE else STATIC_SET_SURFACE
        return f"invoke-static{m['range'] or ''} {{{m['regs']}}}, {target}"
    out, n = _CALL.subn(swap, text)
    return out if n else None


def _java(args: list[str], what: str) -> None:
    p = toolchain.run_java(args, timeout=900)
    if p.returncode != 0:
        raise RuntimeError(f"{what} failed: {(p.stderr or p.stdout).strip()[-400:]}")


def _api(data: bytes) -> str:
    return "26" if data[4:7] >= b"038" else "15"


def rewrite_dex(data: bytes, jar: Path) -> tuple[bytes, int] | None:
    """(the dex with its calls redirected, number of calls), or None when it has none."""
    tmp = Path(tempfile.mkdtemp(prefix="fp-mediaretry-"))
    try:
        src = tmp / "in.dex"
        src.write_bytes(data)
        out_dir = tmp / "smali"
        _java(["-cp", str(jar), "org.jf.baksmali.Main", "d", str(src), "-o", str(out_dir)], "baksmali")
        calls = 0
        for path in out_dir.rglob("*.smali"):
            text = path.read_text(encoding="utf-8")
            if "Landroid/media/MediaCodec;->" not in text:
                continue
            fixed = patch_smali(text)
            if fixed is not None:
                calls += len(_CALL.findall(text))
                path.write_text(fixed, encoding="utf-8")
        if not calls:
            return None
        _java(["-cp", str(jar), "org.jf.smali.Main", "a", str(out_dir), "-o", str(tmp / "out.dex"), "--api",
               _api(data)], "smali")
        return (tmp / "out.dex").read_bytes(), calls
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def helper_dex(jar: Path) -> bytes:
    tmp = Path(tempfile.mkdtemp(prefix="fp-mediaretry-h-"))
    try:
        d = tmp / "smali" / "com" / "frameport" / "media"
        d.mkdir(parents=True)
        (d / "SurfaceRetry.smali").write_text(HELPER_SMALI, encoding="utf-8")
        _java(["-cp", str(jar), "org.jf.smali.Main", "a", str(tmp / "smali"), "-o", str(tmp / "h.dex"), "--api",
               "26"], "smali (helper)")
        return (tmp / "h.dex").read_bytes()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class MediaSurfaceRetry(Patch):
    id = "frame.media_surface_retry"
    title = "Video decoder retries when its surface is still busy"
    description = ("After falling back to its own software video decoder, YouTube VR's next video can't start: the "
                   "video surface is still held by the earlier decoder and the player spins forever. The decoder "
                   "start is retried once after freeing the surface.")
    order = 52
    revision = 1
    needs_vr = False

    def applies(self, a):
        return a.package == PACKAGE

    def detect(self, a):
        if self.applies(a):
            return Suggestion(True, "YouTube VR's videos otherwise stop loading after a software-decoder fallback.")
        return None

    def apply(self, ctx: ApkContext) -> bool:
        jar = toolchain.overport_jar()
        if not jar:
            ctx.checks.append(("Video surface retry", False, "OVRPort (smali) not installed"))
            return False
        names = sorted((n for n in ctx.ws.names() if re.fullmatch(r"classes\d*\.dex", n)),
                       key=lambda n: int(n[7:-4] or 1))
        total = 0
        for name in names:
            data = ctx.ws.read(name)
            if b"setOutputSurface" not in data and b"MediaCrypto" not in data:
                continue
            res = rewrite_dex(data, jar)
            if res:
                ctx.ws.put(name, res[0])
                total += res[1]
                ctx.notes.append(f"{name}: {res[1]} video decoder surface calls retry once when the surface is busy")
        if not total:
            ctx.checks.append(("Video surface retry", False, "no MediaCodec surface calls found"))
            return False
        extra = f"classes{len(names) + 1}.dex"
        ctx.ws.put(extra, helper_dex(jar))
        ctx.checks.append(("Video surface retry", True, f"{total} calls, helper in {extra}"))
        return True


register(MediaSurfaceRetry)

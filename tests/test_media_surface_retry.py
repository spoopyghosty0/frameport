"""frame.media_surface_retry: the smali transform (synthetic class, no Google code)."""
from frameport.patches.frame import media_surface_retry as msr


def _smali() -> str:
    return f""".class public final Lplayer;
.super Ljava/lang/Object;

.method public final start(Landroid/media/MediaCodec;Landroid/media/MediaFormat;Landroid/view/Surface;)V
    .registers 8
    const/4 v0, 0x0
    invoke-virtual {{p1, p2, p3, v0, v0}}, {msr.CONFIGURE}
    invoke-virtual/range {{v1 .. v5}}, {msr.CONFIGURE}
    invoke-virtual {{p1, p3}}, {msr.SET_SURFACE}
    invoke-virtual {{p1}}, Landroid/media/MediaCodec;->start()V
    return-void
.end method
"""


def test_calls_redirected():
    out = msr.patch_smali(_smali())
    assert out is not None
    assert f"invoke-static {{p1, p2, p3, v0, v0}}, {msr.STATIC_CONFIGURE}" in out
    assert f"invoke-static/range {{v1 .. v5}}, {msr.STATIC_CONFIGURE}" in out
    assert f"invoke-static {{p1, p3}}, {msr.STATIC_SET_SURFACE}" in out
    assert "invoke-virtual {p1}, Landroid/media/MediaCodec;->start()V" in out
    assert msr.CONFIGURE not in out.replace(msr.HELPER, "")


def test_idempotent_and_helper():
    assert msr.patch_smali(msr.patch_smali(_smali())) is None
    assert msr.patch_smali(".class public final Lx;\n.super Ljava/lang/Object;\n") is None
    h = msr.HELPER_SMALI
    assert f".class public final {msr.HELPER}" in h
    assert msr.STATIC_CONFIGURE.split("->")[1] in h and msr.STATIC_SET_SURFACE.split("->")[1] in h
    assert "forceScopedDisconnect" in h and "runFinalization" in h

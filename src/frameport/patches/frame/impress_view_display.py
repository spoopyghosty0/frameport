"""Give Impress's Android-view panels their real size on Lepton's Android 11 (YouTube VR's menus and controls).

Google's Impress renderer (com.google.ar.imp, used by YouTube VR's immersive mode) draws each 2D panel as an Android
View shown by a `Presentation` on a private `VirtualDisplay` whose sink is a SurfaceTexture, then samples that
texture in the 3D scene (`RenderViewToSurfaceTexture.initializeOnMainThread`). The display is created with the
panel's size, but Android 11's SurfaceFlinger sizes a new virtual display's output from the sink's default buffer
size (1x1 for a fresh SurfaceTexture), not from the requested size; newer Android (the Quest's) uses the requested
size. On the Frame (`dumpsys SurfaceFlinger`, 2026-12-06): every panel display had `RenderSurface size=[1 1]` while
its frame was e.g. 1536x1080, so each panel showed as a black rectangle. The few panels the app resizes later (its
toasts, through `VirtualDisplay.resize`) had the right size.

AOSP 11 (SurfaceFlinger::processDisplayChanged) applies a display size only when it differs from the size it last
committed, and a new or re-pointed virtual display takes the sink's size. So the size has to be sent again in a later
DisplayManager traversal: helper `SizeFix` posts `resize(w, h, dpi + 1)` + `resize(w, h, dpi)` 0.3 s and 1.5 s after
`createVirtualDisplay`, after `setSurface` and after each of the app's own `resize` (sent at once, most panels' sizes were lost in the creation traversal). Android 11's `Presentation` also cancels itself whenever its
display's metrics change (YouTube resizes its panels to their views; the log showed "Presentation is being
dismissed"), which leaves the panel empty; `KeepPresentation` ignores that cancel and Impress's release() is
changed to `dismiss()`. The class is rewritten through baksmali/smali (bundled in the OVRPort jar FramePort already
uses). A changed app (any edit site not found exactly once) fails safe: nothing is changed and the check says so.
"""
from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

from ...tools import toolchain
from ..base import ApkContext, Patch, Suggestion, register

CLASS = "Lcom/google/ar/imp/core/scripting/viewtexture/RenderViewToSurfaceTexture;"
CLASS_PATH = "com/google/ar/imp/core/scripting/viewtexture/RenderViewToSurfaceTexture.smali"
VD = "Landroid/hardware/display/VirtualDisplay;"
CREATE = ("Landroid/hardware/display/DisplayManager;->createVirtualDisplay("
          "Ljava/lang/String;IIILandroid/view/Surface;I)" + VD)
HELPER = "Lcom/frameport/impress/SizeFix;"
KEEP = "Lcom/frameport/impress/KeepPresentation;"
DIAG = "Lcom/frameport/impress/Diag;"
PRESENTATION = "Landroid/app/Presentation;"
VIEW = "Landroid/view/View;"
EVENT = "Landroid/view/MotionEvent;"
SB = "Ljava/lang/StringBuilder;"
SCHEDULE = f"{HELPER}->schedule({VD}{VIEW}Ljava/lang/Object;)V"
RENATIVE = f"{CLASS}->fpRenative(I)V"
KEYS = "Lcom/frameport/impress/Keys;"
KEYS_HANDLER = "Lcom/frameport/impress/KeysHandler;"
CARET = "Lcom/frameport/impress/Caret;"
DISPATCH = f"{DIAG}->dispatch({VIEW}{EVENT})V"
GENERIC = f"{DIAG}->generic({VIEW}{EVENT})V"
DIMS = f"{DIAG}->dims(Ljava/lang/Object;II)V"
TAG = "fp_impress"


def _append(sb: str, reg: str, kind: str = "Ljava/lang/String;") -> str:
    return f"    invoke-virtual {{{sb}, {reg}}}, {SB}->append({kind}){SB}\n"


def _text(sb: str, tmp: str, text: str) -> str:
    return f'    const-string {tmp}, "{text}"\n' + _append(sb, tmp)


def _log(tag_reg: str, msg_reg: str) -> str:
    return (f'    const-string {tag_reg}, "{TAG}"\n'
            f"    invoke-static {{{tag_reg}, {msg_reg}}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I\n")


# Changes a panel display's height by one pixel at the first run (0.3 s after the display was created or re-pointed)
# and back at the second (1.5 s), each in its own DisplayManager traversal. 2026-12-07 `dumpsys SurfaceFlinger`:
# every panel that stayed invisible while still taking the pointer (playback bar, skip ad, side panels, sign-in, the
# main page until the user resized it) had `destinationClip=[0 0 1 1]` while its surface had the real size; every
# visible panel, all of which had been resized to a *different* size, had a full destinationClip. Re-sending the same
# size (revisions 1-7: dpi+1 then dpi) fixed the surface size but not that clip, which SurfaceFlinger takes from the
# display bounds only when the display's projection changes. Then the panel's view is laid out and drawn again.
# The app's own resizes (onLayoutChange: YouTube's small/medium/large screen) leave that clip one size behind
# (2026-12-07: display 2513x1767 with destinationClip=[0 0 2028 1426], the picture in the panel's top left), so they
# get the same pair. Only the newest helper of a display acts (`latest`: a resize while an older pair is pending,
# e.g. dragging the panel's size), and the size it re-sends is the view's, which the app sizes the display to.
SIZE_FIX_SMALI = f""".class public final {HELPER}
.super Ljava/lang/Object;
.implements Ljava/lang/Runnable;

.field private final vd:{VD}
.field private final view:{VIEW}
.field private final owner:Ljava/lang/Object;
.field private runs:I
.field private w0:I
.field private h0:I
.field private static latest:Ljava/util/WeakHashMap;

.method private constructor <init>({VD}{VIEW}Ljava/lang/Object;)V
    .registers 4
    invoke-direct {{p0}}, Ljava/lang/Object;-><init>()V
    iput-object p1, p0, {HELPER}->vd:{VD}
    iput-object p2, p0, {HELPER}->view:{VIEW}
    iput-object p3, p0, {HELPER}->owner:Ljava/lang/Object;
    return-void
.end method

.method public static schedule({VD}{VIEW}Ljava/lang/Object;)V
    .registers 7
    if-eqz p0, :done
    :keys_start
    invoke-static {{p1, p2}}, {KEYS}->watch({VIEW}Ljava/lang/Object;)V
    :keys_end
    .catchall {{:keys_start .. :keys_end}} :keys_failed
    :keys_done
    new-instance v0, Landroid/os/Handler;
    invoke-static {{}}, Landroid/os/Looper;->getMainLooper()Landroid/os/Looper;
    move-result-object v1
    invoke-direct {{v0, v1}}, Landroid/os/Handler;-><init>(Landroid/os/Looper;)V
    new-instance v1, {HELPER}
    invoke-direct {{v1, p0, p1, p2}}, {HELPER}-><init>({VD}{VIEW}Ljava/lang/Object;)V
    sget-object v2, {HELPER}->latest:Ljava/util/WeakHashMap;
    if-nez v2, :have_latest
    new-instance v2, Ljava/util/WeakHashMap;
    invoke-direct {{v2}}, Ljava/util/WeakHashMap;-><init>()V
    sput-object v2, {HELPER}->latest:Ljava/util/WeakHashMap;
    :have_latest
    invoke-virtual {{v2, p0, v1}}, Ljava/util/WeakHashMap;->put(Ljava/lang/Object;Ljava/lang/Object;)Ljava/lang/Object;
    const-wide/16 v2, 0x12c
    invoke-virtual {{v0, v1, v2, v3}}, Landroid/os/Handler;->postDelayed(Ljava/lang/Runnable;J)Z
    const-wide/16 v2, 0x5dc
    invoke-virtual {{v0, v1, v2, v3}}, Landroid/os/Handler;->postDelayed(Ljava/lang/Runnable;J)Z
    :done
    return-void
    :keys_failed
    move-exception v0
    const-string v1, "{TAG}"
    const-string v2, "typing bridge failed to load"
    invoke-static {{v1, v2, v0}}, Landroid/util/Log;->w(Ljava/lang/String;Ljava/lang/String;Ljava/lang/Throwable;)I
    goto :keys_done
.end method

.method public run()V
    .registers 13
    :try_start
    iget-object v0, p0, {HELPER}->vd:{VD}
    sget-object v1, {HELPER}->latest:Ljava/util/WeakHashMap;
    if-eqz v1, :end
    invoke-virtual {{v1, v0}}, Ljava/util/WeakHashMap;->get(Ljava/lang/Object;)Ljava/lang/Object;
    move-result-object v1
    if-ne v1, p0, :end
    invoke-virtual {{v0}}, {VD}->getDisplay()Landroid/view/Display;
    move-result-object v1
    if-eqz v1, :end
    new-instance v2, Landroid/util/DisplayMetrics;
    invoke-direct {{v2}}, Landroid/util/DisplayMetrics;-><init>()V
    invoke-virtual {{v1, v2}}, Landroid/view/Display;->getRealMetrics(Landroid/util/DisplayMetrics;)V
    iget v3, v2, Landroid/util/DisplayMetrics;->widthPixels:I
    iget v4, v2, Landroid/util/DisplayMetrics;->heightPixels:I
    iget v5, v2, Landroid/util/DisplayMetrics;->densityDpi:I
    new-instance v7, {SB}
    invoke-direct {{v7}}, {SB}-><init>()V
{_text("v7", "v6", "size re-sent and redrawn: display ")}    invoke-virtual {{v1}}, Landroid/view/Display;->getDisplayId()I
    move-result v6
{_append("v7", "v6", "I")}{_text("v7", "v6", " ")}{_append("v7", "v3", "I")}{_text("v7", "v6", "x")}{_append("v7", "v4", "I")}{_text("v7", "v6", " panel=")}    iget-object v6, p0, {HELPER}->view:{VIEW}
    invoke-static {{v6}}, {DIAG}->describe({VIEW})Ljava/lang/String;
    move-result-object v6
{_append("v7", "v6")}    if-lez v3, :log
    if-lez v4, :log
    iget v6, p0, {HELPER}->runs:I
    add-int/lit8 v6, v6, 0x1
    iput v6, p0, {HELPER}->runs:I
    const/4 v8, 0x1
    if-ne v6, v8, :restore
    iget-object v10, p0, {HELPER}->view:{VIEW}
    if-eqz v10, :sized
    invoke-virtual {{v10}}, {VIEW}->getWidth()I
    move-result v11
    if-lez v11, :sized
    invoke-virtual {{v10}}, {VIEW}->getHeight()I
    move-result v10
    if-lez v10, :sized
    move v3, v11
    move v4, v10
    :sized
    iput v3, p0, {HELPER}->w0:I
    iput v4, p0, {HELPER}->h0:I
    add-int/lit8 v8, v4, 0x1
    invoke-virtual {{v0, v3, v8, v5}}, {VD}->resize(III)V
{_text("v7", "v6", " (height +1)")}    goto :redraw
    :restore
    iget v8, p0, {HELPER}->w0:I
    if-ne v3, v8, :redraw
    iget v8, p0, {HELPER}->h0:I
    add-int/lit8 v9, v8, 0x1
    if-ne v4, v9, :redraw
    invoke-virtual {{v0, v3, v8, v5}}, {VD}->resize(III)V
{_text("v7", "v6", " (height back)")}    :redraw
    iget-object v0, p0, {HELPER}->view:{VIEW}
    if-eqz v0, :log
    invoke-virtual {{v0}}, {VIEW}->requestLayout()V
    invoke-virtual {{v0}}, {VIEW}->invalidate()V
    invoke-virtual {{v0}}, {VIEW}->getRootView(){VIEW}
    move-result-object v0
    invoke-virtual {{v0}}, {VIEW}->invalidate()V
    iget-object v0, p0, {HELPER}->owner:Ljava/lang/Object;
    instance-of v1, v0, {CLASS}
    if-eqz v1, :log
    check-cast v0, {CLASS}
    iget v1, p0, {HELPER}->runs:I
    invoke-virtual {{v0, v1}}, {RENATIVE}
    :log
    invoke-virtual {{v7}}, {SB}->toString()Ljava/lang/String;
    move-result-object v1
{_log("v0", "v1")}    :try_end
    .catchall {{:try_start .. :try_end}} :catch
    :end
    return-void
    :catch
    move-exception v0
    const-string v1, "{TAG}"
    const-string v2, "size not re-sent"
    invoke-static {{v1, v2, v0}}, Landroid/util/Log;->w(Ljava/lang/String;Ljava/lang/String;Ljava/lang/Throwable;)I
    return-void
.end method
"""

# Android 11's Presentation cancels itself when its display's metrics change, which YouTube's own panel resizes do;
# newer Android keeps it. The panel then stayed black. Impress only ends a panel through release(), rewritten to
# dismiss() so it still works.
KEEP_SMALI = f""".class public {KEEP}
.super {PRESENTATION}

.method public constructor <init>(Landroid/content/Context;Landroid/view/Display;)V
    .registers 3
    invoke-direct {{p0, p1, p2}}, {PRESENTATION}-><init>(Landroid/content/Context;Landroid/view/Display;)V
    return-void
.end method

.method public dispatchKeyEvent(Landroid/view/KeyEvent;)Z
    .registers 3
    invoke-static {{p1}}, {KEYS}->key(Landroid/view/KeyEvent;)Z
    move-result v0
    if-eqz v0, :super
    const/4 v0, 0x1
    return v0
    :super
    invoke-super {{p0, p1}}, {PRESENTATION}->dispatchKeyEvent(Landroid/view/KeyEvent;)Z
    move-result v0
    return v0
.end method

.method public cancel()V
    .registers 3
    const-string v0, "{TAG}"
    const-string v1, "kept an Impress panel that a display change would have dismissed"
    invoke-static {{v0, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    return-void
.end method
"""

# Touches Impress hands to a panel view. The Frame's controller ray moves a little between press and release
# (2026-12-06 log: 7-27 px over ~0.3 s), more than Android's touch slop (12 px here), so lists took every click as
# the start of a scroll and nothing was ever clicked. Until the pointer has moved TAP_SLOPS x the touch slop from
# where it went down, moves and the release are reported at the press point; past that the gesture is a drag and
# passes through unchanged. Presses and releases are logged (display, position, what is under the pointer).
# A release outside the panel becomes a cancel: when SteamVR's keyboard opened right after a click in a text field,
# the ray left the panel and YouTube released the press far outside it (2026-12-08: x=-273 y=2917), which a text
# field takes as a selection drag to the end of its text, so the cursor never stayed where the player clicked.
TAP_SLOPS = 4
DIAG_SMALI = f""".class public final {DIAG}
.super Ljava/lang/Object;

.field private static downX:F
.field private static downY:F
.field private static dragging:Z

.method public static dispatch({VIEW}{EVENT})V
    .registers 7
    :try_start
    invoke-virtual {{p1}}, {EVENT}->getActionMasked()I
    move-result v0
    if-nez v0, :not_down
    invoke-virtual {{p1}}, {EVENT}->getX()F
    move-result v1
    sput v1, {DIAG}->downX:F
    invoke-virtual {{p1}}, {EVENT}->getY()F
    move-result v1
    sput v1, {DIAG}->downY:F
    const/4 v1, 0x0
    sput-boolean v1, {DIAG}->dragging:Z
    goto :log
    :not_down
    const/4 v1, 0x1
    if-ne v0, v1, :inside
    invoke-virtual {{p1}}, {EVENT}->getX()F
    move-result v1
    const/4 v2, 0x0
    cmpg-float v3, v1, v2
    if-ltz v3, :outside
    invoke-virtual {{p0}}, {VIEW}->getWidth()I
    move-result v2
    int-to-float v2, v2
    cmpg-float v3, v1, v2
    if-gez v3, :outside
    invoke-virtual {{p1}}, {EVENT}->getY()F
    move-result v1
    const/4 v2, 0x0
    cmpg-float v3, v1, v2
    if-ltz v3, :outside
    invoke-virtual {{p0}}, {VIEW}->getHeight()I
    move-result v2
    int-to-float v2, v2
    cmpg-float v3, v1, v2
    if-gez v3, :outside
    goto :inside
    :outside
    const/4 v1, 0x3
    invoke-virtual {{p1, v1}}, {EVENT}->setAction(I)V
    goto :log
    :inside
    sget-boolean v1, {DIAG}->dragging:Z
    if-nez v1, :log
    invoke-virtual {{p1}}, {EVENT}->getX()F
    move-result v1
    sget v2, {DIAG}->downX:F
    sub-float/2addr v1, v2
    mul-float/2addr v1, v1
    invoke-virtual {{p1}}, {EVENT}->getY()F
    move-result v2
    sget v3, {DIAG}->downY:F
    sub-float/2addr v2, v3
    mul-float/2addr v2, v2
    add-float/2addr v1, v2
    invoke-virtual {{p0}}, {VIEW}->getContext()Landroid/content/Context;
    move-result-object v2
    invoke-static {{v2}}, Landroid/view/ViewConfiguration;->get(Landroid/content/Context;)Landroid/view/ViewConfiguration;
    move-result-object v2
    invoke-virtual {{v2}}, Landroid/view/ViewConfiguration;->getScaledTouchSlop()I
    move-result v2
    mul-int/lit8 v2, v2, {TAP_SLOPS:#x}
    int-to-float v2, v2
    mul-float/2addr v2, v2
    cmpg-float v3, v1, v2
    if-gez v3, :far
    sget v1, {DIAG}->downX:F
    sget v2, {DIAG}->downY:F
    invoke-virtual {{p1, v1, v2}}, {EVENT}->setLocation(FF)V
    goto :log
    :far
    const/4 v1, 0x1
    sput-boolean v1, {DIAG}->dragging:Z
    :log
    const/4 v1, 0x2
    if-eq v0, v1, :try_end
    invoke-static {{p0, p1}}, {DIAG}->log({VIEW}{EVENT})V
    :try_end
    .catchall {{:try_start .. :try_end}} :catch
    :send
    invoke-virtual {{p0, p1}}, {VIEW}->dispatchTouchEvent({EVENT})Z
    :tap_start
    invoke-virtual {{p1}}, {EVENT}->getActionMasked()I
    move-result v0
    const/4 v1, 0x1
    if-ne v0, v1, :tap_end
    invoke-virtual {{p1}}, {EVENT}->getX()F
    move-result v1
    invoke-virtual {{p1}}, {EVENT}->getY()F
    move-result v2
    invoke-static {{p0, v1, v2}}, {KEYS}->tapped({VIEW}FF)V
    :tap_end
    .catchall {{:tap_start .. :tap_end}} :tap_done
    :tap_done
    return-void
    :catch
    move-exception v0
    goto :send
.end method

.method private static log({VIEW}{EVENT})V
    .registers 7
    new-instance v1, {SB}
    invoke-direct {{v1}}, {SB}-><init>()V
{_text("v1", "v2", "touch action=")}    invoke-virtual {{p1}}, {EVENT}->getActionMasked()I
    move-result v0
{_append("v1", "v0", "I")}{_text("v1", "v2", " display=")}    invoke-virtual {{p0}}, {VIEW}->getDisplay()Landroid/view/Display;
    move-result-object v2
    if-eqz v2, :no_display
    invoke-virtual {{v2}}, Landroid/view/Display;->getDisplayId()I
    move-result v2
{_append("v1", "v2", "I")}    :no_display
{_text("v1", "v2", " x=")}    invoke-virtual {{p1}}, {EVENT}->getX()F
    move-result v3
{_append("v1", "v3", "F")}{_text("v1", "v2", " y=")}    invoke-virtual {{p1}}, {EVENT}->getY()F
    move-result v4
{_append("v1", "v4", "F")}{_text("v1", "v2", " view=")}    invoke-virtual {{p0}}, {VIEW}->getWidth()I
    move-result v2
{_append("v1", "v2", "I")}{_text("v1", "v2", "x")}    invoke-virtual {{p0}}, {VIEW}->getHeight()I
    move-result v2
{_append("v1", "v2", "I")}{_text("v1", "v2", " attached=")}    invoke-virtual {{p0}}, {VIEW}->isAttachedToWindow()Z
    move-result v2
{_append("v1", "v2", "Z")}    if-nez v0, :done
{_text("v1", "v2", " hit=")}    invoke-static {{p0, v3, v4}}, {DIAG}->hit({VIEW}FF)Ljava/lang/String;
    move-result-object v2
{_append("v1", "v2")}    :done
    invoke-virtual {{v1}}, {SB}->toString()Ljava/lang/String;
    move-result-object v1
{_log("v0", "v1")}    return-void
.end method

.method private static hit({VIEW}FF)Ljava/lang/String;
    .registers 13
    new-instance v0, {SB}
    invoke-direct {{v0}}, {SB}-><init>()V
    move-object v1, p0
    move v2, p1
    move v3, p2
    const/4 v9, 0x0
    :loop
    invoke-virtual {{v1}}, Ljava/lang/Object;->getClass()Ljava/lang/Class;
    move-result-object v4
    invoke-virtual {{v4}}, Ljava/lang/Class;->getName()Ljava/lang/String;
    move-result-object v4
{_append("v0", "v4")}    invoke-virtual {{v1}}, {VIEW}->getContentDescription()Ljava/lang/CharSequence;
    move-result-object v4
    if-eqz v4, :no_desc
{_text("v0", "v5", "[")}{_append("v0", "v4", "Ljava/lang/CharSequence;")}{_text("v0", "v5", "]")}    :no_desc
    instance-of v4, v1, Landroid/widget/TextView;
    if-eqz v4, :no_text
    move-object v4, v1
    check-cast v4, Landroid/widget/TextView;
    invoke-virtual {{v4}}, Landroid/widget/TextView;->getText()Ljava/lang/CharSequence;
    move-result-object v4
{_text("v0", "v5", "'")}{_append("v0", "v4", "Ljava/lang/CharSequence;")}{_text("v0", "v5", "'")}    :no_text
    instance-of v4, v1, Landroid/view/ViewGroup;
    if-eqz v4, :done
{_text("v0", "v5", " > ")}    check-cast v1, Landroid/view/ViewGroup;
    invoke-virtual {{v1}}, Landroid/view/ViewGroup;->getChildCount()I
    move-result v4
    :child
    add-int/lit8 v4, v4, -0x1
    if-ltz v4, :done
    invoke-virtual {{v1, v4}}, Landroid/view/ViewGroup;->getChildAt(I){VIEW}
    move-result-object v5
    if-eqz v5, :child
    invoke-virtual {{v5}}, {VIEW}->getVisibility()I
    move-result v6
    if-nez v6, :child
    invoke-virtual {{v1}}, {VIEW}->getScrollX()I
    move-result v6
    int-to-float v6, v6
    add-float v7, v2, v6
    invoke-virtual {{v5}}, {VIEW}->getLeft()I
    move-result v6
    int-to-float v6, v6
    sub-float/2addr v7, v6
    invoke-virtual {{v1}}, {VIEW}->getScrollY()I
    move-result v6
    int-to-float v6, v6
    add-float v8, v3, v6
    invoke-virtual {{v5}}, {VIEW}->getTop()I
    move-result v6
    int-to-float v6, v6
    sub-float/2addr v8, v6
    cmpg-float v6, v7, v9
    if-ltz v6, :child
    cmpg-float v6, v8, v9
    if-ltz v6, :child
    invoke-virtual {{v5}}, {VIEW}->getWidth()I
    move-result v6
    int-to-float v6, v6
    cmpg-float v6, v7, v6
    if-gez v6, :child
    invoke-virtual {{v5}}, {VIEW}->getHeight()I
    move-result v6
    int-to-float v6, v6
    cmpg-float v6, v8, v6
    if-gez v6, :child
    move-object v1, v5
    move v2, v7
    move v3, v8
    goto :loop
    :done
    invoke-virtual {{v0}}, {SB}->toString()Ljava/lang/String;
    move-result-object v0
    return-object v0
.end method
.method public static generic({VIEW}{EVENT})V
    .registers 8
    invoke-virtual {{p0, p1}}, {VIEW}->dispatchGenericMotionEvent({EVENT})Z
    move-result v0
    :try_start
    invoke-virtual {{p1}}, {EVENT}->getActionMasked()I
    move-result v1
    const/16 v2, 0x8
    if-ne v1, v2, :try_end
    new-instance v1, {SB}
    invoke-direct {{v1}}, {SB}-><init>()V
{_text("v1", "v2", "scroll display=")}    invoke-virtual {{p0}}, {VIEW}->getDisplay()Landroid/view/Display;
    move-result-object v2
    if-eqz v2, :no_display
    invoke-virtual {{v2}}, Landroid/view/Display;->getDisplayId()I
    move-result v2
{_append("v1", "v2", "I")}    :no_display
{_text("v1", "v2", " x=")}    invoke-virtual {{p1}}, {EVENT}->getX()F
    move-result v3
{_append("v1", "v3", "F")}{_text("v1", "v2", " y=")}    invoke-virtual {{p1}}, {EVENT}->getY()F
    move-result v4
{_append("v1", "v4", "F")}{_text("v1", "v2", " v=")}    const/16 v2, 0x9
    invoke-virtual {{p1, v2}}, {EVENT}->getAxisValue(I)F
    move-result v2
{_append("v1", "v2", "F")}{_text("v1", "v2", " h=")}    const/16 v2, 0xa
    invoke-virtual {{p1, v2}}, {EVENT}->getAxisValue(I)F
    move-result v2
{_append("v1", "v2", "F")}{_text("v1", "v2", " src=")}    invoke-virtual {{p1}}, {EVENT}->getSource()I
    move-result v2
{_append("v1", "v2", "I")}{_text("v1", "v2", " handled=")}{_append("v1", "v0", "Z")}{_text("v1", "v2", " hit=")}    invoke-static {{p0, v3, v4}}, {DIAG}->hit({VIEW}FF)Ljava/lang/String;
    move-result-object v2
{_append("v1", "v2")}    invoke-virtual {{v1}}, {SB}->toString()Ljava/lang/String;
    move-result-object v1
{_log("v2", "v1")}    :try_end
    .catchall {{:try_start .. :try_end}} :catch
    return-void
    :catch
    move-exception v1
    return-void
.end method

.method public static dims(Ljava/lang/Object;II)V
    .registers 8
    :try_start
    new-instance v0, {SB}
    invoke-direct {{v0}}, {SB}-><init>()V
{_text("v0", "v1", "native panel size ")}{_append("v0", "p1", "I")}{_text("v0", "v1", "x")}{_append("v0", "p2", "I")}{_text("v0", "v1", " panel=")}    invoke-virtual {{p0}}, Ljava/lang/Object;->getClass()Ljava/lang/Class;
    move-result-object v1
    const-string v2, "view"
    invoke-virtual {{v1, v2}}, Ljava/lang/Class;->getDeclaredField(Ljava/lang/String;)Ljava/lang/reflect/Field;
    move-result-object v1
    const/4 v2, 0x1
    invoke-virtual {{v1, v2}}, Ljava/lang/reflect/Field;->setAccessible(Z)V
    invoke-virtual {{v1, p0}}, Ljava/lang/reflect/Field;->get(Ljava/lang/Object;)Ljava/lang/Object;
    move-result-object v1
    check-cast v1, {VIEW}
    invoke-static {{v1}}, {DIAG}->describe({VIEW})Ljava/lang/String;
    move-result-object v2
{_append("v0", "v2")}{_text("v0", "v2", " view=")}    invoke-virtual {{v1}}, {VIEW}->getWidth()I
    move-result v2
{_append("v0", "v2", "I")}{_text("v0", "v2", "x")}    invoke-virtual {{v1}}, {VIEW}->getHeight()I
    move-result v2
{_append("v0", "v2", "I")}    invoke-virtual {{v0}}, {SB}->toString()Ljava/lang/String;
    move-result-object v0
{_log("v1", "v0")}    :try_end
    .catchall {{:try_start .. :try_end}} :catch
    return-void
    :catch
    move-exception v0
    return-void
.end method

# "@<hash>" + up to three resource names of the panel's views (preorder), to tell panels apart in the log
.method public static describe({VIEW})Ljava/lang/String;
    .registers 10
    new-instance v0, {SB}
    invoke-direct {{v0}}, {SB}-><init>()V
    if-eqz p0, :done
    :try_start
{_text("v0", "v1", "@")}    invoke-static {{p0}}, Ljava/lang/System;->identityHashCode(Ljava/lang/Object;)I
    move-result v1
    invoke-static {{v1}}, Ljava/lang/Integer;->toHexString(I)Ljava/lang/String;
    move-result-object v1
{_append("v0", "v1")}    new-instance v1, Ljava/util/ArrayDeque;
    invoke-direct {{v1}}, Ljava/util/ArrayDeque;-><init>()V
    invoke-virtual {{v1, p0}}, Ljava/util/ArrayDeque;->push(Ljava/lang/Object;)V
    const/4 v2, 0x0
    const/4 v3, 0x0
    :loop
    invoke-virtual {{v1}}, Ljava/util/ArrayDeque;->isEmpty()Z
    move-result v4
    if-nez v4, :try_end
    const/4 v4, 0x3
    if-ge v2, v4, :try_end
    const/16 v4, 0xc8
    if-ge v3, v4, :try_end
    add-int/lit8 v3, v3, 0x1
    invoke-virtual {{v1}}, Ljava/util/ArrayDeque;->pop()Ljava/lang/Object;
    move-result-object v4
    check-cast v4, {VIEW}
    invoke-virtual {{v4}}, {VIEW}->getId()I
    move-result v5
    const/4 v6, -0x1
    if-eq v5, v6, :children
    invoke-virtual {{v4}}, {VIEW}->getResources()Landroid/content/res/Resources;
    move-result-object v6
    invoke-virtual {{v6, v5}}, Landroid/content/res/Resources;->getResourceEntryName(I)Ljava/lang/String;
    move-result-object v6
    const-string v7, "content"
    invoke-virtual {{v7, v6}}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
    move-result v7
    if-nez v7, :children
    const-string v7, "action_mode_bar_stub"
    invoke-virtual {{v7, v6}}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
    move-result v7
    if-nez v7, :children
{_text("v0", "v7", " ")}{_append("v0", "v6")}    add-int/lit8 v2, v2, 0x1
    :children
    instance-of v5, v4, Landroid/view/ViewGroup;
    if-eqz v5, :loop
    check-cast v4, Landroid/view/ViewGroup;
    invoke-virtual {{v4}}, Landroid/view/ViewGroup;->getChildCount()I
    move-result v5
    :push
    add-int/lit8 v5, v5, -0x1
    if-ltz v5, :loop
    invoke-virtual {{v4, v5}}, Landroid/view/ViewGroup;->getChildAt(I){VIEW}
    move-result-object v6
    if-eqz v6, :push
    invoke-virtual {{v1, v6}}, Ljava/util/ArrayDeque;->push(Ljava/lang/Object;)V
    goto :push
    :try_end
    .catchall {{:try_start .. :try_end}} :catch
    :done
    invoke-virtual {{v0}}, {SB}->toString()Ljava/lang/String;
    move-result-object v0
    return-object v0
    :catch
    move-exception v1
    goto :done
.end method
"""

# Typing into the panels. Lepton's Android has no input method, and the text fields sit on hidden displays whose
# windows never get key focus, so a hardware keyboard (FramePort's "Type on Frame", Steam's keyboard where it reaches
# the app) typed nothing (2026-12-06: "Display ID mismatch" from InputMethodManager on the search box). Keys sends
# typing keys that reach the activity's window (a Window.Callback proxy) or a panel's own window (KeepPresentation)
# to the focused text field of a shown panel; Enter runs the field's action (search) when it has one. Keys that no
# field takes go on as before. Only whether a key reached the bridge is logged, never which key.
KEY_CODES = (21, 22, 61, 62, 66, 67, 112, 122, 123, 160)  # arrows, tab, space, enter, delete, home/end, numpad enter
KEYS_SMALI = f""".class public final {KEYS}
.super Ljava/lang/Object;
.implements Landroid/view/ViewTreeObserver$OnGlobalFocusChangeListener;

.method public constructor <init>()V
    .registers 1
    invoke-direct {{p0}}, Ljava/lang/Object;-><init>()V
    return-void
.end method

# A text field of a panel got focus: asks FramePort's launcher (it watches the log for this line) to open
# Steam's on-screen keyboard, as an input method would open itself.
.method public onGlobalFocusChanged({VIEW}{VIEW})V
    .registers 5
    if-eqz p2, :done
    invoke-virtual {{p2}}, {VIEW}->onCheckIsTextEditor()Z
    move-result v0
    if-eqz v0, :done
    const-string v0, "fp_keyboard"
    const-string v1, "open"
    invoke-static {{v0, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    :done
    return-void
.end method

# A tap released on the text field that already has focus (the player closed the keyboard and taps the field
# again: no focus change) asks for the keyboard too. x/y are in the panel view's coordinates.
.method public static tapped({VIEW}FF)V
    .registers 10
    invoke-virtual {{p0}}, {VIEW}->findFocus(){VIEW}
    move-result-object v0
    if-eqz v0, :done
    invoke-virtual {{v0}}, {VIEW}->onCheckIsTextEditor()Z
    move-result v1
    if-eqz v1, :done
    const/4 v1, 0x2
    new-array v1, v1, [I
    invoke-virtual {{v0, v1}}, {VIEW}->getLocationInWindow([I)V
    const/4 v2, 0x2
    new-array v2, v2, [I
    invoke-virtual {{p0, v2}}, {VIEW}->getLocationInWindow([I)V
    const/4 v3, 0x0
    aget v4, v1, v3
    aget v5, v2, v3
    sub-int/2addr v4, v5
    int-to-float v4, v4
    sub-float v4, p1, v4
    const/4 v3, 0x1
    aget v5, v1, v3
    aget v6, v2, v3
    sub-int/2addr v5, v6
    int-to-float v5, v5
    sub-float v5, p2, v5
    const/4 v6, 0x0
    cmpg-float v1, v4, v6
    if-ltz v1, :done
    invoke-virtual {{v0}}, {VIEW}->getWidth()I
    move-result v1
    int-to-float v1, v1
    cmpg-float v1, v4, v1
    if-gez v1, :done
    cmpg-float v1, v5, v6
    if-ltz v1, :done
    invoke-virtual {{v0}}, {VIEW}->getHeight()I
    move-result v1
    int-to-float v1, v1
    cmpg-float v1, v5, v1
    if-gez v1, :done
    const-string v1, "fp_keyboard"
    const-string v2, "open"
    invoke-static {{v1, v2}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    instance-of v1, v0, Landroid/widget/EditText;
    if-eqz v1, :done
    :try_start
    invoke-static {{v0, v4, v5}}, {CARET}->place({VIEW}FF)V
    :try_end
    .catchall {{:try_start .. :try_end}} :done
    :done
    return-void
.end method

.field private static views:Ljava/util/WeakHashMap;
.field private static logged:I
.field private static warned:Z

# The activities of this process from ActivityThread (greylisted fields, read by reflection): Impress's panel
# views and its own context are not created from the activity, so the context chain may not lead to it.
.method private static fromThread()Z
    .registers 8
    :try_start
    const-string v0, "android.app.ActivityThread"
    invoke-static {{v0}}, Ljava/lang/Class;->forName(Ljava/lang/String;)Ljava/lang/Class;
    move-result-object v0
    const-string v1, "currentActivityThread"
    const/4 v2, 0x0
    new-array v3, v2, [Ljava/lang/Class;
    invoke-virtual {{v0, v1, v3}}, Ljava/lang/Class;->getMethod(Ljava/lang/String;[Ljava/lang/Class;)Ljava/lang/reflect/Method;
    move-result-object v1
    new-array v3, v2, [Ljava/lang/Object;
    const/4 v4, 0x0
    invoke-virtual {{v1, v4, v3}}, Ljava/lang/reflect/Method;->invoke(Ljava/lang/Object;[Ljava/lang/Object;)Ljava/lang/Object;
    move-result-object v1
    if-eqz v1, :no
    const-string v3, "mActivities"
    invoke-virtual {{v0, v3}}, Ljava/lang/Class;->getDeclaredField(Ljava/lang/String;)Ljava/lang/reflect/Field;
    move-result-object v0
    const/4 v3, 0x1
    invoke-virtual {{v0, v3}}, Ljava/lang/reflect/Field;->setAccessible(Z)V
    invoke-virtual {{v0, v1}}, Ljava/lang/reflect/Field;->get(Ljava/lang/Object;)Ljava/lang/Object;
    move-result-object v0
    instance-of v1, v0, Ljava/util/Map;
    if-eqz v1, :no
    check-cast v0, Ljava/util/Map;
    invoke-interface {{v0}}, Ljava/util/Map;->values()Ljava/util/Collection;
    move-result-object v0
    invoke-interface {{v0}}, Ljava/util/Collection;->iterator()Ljava/util/Iterator;
    move-result-object v0
    :next
    invoke-interface {{v0}}, Ljava/util/Iterator;->hasNext()Z
    move-result v1
    if-eqz v1, :no
    invoke-interface {{v0}}, Ljava/util/Iterator;->next()Ljava/lang/Object;
    move-result-object v1
    if-eqz v1, :next
    invoke-virtual {{v1}}, Ljava/lang/Object;->getClass()Ljava/lang/Class;
    move-result-object v3
    const-string v5, "activity"
    invoke-virtual {{v3, v5}}, Ljava/lang/Class;->getDeclaredField(Ljava/lang/String;)Ljava/lang/reflect/Field;
    move-result-object v3
    const/4 v5, 0x1
    invoke-virtual {{v3, v5}}, Ljava/lang/reflect/Field;->setAccessible(Z)V
    invoke-virtual {{v3, v1}}, Ljava/lang/reflect/Field;->get(Ljava/lang/Object;)Ljava/lang/Object;
    move-result-object v1
    instance-of v3, v1, Landroid/content/Context;
    if-eqz v3, :next
    check-cast v1, Landroid/content/Context;
    invoke-static {{v1}}, {KEYS}->hook(Landroid/content/Context;)Z
    move-result v1
    if-eqz v1, :next
    const/4 v0, 0x1
    return v0
    :try_end
    .catchall {{:try_start .. :try_end}} :catch
    :no
    const/4 v0, 0x0
    return v0
    :catch
    move-exception v0
    const-string v1, "{TAG}"
    const-string v2, "typing bridge: activities not readable"
    invoke-static {{v1, v2, v0}}, Landroid/util/Log;->w(Ljava/lang/String;Ljava/lang/String;Ljava/lang/Throwable;)I
    const/4 v0, 0x0
    return v0
.end method

.method public static watch({VIEW}Ljava/lang/Object;)V
    .registers 5
    :try_start
    if-eqz p0, :end
    sget-object v0, {KEYS}->views:Ljava/util/WeakHashMap;
    if-nez v0, :have
    new-instance v0, Ljava/util/WeakHashMap;
    invoke-direct {{v0}}, Ljava/util/WeakHashMap;-><init>()V
    sput-object v0, {KEYS}->views:Ljava/util/WeakHashMap;
    :have
    sget-object v1, Ljava/lang/Boolean;->TRUE:Ljava/lang/Boolean;
    invoke-virtual {{v0, p0, v1}}, Ljava/util/WeakHashMap;->put(Ljava/lang/Object;Ljava/lang/Object;)Ljava/lang/Object;
    move-result-object v0
    if-nez v0, :seen
    invoke-virtual {{p0}}, {VIEW}->getViewTreeObserver()Landroid/view/ViewTreeObserver;
    move-result-object v0
    new-instance v1, {KEYS}
    invoke-direct {{v1}}, {KEYS}-><init>()V
    invoke-virtual {{v0, v1}}, Landroid/view/ViewTreeObserver;->addOnGlobalFocusChangeListener(Landroid/view/ViewTreeObserver$OnGlobalFocusChangeListener;)V
    :seen
    invoke-virtual {{p0}}, {VIEW}->getContext()Landroid/content/Context;
    move-result-object v0
    invoke-static {{v0}}, {KEYS}->hook(Landroid/content/Context;)Z
    move-result v1
    if-nez v1, :end
    instance-of v1, p1, {CLASS}
    if-eqz v1, :end
    check-cast p1, {CLASS}
    invoke-virtual {{p1}}, {CLASS}->fpContext()Landroid/content/Context;
    move-result-object v0
    invoke-static {{v0}}, {KEYS}->hook(Landroid/content/Context;)Z
    move-result v1
    if-nez v1, :end
    invoke-static {{}}, {KEYS}->fromThread()Z
    move-result v1
    if-nez v1, :end
    sget-boolean v1, {KEYS}->warned:Z
    if-nez v1, :end
    const/4 v1, 0x1
    sput-boolean v1, {KEYS}->warned:Z
    new-instance v1, {SB}
    invoke-direct {{v1}}, {SB}-><init>()V
    const-string v2, "typing bridge: no activity found from the panel's context "
    invoke-virtual {{v1, v2}}, {SB}->append(Ljava/lang/String;){SB}
    invoke-virtual {{v1, v0}}, {SB}->append(Ljava/lang/Object;){SB}
    invoke-virtual {{v1}}, {SB}->toString()Ljava/lang/String;
    move-result-object v1
    const-string v2, "{TAG}"
    invoke-static {{v2, v1}}, Landroid/util/Log;->w(Ljava/lang/String;Ljava/lang/String;)I
    :try_end
    .catchall {{:try_start .. :try_end}} :catch
    :end
    return-void
    :catch
    move-exception v0
    const-string v1, "{TAG}"
    const-string v2, "typing bridge not set up"
    invoke-static {{v1, v2, v0}}, Landroid/util/Log;->w(Ljava/lang/String;Ljava/lang/String;Ljava/lang/Throwable;)I
    return-void
.end method

.method private static hook(Landroid/content/Context;)Z
    .registers 8
    :loop
    if-eqz p0, :no
    instance-of v0, p0, Landroid/app/Activity;
    if-nez v0, :act
    instance-of v0, p0, Landroid/content/ContextWrapper;
    if-eqz v0, :no
    check-cast p0, Landroid/content/ContextWrapper;
    invoke-virtual {{p0}}, Landroid/content/ContextWrapper;->getBaseContext()Landroid/content/Context;
    move-result-object p0
    goto :loop
    :act
    check-cast p0, Landroid/app/Activity;
    invoke-virtual {{p0}}, Landroid/app/Activity;->getWindow()Landroid/view/Window;
    move-result-object v0
    if-eqz v0, :no
    invoke-virtual {{v0}}, Landroid/view/Window;->getCallback()Landroid/view/Window$Callback;
    move-result-object v1
    if-eqz v1, :no
    instance-of v2, v1, Ljava/lang/reflect/Proxy;
    if-eqz v2, :wrap
    invoke-static {{v1}}, Ljava/lang/reflect/Proxy;->getInvocationHandler(Ljava/lang/Object;)Ljava/lang/reflect/InvocationHandler;
    move-result-object v2
    instance-of v2, v2, {KEYS_HANDLER}
    if-nez v2, :yes
    :wrap
    new-instance v2, {KEYS_HANDLER}
    invoke-direct {{v2, v1}}, {KEYS_HANDLER}-><init>(Ljava/lang/Object;)V
    const-class v3, {KEYS}
    invoke-virtual {{v3}}, Ljava/lang/Class;->getClassLoader()Ljava/lang/ClassLoader;
    move-result-object v3
    const/4 v4, 0x1
    new-array v4, v4, [Ljava/lang/Class;
    const/4 v5, 0x0
    const-class v6, Landroid/view/Window$Callback;
    aput-object v6, v4, v5
    invoke-static {{v3, v4, v2}}, Ljava/lang/reflect/Proxy;->newProxyInstance(Ljava/lang/ClassLoader;[Ljava/lang/Class;Ljava/lang/reflect/InvocationHandler;)Ljava/lang/Object;
    move-result-object v2
    check-cast v2, Landroid/view/Window$Callback;
    invoke-virtual {{v0, v2}}, Landroid/view/Window;->setCallback(Landroid/view/Window$Callback;)V
    const-string v0, "{TAG}"
    const-string v1, "typing bridge on: keyboard keys go to the focused text field of a panel"
    invoke-static {{v0, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    :yes
    const/4 v0, 0x1
    return v0
    :no
    const/4 v0, 0x0
    return v0
.end method

.method private static editor(){VIEW}
    .registers 4
    sget-object v0, {KEYS}->views:Ljava/util/WeakHashMap;
    if-eqz v0, :none
    invoke-virtual {{v0}}, Ljava/util/WeakHashMap;->keySet()Ljava/util/Set;
    move-result-object v0
    invoke-interface {{v0}}, Ljava/util/Set;->iterator()Ljava/util/Iterator;
    move-result-object v0
    :next
    invoke-interface {{v0}}, Ljava/util/Iterator;->hasNext()Z
    move-result v1
    if-eqz v1, :none
    invoke-interface {{v0}}, Ljava/util/Iterator;->next()Ljava/lang/Object;
    move-result-object v1
    if-eqz v1, :next
    check-cast v1, {VIEW}
    invoke-virtual {{v1}}, {VIEW}->getRootView(){VIEW}
    move-result-object v1
    invoke-virtual {{v1}}, {VIEW}->findFocus(){VIEW}
    move-result-object v1
    if-eqz v1, :next
    invoke-virtual {{v1}}, {VIEW}->onCheckIsTextEditor()Z
    move-result v2
    if-eqz v2, :next
    invoke-virtual {{v1}}, {VIEW}->isShown()Z
    move-result v2
    if-eqz v2, :next
    return-object v1
    :none
    const/4 v0, 0x0
    return-object v0
.end method

.method private static note(Ljava/lang/String;)V
    .registers 4
    sget v0, {KEYS}->logged:I
    const/16 v1, 0x8
    if-ge v0, v1, :done
    add-int/lit8 v0, v0, 0x1
    sput v0, {KEYS}->logged:I
    const-string v1, "{TAG}"
    invoke-static {{v1, p0}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    :done
    return-void
.end method

.method public static key(Landroid/view/KeyEvent;)Z
    .registers 7
    :try_start
    if-eqz p0, :no
    invoke-virtual {{p0}}, Landroid/view/KeyEvent;->getKeyCode()I
    move-result v0
    invoke-virtual {{p0}}, Landroid/view/KeyEvent;->isPrintingKey()Z
    move-result v1
    if-nez v1, :typing
    sparse-switch v0, :codes
    goto :no
    :typing
    invoke-static {{}}, {KEYS}->editor(){VIEW}
    move-result-object v1
    if-nez v1, :found
    const-string v2, "a typing key reached the app, but no text field of a panel has focus"
    invoke-static {{v2}}, {KEYS}->note(Ljava/lang/String;)V
    goto :no
    :found
    const/16 v2, 0x42
    if-eq v0, v2, :enter
    const/16 v2, 0xa0
    if-eq v0, v2, :enter
    :send
    invoke-virtual {{v1, p0}}, {VIEW}->dispatchKeyEvent(Landroid/view/KeyEvent;)Z
    move-result v2
    if-eqz v2, :no
    const-string v2, "a typing key went to the focused text field"
    invoke-static {{v2}}, {KEYS}->note(Ljava/lang/String;)V
    goto :yes
    :enter
    instance-of v2, v1, Landroid/widget/TextView;
    if-eqz v2, :send
    move-object v3, v1
    check-cast v3, Landroid/widget/TextView;
    invoke-virtual {{v3}}, Landroid/widget/TextView;->getImeOptions()I
    move-result v4
    and-int/lit16 v4, v4, 0xff
    const/4 v5, 0x1
    if-le v4, v5, :send
    invoke-virtual {{p0}}, Landroid/view/KeyEvent;->getAction()I
    move-result v5
    if-nez v5, :yes
    invoke-virtual {{v3, v4}}, Landroid/widget/TextView;->onEditorAction(I)V
    const-string v2, "Enter ran the text field's action"
    invoke-static {{v2}}, {KEYS}->note(Ljava/lang/String;)V
    :yes
    const/4 v0, 0x1
    return v0
    :try_end
    .catchall {{:try_start .. :try_end}} :catch
    :no
    const/4 v0, 0x0
    return v0
    :catch
    move-exception v0
    const/4 v0, 0x0
    return v0
    :codes
    .sparse-switch
{"".join(f"        {c:#x} -> :typing{chr(10)}" for c in KEY_CODES)}    .end sparse-switch
.end method
"""

KEYS_HANDLER_SMALI = f""".class public final {KEYS_HANDLER}
.super Ljava/lang/Object;
.implements Ljava/lang/reflect/InvocationHandler;

.field private final original:Ljava/lang/Object;

.method public constructor <init>(Ljava/lang/Object;)V
    .registers 2
    invoke-direct {{p0}}, Ljava/lang/Object;-><init>()V
    iput-object p1, p0, {KEYS_HANDLER}->original:Ljava/lang/Object;
    return-void
.end method

.method public invoke(Ljava/lang/Object;Ljava/lang/reflect/Method;[Ljava/lang/Object;)Ljava/lang/Object;
    .registers 7
    invoke-virtual {{p2}}, Ljava/lang/reflect/Method;->getName()Ljava/lang/String;
    move-result-object v0
    const-string v1, "dispatchKeyEvent"
    invoke-virtual {{v1, v0}}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
    move-result v1
    if-eqz v1, :pass
    if-eqz p3, :pass
    array-length v1, p3
    if-eqz v1, :pass
    const/4 v1, 0x0
    aget-object v1, p3, v1
    instance-of v2, v1, Landroid/view/KeyEvent;
    if-eqz v2, :pass
    check-cast v1, Landroid/view/KeyEvent;
    invoke-static {{v1}}, {KEYS}->key(Landroid/view/KeyEvent;)Z
    move-result v1
    if-eqz v1, :pass
    sget-object v0, Ljava/lang/Boolean;->TRUE:Ljava/lang/Boolean;
    return-object v0
    :pass
    iget-object v0, p0, {KEYS_HANDLER}->original:Ljava/lang/Object;
    :try_start
    invoke-virtual {{p2, v0, p3}}, Ljava/lang/reflect/Method;->invoke(Ljava/lang/Object;[Ljava/lang/Object;)Ljava/lang/Object;
    move-result-object v0
    :try_end
    .catch Ljava/lang/reflect/InvocationTargetException; {{:try_start .. :try_end}} :wrapped
    return-object v0
    :wrapped
    move-exception v0
    invoke-virtual {{v0}}, Ljava/lang/reflect/InvocationTargetException;->getCause()Ljava/lang/Throwable;
    move-result-object v1
    if-eqz v1, :raw
    throw v1
    :raw
    throw v0
.end method
"""

# Puts the text cursor where the player clicked in a text field: the offset under the click, set at once and again
# 0.4 s and 1.5 s later, as SteamVR's keyboard opening after the click took the cursor back to the end of the text
# (2026-12-08: clicks released inside the field, cursor still at the end). A later run does nothing once the text
# changed (the player typed) or the cursor is already there; a run that moves it logs where it was.
CARET_SMALI = f""".class public final {CARET}
.super Ljava/lang/Object;
.implements Ljava/lang/Runnable;

.field private final view:Landroid/widget/EditText;
.field private final offset:I
.field private final length:I

.method public constructor <init>(Landroid/widget/EditText;II)V
    .registers 4
    invoke-direct {{p0}}, Ljava/lang/Object;-><init>()V
    iput-object p1, p0, {CARET}->view:Landroid/widget/EditText;
    iput p2, p0, {CARET}->offset:I
    iput p3, p0, {CARET}->length:I
    return-void
.end method

.method public static place({VIEW}FF)V
    .registers 8
    check-cast p0, Landroid/widget/EditText;
    invoke-virtual {{p0, p1, p2}}, Landroid/widget/TextView;->getOffsetForPosition(FF)I
    move-result v0
    if-ltz v0, :done
    invoke-virtual {{p0}}, Landroid/widget/TextView;->length()I
    move-result v1
    if-gt v0, v1, :done
    new-instance v2, {CARET}
    invoke-direct {{v2, p0, v0, v1}}, {CARET}-><init>(Landroid/widget/EditText;II)V
    invoke-virtual {{v2}}, {CARET}->run()V
    const-wide/16 v3, 0x190
    invoke-virtual {{p0, v2, v3, v4}}, {VIEW}->postDelayed(Ljava/lang/Runnable;J)Z
    const-wide/16 v3, 0x5dc
    invoke-virtual {{p0, v2, v3, v4}}, {VIEW}->postDelayed(Ljava/lang/Runnable;J)Z
    :done
    return-void
.end method

.method public run()V
    .registers 6
    :try_start
    iget-object v0, p0, {CARET}->view:Landroid/widget/EditText;
    invoke-virtual {{v0}}, Landroid/widget/TextView;->length()I
    move-result v1
    iget v2, p0, {CARET}->length:I
    if-ne v1, v2, :done
    invoke-virtual {{v0}}, Landroid/widget/TextView;->getSelectionStart()I
    move-result v1
    iget v2, p0, {CARET}->offset:I
    if-eq v1, v2, :done
    invoke-virtual {{v0, v2}}, Landroid/widget/EditText;->setSelection(I)V
    new-instance v3, {SB}
    invoke-direct {{v3}}, {SB}-><init>()V
{_text("v3", "v4", "text cursor put at ")}{_append("v3", "v2", "I")}{_text("v3", "v4", " where the player clicked (was ")}{_append("v3", "v1", "I")}{_text("v3", "v4", ")")}    invoke-virtual {{v3}}, {SB}->toString()Ljava/lang/String;
    move-result-object v3
{_log("v4", "v3")}    :try_end
    .catchall {{:try_start .. :try_end}} :done
    :done
    return-void
.end method
"""
# YouTube 1.92 draws its main page ("//BROWSE") through RenderViewToOpenXr: its own OpenXR swapchain, composited
# as a separate layer that Quest depth-sorts against the scene with XR_FB_composition_layer_depth_test. The Frame's
# runtime has no such extension, so that layer covered every panel of the scene (the sign-in pop-up stayed hidden
# behind it while taking the pointer) and went black after a dialog closed. YouTube still attaches
# Reels through AndroidViewTextureApi, inside the scene, when depth testing is unavailable; the main page gets the
# same: the static factory that builds RenderViewToOpenXr attaches the view through YouTube's texture-path method
# instead, with the AndroidViewTextureApi the activity created last (Panels.api, set by its constructor). Everything
# is found by unobfuscated class names and method shapes; when anything doesn't match, nothing changes.
DIRECT = "Lcom/google/android/apps/youtube/vr/impress/RenderViewToOpenXr;"
TEXTURE_API = "Lcom/google/ar/imp/core/scripting/viewtexture/AndroidViewTextureApi;"
PANELS = "Lcom/frameport/impress/Panels;"
FUTURE = "Lcom/google/common/util/concurrent/ListenableFuture;"
NODE = "Lcom/google/ar/imp/core/scripting/Node;"
PANELS_SMALI = f""".class public final {PANELS}
.super Ljava/lang/Object;

.field public static volatile api:{TEXTURE_API}
"""
_DIRECT_FACTORY = re.compile(
    r"\.method public static (?P<name>[\w$]+)\(Lcom/google/ar/imp/view/View;(?P<host>L[^;]+;)" + re.escape(NODE)
    + r"Landroid/view/View;IILjava/lang/Float;\)" + re.escape(FUTURE) + r"\n(?P<body>.*?)\.end method", re.S)
_REGISTERS = re.compile(r"^([ \t]*)\.registers (\d+)\n", re.M)


def _texture_attach(text: str, host: str) -> str | None:
    """YouTube's texture-path attach method in the same class: (AndroidViewTextureApi, Node, View, Integer width,
    Integer height, Float corner radius, Integer blend priority, host) -> ListenableFuture."""
    sig = (f"({TEXTURE_API}{NODE}Landroid/view/View;Ljava/lang/Integer;Ljava/lang/Integer;Ljava/lang/Float;"
           f"Ljava/lang/Integer;{host}){FUTURE}")
    names = re.findall(r"\.method public static ([\w$]+)" + re.escape(sig) + r"\n", text)
    return f"{names[0]}{sig}" if len(names) == 1 else None


def patch_direct_smali(text: str) -> str | None:
    """The class with its RenderViewToOpenXr factory sending views through the texture path, or None."""
    if PANELS in text:
        return None
    cls = re.search(r"^\.class [^\n]*?(L[^;\s]+;)$", text, re.M)
    factories = [m for m in _DIRECT_FACTORY.finditer(text) if f"new-instance" in m["body"]
                 and re.search(r"new-instance [vp]\d+, " + re.escape(DIRECT), m["body"])]
    if not cls or len(factories) != 1:
        return None
    m = factories[0]
    attach = _texture_attach(text, m["host"])
    # the factory's own result mapping and future transform (its last lines), reused for the texture path's future
    mapping = re.findall(r"invoke-direct \{[vp]\d+, [vp]\d+, [vp]\d+, [vp]\d+, [vp]\d+\}, (L[^;]+;)-><init>"
                         r"\(Ljava/lang/Object;Ljava/lang/Object;Ljava/lang/Object;I\)V", m["body"])
    transform = re.findall(r"invoke-static \{[vp]\d+, [vp]\d+, [vp]\d+\}, (L[^;]+;->[\w$]+\(" + re.escape(FUTURE)
                           + r"L[^;]+;Ljava/util/concurrent/Executor;\)" + re.escape(FUTURE) + r")", m["body"])
    regs = _REGISTERS.search(m["body"])
    if not attach or len(mapping) != 1 or len(transform) != 1 or not regs:
        return None
    total = int(regs.group(2))
    params = 7  # static: View, host, Node, View, int, int, Float
    if total - params < 8 or total > 16:  # v0-v7 for the range call; p registers must stay 4-bit
        if total > 16:
            return None
        total = params + 8
    owner = cls.group(1)
    head = (f"{regs.group(1)}.registers {total}\n"
            f"    sget-object v0, {PANELS}->api:{TEXTURE_API}\n"
            f"    if-eqz v0, :fp_direct_swapchain\n"
            f"    move-object v1, p2\n"
            f"    move-object v2, p3\n"
            f"    invoke-static {{p4}}, Ljava/lang/Integer;->valueOf(I)Ljava/lang/Integer;\n"
            f"    move-result-object v3\n"
            f"    invoke-static {{p5}}, Ljava/lang/Integer;->valueOf(I)Ljava/lang/Integer;\n"
            f"    move-result-object v4\n"
            f"    move-object v5, p6\n"
            f"    const/4 v6, 0x0\n"
            f"    move-object v7, p1\n"
            f"    invoke-static/range {{v0 .. v7}}, {owner}->{attach}\n"
            f"    move-result-object v0\n"
            f"    new-instance v1, {mapping[0]}\n"
            f"    invoke-direct {{v1, p1, p2, p3, v6}}, {mapping[0]}-><init>(Ljava/lang/Object;Ljava/lang/Object;"
            f"Ljava/lang/Object;I)V\n"
            f"    invoke-static {{}}, Lcom/google/common/util/concurrent/MoreExecutors;->directExecutor()"
            f"Ljava/util/concurrent/Executor;\n"
            f"    move-result-object v2\n"
            f"    invoke-static {{v0, v1, v2}}, {transform[0]}\n"
            f"    move-result-object v0\n"
            f"    return-object v0\n"
            f"    :fp_direct_swapchain\n")
    body = m["body"][:regs.start()] + head + m["body"][regs.end():]
    start = m.start("body")
    return text[:start] + body + text[m.end("body"):]


def _capture_texture_api(text: str) -> str | None:
    """AndroidViewTextureApi's constructors record the new instance in Panels.api."""
    out, n = re.subn(r"(\.method public constructor <init>\([^\n]*\n.*?)([ \t]*return-void\n)",
                     lambda m: m.group(1) + f"    sput-object p0, {PANELS}->api:{TEXTURE_API}\n" + m.group(2),
                     text, flags=re.S)
    return out if n else None


HELPERS = {"SizeFix.smali": SIZE_FIX_SMALI, "KeepPresentation.smali": KEEP_SMALI, "Diag.smali": DIAG_SMALI,
           "Keys.smali": KEYS_SMALI, "KeysHandler.smali": KEYS_HANDLER_SMALI,
           "Caret.smali": CARET_SMALI, "Panels.smali": PANELS_SMALI}

_CALL = re.compile(
    r"[ \t]*invoke-virtual/range \{v\d+ \.\. v\d+\}, " + re.escape(CREATE) + r"\n"
    r"(?:[ \t]*(?:\.line \d+)?\n)*"
    r"[ \t]*move-result-object v(?P<vd>\d+)\n"
    r"(?:[ \t]*(?:\.line \d+)?\n)*"
    r"[ \t]*iput-object v(?P=vd), p0, " + re.escape(CLASS) + r"->virtualDisplay:" + re.escape(VD) + r"\n")
_SET_SURFACE = re.compile(r"[ \t]*invoke-virtual \{v(?P<vd>\d+), p1\}, " + re.escape(VD)
                          + r"->setSurface\(Landroid/view/Surface;\)V\n")
_DISPATCH = re.compile(r"invoke-virtual \{(?P<regs>v\d+, p1)\}, " + re.escape(VIEW)
                       + r"->dispatchTouchEvent\(" + re.escape(EVENT) + r"\)Z\n(?![ \t\n]*move-result)")
_GENERIC = re.compile(r"invoke-virtual \{(?P<regs>v\d+, p1)\}, " + re.escape(VIEW)
                      + r"->dispatchGenericMotionEvent\(" + re.escape(EVENT) + r"\)Z\n(?![ \t\n]*move-result)")
_NSET = re.compile(r"([ \t]*)invoke-static \{(?:[vp]\d+), (?:[vp]\d+), (?P<w>[vp]\d+), (?P<h>[vp]\d+)\}, "
                   + re.escape(CLASS) + r"->nSetRenderViewSurfaceDimensions\(JII\)V\n")
_NEW = re.compile(r"new-instance (v\d+), " + re.escape(PRESENTATION) + r"\n")
_INIT = re.compile(r"invoke-direct \{(v\d+, v\d+, v\d+)\}, " + re.escape(PRESENTATION)
                   + r"-><init>\(Landroid/content/Context;Landroid/view/Display;\)V")
_CANCEL = re.compile(r"(invoke-virtual \{v\d+\}, )" + re.escape(PRESENTATION) + r"->cancel\(\)V")


def _method(text: str, header: str) -> re.Match | None:
    return re.search(r"\.method " + re.escape(header) + r"\n.*?\.end method", text, re.S)


def _edit(text: str, header: str | tuple[str, ...], fn) -> str | None:
    """Apply fn to the method `header`; with a tuple, to the first of those methods where fn matches."""
    for one in (header,) if isinstance(header, str) else header:
        m = _method(text, one)
        if not m:
            continue
        body = fn(m.group(0))
        if body is not None:
            return text[:m.start()] + body + text[m.end():]
    return None


def _locals(body: str) -> int:
    """Number of v registers of a method (.registers minus its ins; long/double params count twice)."""
    head = body.split("\n", 1)[0]
    regs = int(re.search(r"\.registers (\d+)", body).group(1))
    params = re.search(r"\((.*?)\)", head).group(1)
    ins = 0 if " static " in f" {head} " else 1
    for typ in re.findall(r"\[*(?:L[^;]+;|[ZBSCIJFD])", params):
        ins += 2 if typ in ("J", "D") else 1
    return regs - ins


def _free_reg(body: str, after: int, exclude: set[int]) -> int | None:
    """A v register (v0-v15) the method never mentions after `after`: safe to overwrite there."""
    rest = body[after:]
    for r in range(min(_locals(body), 16)):
        if r not in exclude and not re.search(rf"\bv{r}\b", rest):
            return r
    return None


def _schedule_after(pattern: re.Pattern):
    def edit(body: str) -> str | None:
        calls = list(pattern.finditer(body))
        if len(calls) != 1:
            return None
        m = calls[0]
        vd = int(m["vd"])
        tmp = _free_reg(body, m.end(), {vd})
        own = None if tmp is None else _free_reg(body, m.end(), {vd, tmp})
        if own is None or vd > 15:
            return None
        extra = (f"    iget-object v{tmp}, p0, {CLASS}->view:{VIEW}\n"
                 f"    move-object/from16 v{own}, p0\n"
                 f"    invoke-static {{v{vd}, v{tmp}, v{own}}}, {SCHEDULE}\n")
        return body[:m.end()] + extra + body[m.end():]
    return edit


_RESIZE = re.compile(r"([ \t]*)invoke-virtual \{(?P<vd>[vp]\d+), (?P<a>[vp]\d+), (?P<b>[vp]\d+), (?P<c>[vp]\d+)\}, "
                     + re.escape(VD) + r"->resize\(III\)V\n")
_DEFINES = re.compile(r"[ \t]*(?:iget|iget-object|iget-wide|sget|sget-object|const|const/\d+|const/high16|const-wide"
                      r"|const-wide/\d+|const-string|move-result|move-result-object|move-result-wide|new-instance) "
                      r"(?P<reg>[vp]\d+)(?P<rest>(?:,.*)?)$")


def _number(body: str, reg: str) -> int:
    """A register's real number (p registers follow the method's locals)."""
    return int(reg[1:]) + (_locals(body) if reg[0] == "p" else 0)


def _dead_after(body: str, at: int, reg: str) -> bool:
    """The method writes `reg` (without reading it) at its next mention after `at`: free to overwrite there."""
    m = re.search(rf"^.*\b{reg}\b.*$", body[at:], re.M)
    if m is None:
        return True
    d = _DEFINES.match(m.group(0))
    return bool(d and d["reg"] == reg and not re.search(rf"\b{reg}\b", d["rest"]))


def _schedule_after_resize(body: str) -> str | None:
    """onLayoutChange: SizeFix after the app's own resize too. The method has no locals (YouTube: .registers 10 for
    its 10 ins), so the view goes into one of resize's size registers, which the method writes again before use."""
    calls = list(_RESIZE.finditer(body))
    if len(calls) != 1:
        return None
    m = calls[0]
    tmp = next((r for r in (m["a"], m["b"], m["c"]) if r != m["vd"] and _number(body, r) <= 15
                and _dead_after(body, m.end(), r)), None)
    if tmp is None or _number(body, m["vd"]) > 15 or _number(body, "p0") > 15:
        return None
    extra = (f"{m[1]}iget-object {tmp}, p0, {CLASS}->view:{VIEW}\n"
             f"{m[1]}invoke-static {{{m['vd']}, {tmp}, p0}}, {SCHEDULE}\n")
    return body[:m.end()] + extra + body[m.end():]


def _keep_presentation(body: str) -> str | None:
    if len(_NEW.findall(body)) != 1 or len(_INIT.findall(body)) != 1:
        return None
    body = _NEW.sub(lambda m: f"new-instance {m[1]}, {KEEP}\n", body)
    return _INIT.sub(lambda m: f"invoke-direct {{{m[1]}}}, {KEEP}-><init>(Landroid/content/Context;Landroid/view/Display;)V",
                     body)


def _stabilize_touch(body: str) -> str | None:
    if len(_DISPATCH.findall(body)) != 1:
        return None
    return _DISPATCH.sub(lambda m: f"invoke-static {{{m['regs']}}}, {DISPATCH}\n", body)


def _log_generic(body: str) -> str | None:
    if len(_GENERIC.findall(body)) != 1:
        return None
    return _GENERIC.sub(lambda m: f"invoke-static {{{m['regs']}}}, {GENERIC}\n", body)


def _log_dims(body: str) -> str | None:
    """Logs the panel size Impress's native side is given (diagnostics: panels that never show, pointer offset)."""
    if len(_NSET.findall(body)) != 1:
        return None
    return _NSET.sub(lambda m: f"{m[1]}invoke-static {{p0, {m['w']}, {m['h']}}}, {DIMS}\n{m[0]}", body)


def _dismiss_on_release(body: str) -> str | None:
    if len(_CANCEL.findall(body)) != 1:
        return None
    return _CANCEL.sub(lambda m: m[1] + PRESENTATION + "->dismiss()V", body)


# YouTube 1.88.10 creates the display in initializeOnMainThread; 1.92.11 moved it to createVirtualDisplayAndPresentation.
EDITS = ((("private initializeOnMainThread()V", "private createVirtualDisplayAndPresentation()V"), _schedule_after(_CALL)),
         ("private synthetic lambda$setSurface$0(Landroid/view/Surface;)V", _schedule_after(_SET_SURFACE)),
         ("private startPresentation()V", _keep_presentation),
         (f"private synthetic lambda$dispatchTouchEventToView$0({EVENT})V", _stabilize_touch),
         (f"private synthetic lambda$dispatchGenericMotionEventToView$0({EVENT})V", _log_generic),
         ("private initializeOnMainThread()V", _log_dims),
         ("public onLayoutChange(Landroid/view/View;IIIIIIII)V", _schedule_after_resize),
         ("public onLayoutChange(Landroid/view/View;IIIIIIII)V", _log_dims))


# Panels whose size the app never changes after creation stayed invisible in the headset while still catching the
# pointer (2026-12-06: the sign-in pop-up and the playback controls; the main page only after the user resized it);
# every panel that showed had been given a second, different size by onLayoutChange. So each panel's native side
# gets its size once more, changed by a pixel at the first SizeFix run (0.3 s) and back at the second (1.5 s).
# State: 0 = not yet, 1 = changed, 2 = done; later SizeFix runs (after surface swaps) leave it alone.
RENATIVE_SMALI = f"""
.field private fpRenativeState:I

.method public fpRenative(I)V
    .registers 8
    iget v0, p0, {CLASS}->fpRenativeState:I
    const/4 v1, 0x2
    if-ge v0, v1, :done
    iget-wide v2, p0, {CLASS}->nativeAndroidViewRenderer:J
    iget v4, p0, {CLASS}->virtualDisplayWidth:I
    iget v5, p0, {CLASS}->virtualDisplayHeight:I
    if-lez v4, :done
    if-lez v5, :done
    const/4 v1, 0x1
    if-ne p1, v1, :second
    if-nez v0, :done
    iput v1, p0, {CLASS}->fpRenativeState:I
    add-int/lit8 v5, v5, 0x1
    invoke-static {{v2, v3, v4, v5}}, {CLASS}->nSetRenderViewSurfaceDimensions(JII)V
    goto :done
    :second
    if-nez v0, :restore
    goto :done
    :restore
    const/4 v1, 0x2
    iput v1, p0, {CLASS}->fpRenativeState:I
    invoke-static {{v2, v3, v4, v5}}, {CLASS}->nSetRenderViewSurfaceDimensions(JII)V
    const-string v0, "{TAG}"
    const-string v1, "panel size given to the renderer again"
    invoke-static {{v0, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    :done
    return-void
.end method

.method public fpContext()Landroid/content/Context;
    .registers 2
    iget-object v0, p0, {CLASS}->context:Landroid/content/Context;
    return-object v0
.end method
"""


def patch_smali(text: str) -> str | None:
    """The class's smali with the panel fixes, or None (already patched / not recognised: nothing changes).
    The Presentation is cancelled in one lambda (release); every edit must match exactly once."""
    if "Lcom/frameport/impress/" in text or f"->view:{VIEW}" not in text:
        return None
    for header, fn in EDITS:
        text = _edit(text, header, fn)
        if text is None:
            return None
    releases = [m for m in re.finditer(r"\.method [^\n]*\n.*?\.end method", text, re.S) if _CANCEL.search(m.group(0))]
    if len(releases) != 1:
        return None
    m = releases[0]
    body = _dismiss_on_release(m.group(0))
    if body is None:
        return None
    if any(f not in text for f in ("nativeAndroidViewRenderer:J", "virtualDisplayHeight:I",
                                   "context:Landroid/content/Context;")):
        return None
    return text[:m.start()] + body + text[m.end():].rstrip("\n") + "\n" + RENATIVE_SMALI


def _java(args: list[str], what: str) -> None:
    p = toolchain.run_java(args, timeout=900)
    if p.returncode != 0:
        raise RuntimeError(f"{what} failed: {(p.stderr or p.stdout).strip()[-400:]}")


MOVED = "com/google/ar/imp/core/scripting/viewtexture"


def rewrite_dex(data: bytes, jar: Path) -> tuple[bytes, bytes] | None:
    """Disassemble one dex, patch the class, reassemble. Returns (the dex without the Impress view classes, a new
    dex with them and the helpers): YouTube's dex is at the 64K method-reference limit, so the patched classes move
    to a dex of their own. None when the class isn't patchable."""
    tmp = Path(tempfile.mkdtemp(prefix="fp-impress-"))
    try:
        src = tmp / "in.dex"
        src.write_bytes(data)
        out_dir = tmp / "smali"
        _java(["-cp", str(jar), "org.jf.baksmali.Main", "d", str(src), "-o", str(out_dir)], "baksmali")
        smali = out_dir / CLASS_PATH
        if not smali.exists():
            return None
        fixed = patch_smali(smali.read_text(encoding="utf-8"))
        if fixed is None:
            return None
        smali.write_text(fixed, encoding="utf-8")
        api = out_dir / (TEXTURE_API[1:-1] + ".smali")
        if api.exists():
            captured = _capture_texture_api(api.read_text(encoding="utf-8"))
            if captured:
                api.write_text(captured, encoding="utf-8")
        extra_dir = tmp / "extra"
        moved = extra_dir / MOVED
        moved.parent.mkdir(parents=True)
        shutil.move(str(out_dir / MOVED), str(moved))
        helpers = extra_dir / "com" / "frameport" / "impress"
        helpers.mkdir(parents=True)
        for name, smali_text in HELPERS.items():
            (helpers / name).write_text(smali_text, encoding="utf-8")
        api = "26" if data[4:7] >= b"038" else "15"  # keep the dex format version
        out = []
        for folder, name in ((out_dir, "main.dex"), (extra_dir, "extra.dex")):
            _java(["-cp", str(jar), "org.jf.smali.Main", "a", str(folder), "-o", str(tmp / name), "--api", api],
                  "smali")
            out.append((tmp / name).read_bytes())
        return out[0], out[1]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def rewrite_direct_dex(data: bytes, jar: Path) -> bytes | None:
    """Disassemble the dex holding YouTube's RenderViewToOpenXr factory, send it through the texture path and
    reassemble. None when no class matches exactly once."""
    tmp = Path(tempfile.mkdtemp(prefix="fp-direct-"))
    try:
        src = tmp / "in.dex"
        src.write_bytes(data)
        out_dir = tmp / "smali"
        _java(["-cp", str(jar), "org.jf.baksmali.Main", "d", str(src), "-o", str(out_dir)], "baksmali")
        needle = f"{DIRECT}-><init>"
        fixed = []
        for path in out_dir.rglob("*.smali"):
            text = path.read_text(encoding="utf-8")
            if needle not in text:
                continue
            out = patch_direct_smali(text)
            if out:
                fixed.append((path, out))
        if len(fixed) != 1:
            return None
        fixed[0][0].write_text(fixed[0][1], encoding="utf-8")
        api = "26" if data[4:7] >= b"038" else "15"
        _java(["-cp", str(jar), "org.jf.smali.Main", "a", str(out_dir), "-o", str(tmp / "out.dex"), "--api", api],
              "smali")
        return (tmp / "out.dex").read_bytes()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class ImpressViewDisplaySize(Patch):
    id = "frame.impress_view_display_size"
    title = "Impress: show its Android panels (menus, controls)"
    description = ("Apps with Google's Impress renderer (YouTube VR's immersive mode) draw their menus and player "
                   "controls on hidden Android screens. Lepton's Android 11 gives each new hidden screen a 1x1 "
                   "picture instead of its real size, and closes a panel whenever its screen is resized, so panels "
                   "show as black rectangles. The app re-sends each screen's size shortly after creating it and "
                   "keeps its panels open, as newer Android does.")
    order = 50
    revision = 11  # 11: YouTube 1.92's direct-swapchain main page drawn in the scene
    needs_vr = False

    def applies(self, a):
        return a.package == "com.google.android.apps.youtube.vr.oculus"

    def detect(self, a):
        if self.applies(a):
            return Suggestion(True, "YouTube VR's immersive menus are otherwise black rectangles on Lepton.")
        return None

    def apply(self, ctx: ApkContext) -> bool:
        jar = toolchain.overport_jar()
        needle = CLASS[1:-1].encode()
        names = sorted(n for n in ctx.ws.names() if re.fullmatch(r"classes\d*\.dex", n))
        hits = [n for n in names if needle in ctx.ws.read(n)]
        if not hits:
            ctx.checks.append(("Impress panel size", None, "no Impress view renderer in this app"))
            return False
        if not jar:
            ctx.checks.append(("Impress panel size", False, "OVRPort (smali) not installed"))
            return False
        done = False
        for name in hits:
            out = rewrite_dex(ctx.ws.read(name), jar)
            if out:
                extra = f"classes{len(names) + 1}.dex"
                ctx.ws.put(name, out[0])
                ctx.ws.put(extra, out[1])
                ctx.notes.append(f"{name}: Impress view classes patched and moved to {extra} (panel sizes, panels kept)")
                ctx.checks.append(("Impress panel size", True, "panels get their real size"))
                done = True
                break
        if not done:
            ctx.checks.append(("Impress panel size", False, "createVirtualDisplay call not recognised"))
            return False
        direct = [n for n in names if DIRECT[1:-1].encode() in ctx.ws.read(n)]
        if not direct:
            ctx.checks.append(("YouTube main page drawn in the scene", None, "no direct-swapchain panels in this app"))
            return True
        moved = None
        for name in direct:
            out = rewrite_direct_dex(ctx.ws.read(name), jar)
            if out:
                ctx.ws.put(name, out)
                moved = name
                break
        ctx.checks.append(("YouTube main page drawn in the scene", moved is not None,
                           f"{moved}: direct-swapchain panels use the texture path" if moved
                           else "RenderViewToOpenXr factory not recognised"))
        if moved:
            ctx.notes.append(f"{moved}: YouTube's direct-swapchain panels attached through AndroidViewTextureApi")
        return True


register(ImpressViewDisplaySize)

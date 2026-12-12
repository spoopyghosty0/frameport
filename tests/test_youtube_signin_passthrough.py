"""frame.youtube_signin_passthrough: the smali transform (synthetic class, no Google code)."""
from frameport.patches.frame import youtube_signin_passthrough as ysp

V = ysp.VIEW
F = "Lholder;->blocker:Landroid/view/View;"


def _smali(extra: str = "", hover_regs: str = "v7, v12") -> str:
    return f""".class public final Lbuilder;
.super Ljava/lang/Object;

.method public final build(Landroid/content/Context;Lholder;)V
    .registers 14
    new-instance v7, {V}

    .line 1
    invoke-direct {{v7, p1}}, {V}-><init>(Landroid/content/Context;)V
    iput-object v7, p2, {F}

    .line 2
    iget-object v7, p2, {F}
    new-instance v12, Landroid/view/ViewGroup$LayoutParams;
    const/4 v13, -0x1
    invoke-direct {{v12, v13, v13}}, Landroid/view/ViewGroup$LayoutParams;-><init>(II)V
    invoke-virtual {{v7, v12}}, {V}->setLayoutParams(Landroid/view/ViewGroup$LayoutParams;)V

    iget-object v7, p2, {F}
    const/4 v9, 0x1
    invoke-virtual {{v7, v9}}, {V}->setClickable(Z)V
    iget-object v7, p2, {F}
    invoke-virtual {{v7, v9}}, {V}->setFocusable(Z)V
    iget-object v7, p2, {F}
    new-instance v12, Lswallow;
    invoke-virtual {{v7, v12}}, {V}->setOnTouchListener(Landroid/view/View$OnTouchListener;)V
    iget-object v7, p2, {F}
    new-instance v12, Lswallowhover;
    invoke-virtual {{{hover_regs}}}, {V}->setOnGenericMotionListener(Landroid/view/View$OnGenericMotionListener;)V
{extra}
    .line 3
    iget-object v7, p2, {F}

    iget-object v12, p2, Lholder;->state:Lstate;
    return-void
.end method
"""


def test_blocker_made_inert():
    out = ysp.patch_smali(_smali())
    assert out is not None and ysp.MARK in out
    tail = out[out.index(ysp.MARK):]
    for call in ("setClickable(Z)V", "setFocusable(Z)V", "setOnTouchListener(", "setOnGenericMotionListener("):
        assert f"invoke-virtual {{v7, v12}}, {V}->{call}" in tail
    assert "const/4 v12, 0x0" in tail


def test_idempotent_and_fail_safe():
    assert ysp.patch_smali(ysp.patch_smali(_smali())) is None
    # a register the app still reads afterwards: no change
    assert ysp.patch_smali(_smali(hover_regs="v7, v9")) is None
    # not built from the stored field (no setFocusable on it): no change
    assert ysp.patch_smali(_smali().replace(f"invoke-virtual {{v7, v9}}, {V}->setFocusable(Z)V\n", "")) is None
    # two blockers: ambiguous, no change
    twice = _smali().replace(".end method", "").rstrip() + "\n" + _smali().split(".super Ljava/lang/Object;\n")[1]
    assert ysp.patch_smali(twice.replace(".method public final build", ".method public final build", 1)) is None


DISMISS = """.class public final synthetic Ldismiss;
.super Ljava/lang/Object;
.implements Landroid/view/View$OnClickListener;

.field public final synthetic a:Lpopup;
.field public final synthetic c:Ltoggle;

.method public final onClick(Landroid/view/View;)V
    .registers 7
    iget-object v1, p0, Ldismiss;->c:Ltoggle;

    .line 4
    const/4 v2, 0x0
    invoke-virtual {v1, v2}, Ltoggle;->a(Z)V
    const-string v0, "BrowseLayerFragment"
    const-string v0, "TopMenuBarFragment"
    return-void
.end method
"""

POPUP = """.class public final Lpopup;
.super Ljava/lang/Object;

.method public constructor <init>(Landroid/view/View;)V
    .registers 14
    new-instance v0, Ldismiss;
    invoke-direct {v0}, Ldismiss;-><init>()V

    .line 57
    invoke-virtual {v12, v0}, Landroid/view/View;->setOnClickListener(Landroid/view/View$OnClickListener;)V
    return-void
.end method
"""

TOGGLE = """.class public final Ltoggle;
.super Ljava/lang/Object;

.method public final a(Z)V
    .registers 4
    iput-boolean p1, p0, Ltoggle;->b:Z
    return-void
.end method
"""


def test_popup_closes_itself():
    classes = {"Ldismiss;": DISMISS, "Lpopup;": POPUP, "Ltoggle;": TOGGLE}
    assert ysp.find_dismiss(classes) == ("Ldismiss;", "Lpopup;", ("Ltoggle;", "a"))
    p = ysp.hook_popup(POPUP, "Ldismiss;")
    assert f"invoke-static/range {{v12 .. v12}}, {ysp.AUTO}->button(Landroid/view/View;)V" in p
    t = ysp.hook_toggle(TOGGLE, "a")
    assert t.index(f"{ysp.AUTO}->shown(Z)V") < t.index("iput-boolean")
    assert ysp.hook_popup(p, "Ldismiss;") is None and ysp.hook_toggle(t, "a") is None
    # a second dismiss-like listener: ambiguous, nothing hooked
    assert ysp.find_dismiss({**classes, "Lother;": DISMISS.replace("Ldismiss;", "Lother;")}) is None
    assert f".class public final {ysp.AUTO}" in ysp.AUTO_SMALI and "performClick()Z" in ysp.AUTO_SMALI

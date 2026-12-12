"""Let clicks reach YouTube VR's main panel while its sign-in pop-up is open (Impress mode on Lepton).

When nobody is signed in, YouTube VR opens a "Do more with YouTube / Sign in" pop-up at start (its own 540x768
Impress panel, layout `panel2_sign_in_prompt`). While that pop-up is open the app lays a transparent, full-size,
clickable View over the main panel's browse and engagement areas: created next to `setOnTouchListener` /
`setOnGenericMotionListener` listeners that swallow every touch and hover, and shown/hidden with the pop-up. On the
Quest the pop-up is in front of the user, who closes it. On the Frame (2026-12-06, ViewServer dump of the running
app) the pop-up's panel existed and was visible to Android but never appeared in the headset, so the blocker stayed
over the main panel and nothing on it could be clicked; touches did reach the main panel's view (`fqw`) on its
display.

This patch makes that one blocker inert: right after the app sets it up, it is made non-clickable, non-focusable
and its two listeners are cleared, so touches fall through to the panel below it. The pop-up itself and the
sign-in flow are unchanged. Only the instruction sequence that builds the blocker is matched (new View, MATCH_PARENT
size, clickable, focusable, touch listener, hover listener, all on one field); it must be found exactly once, else
nothing changes and the check says so.

The invisible pop-up panel also catches the pointer in Impress: a fixed dead zone in front of the user (logged
as touches/scrolls on the 540x768 panel showing "Do more with YouTube" while the user aimed at thumbnails). So
the pop-up is closed automatically 1.5 s after it opens, with the app's own close button
(`performClick` on the view that has the pop-up's dismiss listener: the OnClickListener whose onClick looks up
"BrowseLayerFragment"/"TopMenuBarFragment"). The hook goes into the blocker toggle (shown = true) and the pop-up's
constructor (to remember the close button). YouTube's classes2.dex is at the 64K method-reference limit, so those two
classes move to a new dex with the helper (multidex resolves them across dex files). Signing in from this pop-up is
not possible while it can't be seen anyway.
"""
from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

from ...tools import toolchain
from ..base import ApkContext, Patch, Suggestion, register

VIEW = "Landroid/view/View;"
PACKAGE = "com.google.android.apps.youtube.vr.oculus"
MARK = "# frameport: sign-in blocker made inert"

_HOVER = re.compile(r"[ \t]*invoke-virtual \{v(?P<gv>\d+), v(?P<gl>\d+)\}, " + re.escape(VIEW)
                    + r"->setOnGenericMotionListener\(Landroid/view/View\$OnGenericMotionListener;\)V\n")
_PUT = re.compile(r"iput-object v\d+, (?P<o>[vp]\d+), (?P<f>L[\w$/]+;->\w+:" + re.escape(VIEW) + r")\n")
_NEXT = re.compile(r"(?:[ \t]*(?:\.line \d+|:\w+)?\n)*[ \t]*(?P<ins>[^\n]+)\n")
_NEEDS = {"setLayoutParams", "setClickable", "setFocusable", "setOnTouchListener", "setOnGenericMotionListener"}
_GET = re.compile(r"iget-object v(\d+), ([vp]\d+), (\S+)$")
_WRITE = re.compile(r"(?:new-instance|const\S*|move\S*|iget\S*|sget\S*|check-cast) v(\d+)")
_INVOKE = re.compile(r"invoke-virtual \{v(\d+), v\d+\}, " + re.escape(VIEW) + r"->(\w+)\(")


def _calls_on_field(body: str, obj: str, field: str) -> set[str]:
    """View methods called on the value just read from obj.field (YouTube re-reads the field before each call)."""
    held, calls = set(), set()
    for line in body.splitlines():
        line = line.strip()
        g = _GET.match(line)
        if g:
            held.discard(g.group(1))
            if g.group(2) == obj and g.group(3) == field:
                held.add(g.group(1))
            continue
        c = _INVOKE.match(line)
        if c and c.group(1) in held:
            calls.add(c.group(2))
        w = _WRITE.match(line)
        if w:
            held.discard(w.group(1))
    return calls


def _inert(text: str) -> tuple[str, int]:
    """(text with every blocker made inert, number of blockers found)."""
    found = []
    for m in _HOVER.finditer(text):
        # the View the hover listener goes on was built from a field just stored (iput) a few dozen lines earlier
        window = text[max(0, m.start() - 12000):m.start()]
        puts = list(_PUT.finditer(window))
        if not puts:
            continue
        put = puts[-1]
        body = window[put.end():] + m.group(0)
        if "Landroid/view/ViewGroup$LayoutParams;-><init>(II)V" not in body:
            continue
        if _calls_on_field(body, put.group("o"), put.group("f")) >= _NEEDS:
            found.append(m)
    if len(found) != 1:
        return text, len(found)
    m = found[0]
    view, tmp = m.group("gv"), m.group("gl")
    # the next two instructions must overwrite both registers we use, so changing them is invisible to the app
    rest, regs = text[m.end():], set()
    pos = 0
    for _ in range(2):
        n = _NEXT.match(rest, pos)
        if not n:
            return text, 0
        w = re.match(r"(?:iget-object|iget-boolean|iget|const/4|const/16|const|move-result-object|new-instance) "
                     r"v(\d+),", n.group("ins").strip())
        if not w:
            return text, 0
        regs.add(w.group(1))
        pos = n.end()
    if {view, tmp} - regs:
        return text, 0
    v, t = f"v{view}", f"v{tmp}"
    patch = (f"    {MARK}\n    const/4 {t}, 0x0\n"
             f"    invoke-virtual {{{v}, {t}}}, {VIEW}->setClickable(Z)V\n"
             f"    invoke-virtual {{{v}, {t}}}, {VIEW}->setFocusable(Z)V\n"
             f"    invoke-virtual {{{v}, {t}}}, {VIEW}->setOnTouchListener(Landroid/view/View$OnTouchListener;)V\n"
             f"    invoke-virtual {{{v}, {t}}}, {VIEW}->setOnGenericMotionListener("
             f"Landroid/view/View$OnGenericMotionListener;)V\n")
    return text[:m.end()] + patch + text[m.end():], 1

AUTO = "Lcom/frameport/signin/AutoClose;"
AUTO_SMALI = f""".class public final {AUTO}
.super Ljava/lang/Object;
.implements Ljava/lang/Runnable;
.source "FramePort"

.field private static button:Ljava/lang/ref/WeakReference;

.method public constructor <init>()V
    .registers 1
    invoke-direct {{p0}}, Ljava/lang/Object;-><init>()V
    return-void
.end method

.method public static button(Landroid/view/View;)V
    .registers 2
    new-instance v0, Ljava/lang/ref/WeakReference;
    invoke-direct {{v0, p0}}, Ljava/lang/ref/WeakReference;-><init>(Ljava/lang/Object;)V
    sput-object v0, {AUTO}->button:Ljava/lang/ref/WeakReference;
    return-void
.end method

.method public static shown(Z)V
    .registers 5
    if-eqz p0, :done
    sget-object v0, {AUTO}->button:Ljava/lang/ref/WeakReference;
    if-eqz v0, :done
    invoke-virtual {{v0}}, Ljava/lang/ref/WeakReference;->get()Ljava/lang/Object;
    move-result-object v0
    check-cast v0, Landroid/view/View;
    if-eqz v0, :done
    new-instance v1, {AUTO}
    invoke-direct {{v1}}, {AUTO}-><init>()V
    const-wide/16 v2, 0x5dc
    invoke-virtual {{v0, v1, v2, v3}}, Landroid/view/View;->postDelayed(Ljava/lang/Runnable;J)Z
    const-string v0, "fp_impress"
    const-string v1, "sign-in pop-up opened: closing it in 1.5 s (it can't be seen in Lepton)"
    invoke-static {{v0, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    :done
    return-void
.end method

.method public run()V
    .registers 3
    sget-object v0, {AUTO}->button:Ljava/lang/ref/WeakReference;
    if-eqz v0, :done
    invoke-virtual {{v0}}, Ljava/lang/ref/WeakReference;->get()Ljava/lang/Object;
    move-result-object v0
    check-cast v0, Landroid/view/View;
    if-eqz v0, :done
    invoke-virtual {{v0}}, Landroid/view/View;->performClick()Z
    const-string v0, "fp_impress"
    const-string v1, "sign-in pop-up closed with its close button"
    invoke-static {{v0, v1}}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    :done
    return-void
.end method
"""
AUTO_MARK = "# frameport: sign-in pop-up closes itself"
_CLASS = re.compile(r"^\.class [^\n]*?(L[\w$/]+;)$", re.M)


def _class_name(text: str) -> str | None:
    m = _CLASS.search(text)
    return m.group(1) if m else None


def find_dismiss(classes: dict[str, str]) -> tuple[str, str, tuple[str, str]] | None:
    """(dismiss listener class, pop-up class, blocker toggle class) or None unless each is found exactly once."""
    dismiss = [n for n, t in classes.items() if "Landroid/view/View$OnClickListener;" in t
               and '"BrowseLayerFragment"' in t and '"TopMenuBarFragment"' in t]
    if len(dismiss) != 1:
        return None
    d = dismiss[0]
    dt = classes[d]
    gap = r"(?:[ \t]*(?:\.line \d+|:\w+)?\n)*"
    toggles = {(t[1], t[3]) for t in re.findall(
        r"iget-object (v\d+), p0, " + re.escape(d) + r"->\w+:(L[\w$/]+;)\n" + gap
        + r"[ \t]*const/4 (v\d+), 0x0\n" + gap + r"[ \t]*invoke-virtual \{\1, \3\}, \2->(\w+)\(Z\)V", dt)}
    owners = [n for n, t in classes.items() if n != d and re.search(r"new-instance v\d+, " + re.escape(d) + r"\n", t)]
    if len(toggles) != 1 or len(owners) != 1:
        return None
    return d, owners[0], toggles.pop()  # (dismiss, pop-up, (toggle class, toggle method))


def hook_popup(text: str, dismiss: str) -> str | None:
    """Remember the view that gets the dismiss listener (constructor of the pop-up)."""
    if AUTO_MARK in text:
        return None
    m = re.search(r"invoke-direct(?:/range)? \{[^}]*\}, " + re.escape(dismiss) + r"-><init>\([^)]*\)V\n", text)
    if not m:
        return None
    lst = re.compile(r"([ \t]*)invoke-virtual \{(v\d+), v\d+\}, Landroid/view/View;->setOnClickListener\("
                     r"Landroid/view/View\$OnClickListener;\)V\n")
    n = lst.search(text, m.end(), m.end() + 400)
    if not n:
        return None
    add = f"{n[1]}{AUTO_MARK}\n{n[1]}invoke-static/range {{{n[2]} .. {n[2]}}}, {AUTO}->button(Landroid/view/View;)V\n"
    return text[:n.end()] + add + text[n.end():]


def hook_toggle(text: str, method: str) -> str | None:
    """The blocker toggle (one boolean parameter): shown = true schedules the close."""
    if AUTO_MARK in text:
        return None
    m = re.search(r"\.method (?:public |final )*" + re.escape(method) + r"\(Z\)V\n([ \t]*)\.registers \d+\n", text)
    if not m:
        return None
    add = f"{m[1]}{AUTO_MARK}\n{m[1]}invoke-static/range {{p1 .. p1}}, {AUTO}->shown(Z)V\n"
    return text[:m.end()] + add + text[m.end():]


def patch_smali(text: str) -> str | None:
    """The class's smali with the blocker made inert, or None (not this class / already patched / ambiguous)."""
    if MARK in text or "setOnGenericMotionListener" not in text:
        return None
    out, n = _inert(text)
    return out if n == 1 else None


def _java(args: list[str], what: str) -> None:
    p = toolchain.run_java(args, timeout=900)
    if p.returncode != 0:
        raise RuntimeError(f"{what} failed: {(p.stderr or p.stdout).strip()[-400:]}")


def rewrite_dex(data: bytes, jar: Path) -> tuple[bytes, bytes | None] | None:
    """(the dex with the blocker made inert, a new dex with the auto-close helper and the two hooked classes, or None
    when they aren't recognised), or None when this dex doesn't hold exactly one blocker."""
    tmp = Path(tempfile.mkdtemp(prefix="fp-ytsignin-"))
    try:
        src = tmp / "in.dex"
        src.write_bytes(data)
        out_dir = tmp / "smali"
        _java(["-cp", str(jar), "org.jf.baksmali.Main", "d", str(src), "-o", str(out_dir)], "baksmali")
        hits, classes, paths = [], {}, {}
        for path in out_dir.rglob("*.smali"):
            text = path.read_text(encoding="utf-8")
            if "setOnClickListener" in text or "(Z)V\n" in text or "BrowseLayerFragment" in text:
                name = _class_name(text)
                if name:
                    classes[name], paths[name] = text, path
            if "setOnGenericMotionListener" not in text or "setOnTouchListener" not in text:
                continue
            fixed = patch_smali(text)
            if fixed is not None:
                hits.append((path, fixed))
        if len(hits) != 1:
            return None
        hits[0][0].write_text(hits[0][1], encoding="utf-8")
        extra = None
        found = find_dismiss(classes)
        if found:
            dismiss, popup, (toggle, method) = found
            p_text, t_text = hook_popup(classes[popup], dismiss), hook_toggle(classes[toggle], method)
            if p_text and t_text:
                x_dir = tmp / "extra"
                (x_dir / "com" / "frameport" / "signin").mkdir(parents=True)
                (x_dir / "com" / "frameport" / "signin" / "AutoClose.smali").write_text(AUTO_SMALI, encoding="utf-8")
                for name, text in ((popup, p_text), (toggle, t_text)):
                    (x_dir / f"{name[1:-1].replace('/', '_')}.smali").write_text(text, encoding="utf-8")
                    paths[name].unlink()
                _java(["-cp", str(jar), "org.jf.smali.Main", "a", str(x_dir), "-o", str(tmp / "extra.dex"), "--api",
                       "26"], "smali (sign-in auto-close)")
                extra = (tmp / "extra.dex").read_bytes()
        api = "26" if data[4:7] >= b"038" else "15"
        _java(["-cp", str(jar), "org.jf.smali.Main", "a", str(out_dir), "-o", str(tmp / "out.dex"), "--api", api],
              "smali")
        return (tmp / "out.dex").read_bytes(), extra
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class YoutubeSigninPassthrough(Patch):
    id = "frame.youtube_signin_passthrough"
    title = "YouTube VR: main panel clickable while the sign-in pop-up is open"
    description = ("Signed out, YouTube VR opens a sign-in pop-up at start and covers its main panel with an "
                   "invisible click blocker until the pop-up is closed. In Lepton the pop-up never appears in the "
                   "headset, so the main panel can't be clicked, and its invisible panel catches the pointer in "
                   "front of you. The blocker is made inert and the pop-up closes itself after opening.")
    order = 51
    revision = 2
    needs_vr = False

    def applies(self, a):
        return a.package == PACKAGE

    def detect(self, a):
        if self.applies(a):
            return Suggestion(True, "YouTube VR's main panel is otherwise unclickable while signed out.")
        return None

    def apply(self, ctx: ApkContext) -> bool:
        jar = toolchain.overport_jar()
        if not jar:
            ctx.checks.append(("YouTube sign-in blocker", False, "OVRPort (smali) not installed"))
            return False
        names = sorted(n for n in ctx.ws.names() if re.fullmatch(r"classes\d*\.dex", n))
        for name in names:
            data = ctx.ws.read(name)
            if b"setOnGenericMotionListener" not in data:
                continue
            res = rewrite_dex(data, jar)
            if res:
                ctx.ws.put(name, res[0])
                ctx.notes.append(f"{name}: sign-in pop-up's click blocker made inert")
                ctx.checks.append(("YouTube sign-in blocker", True, "main panel takes clicks while signed out"))
                if res[1]:
                    extra = f"classes{len(names) + 1}.dex"
                    ctx.ws.put(extra, res[1])
                    ctx.notes.append(f"{extra}: sign-in pop-up closes itself (its invisible panel caught the pointer)")
                    ctx.checks.append(("YouTube sign-in pop-up", True, f"closes itself after opening ({extra})"))
                else:
                    ctx.checks.append(("YouTube sign-in pop-up", False, "close button not recognised: the "
                                       "invisible pop-up can still catch the pointer in front of you"))
                return True
        ctx.checks.append(("YouTube sign-in blocker", False, "blocker not recognised"))
        return False


register(YoutubeSigninPassthrough)

"""Game page: a hero with the one-click action, where the game is installed, what FramePort will do, and the full
patch list tucked under "Advanced"."""
from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

import flet as ft

from ... import pipeline
from ...analysis.detect import android_version, too_new_android
from ...artwork import thumbs
from ...core import library
from ...i18n import tr, tr_n
from ...patches import base
from ...recommend import catalog, engine
from .. import components as C
from .. import glyphs as G
from .. import theme as T
from ..help import HELP
from ..menus import RECIPE_HELP

if TYPE_CHECKING:
    from ..app import FramePortApp

CATEGORY_TITLES = {"frame": tr("Steam Frame patches"), "overport": tr("Patches from OVRPort"),
                   "adapter": tr("Game settings"), "device": tr("Files and settings on the Frame"),
                   "pcvr": tr("PC VR (Proton and Revive)")}


def plain_reason(reason: str, default_on: bool = False) -> str:
    """Why a patch is on, in plain words (the exact reason is shown with technical details). Recipes store the
    reason text from when they were made, so this also covers older wordings."""
    low = reason.lower()
    if low.startswith("known-good recipe"):
        return tr("From the tested recipe for this game")
    if low in ("enabled by you.", "set by you.", "enabled by user."):
        return tr("Turned on by you")
    if low.startswith("suggested by log triage"):
        return tr("Suggested after a launch test")
    if low.startswith("needed by") or low.startswith("required by"):
        return tr("Needed by another patch")
    if low.startswith("applied automatically"):
        return tr("Added automatically when needed")
    if default_on or "default" in low or low.startswith(("recommended for every", "required for every")):
        return tr("Standard for every game")
    return tr("Suggested for this game")


def should_ask_to_share(g: dict, installed: bool) -> bool:
    """Invite the user to share a recipe: an untested Quest/Android game that they have installed, launch-tested or
    played, or a catalog recipe still marked unknown / with issues once they have played it or it passed a launch
    test (it may work now: GitHub #310/#329 asked how to say so). Not after sharing or dismissing it."""
    r = g.get("recipe") or {}
    if g.get("kind") in ("rift", "linux") or g.get("shared_config") or g.get("share_dismissed"):
        return False
    tried = (g.get("last_test") or {}).get("verdict") == "pass" or bool(g.get("last_played"))
    status = r.get("status", "unknown")
    if str(r.get("source", "")).startswith("catalog"):
        return status in ("unknown", "issues") and tried
    return status == "unknown" and (installed or tried)


def _ago(t: float | None) -> str:
    if not t:
        return ""
    d = time.time() - t
    return tr("just now") if d < 90 else tr("{int} min ago").format(int=int(d / 60)) if d < 3600 else \
        tr("{int} h ago").format(int=int(d / 3600)) if d < 86400 else time.strftime("%b %d", time.localtime(t))


class GameView:
    def __init__(self, app: FramePortApp, package: str, advanced: bool = False, show_all: bool = False):
        self.app, self.package, self.advanced, self.show_all = app, package, advanced, show_all
        from .library import twins

        self.g = library.game(package)
        self.games = library.games()
        self.twins = twins(self.games)
        self.rift = bool(self.g) and self.g.get("kind") == "rift"
        self.linux = bool(self.g) and self.g.get("kind") == "linux"  # native arm64 app: installed as it is

    # ---------------------------------------------------------------- hero
    def hero(self) -> ft.Control:
        app, g, pkg = self.app, self.g, self.package
        from .library import display_title

        a = g["analysis"]
        art = thumbs.url(pkg, ("hero", "landscape", "portrait", "square", "banner"), 1280, wait=False)
        platform = C.platform(g)[1]
        facts = " · ".join(x for x in (platform, *(() if self.linux else (a.get("engine"), a.get("xr"))))
                           if x and x not in ("?", "none"))
        recipe = g.get("recipe") or {}
        chips = [C.status_chip(recipe.get("status", "unknown"))]
        st = C.install_state(g, app.frame_info)
        if st in ("installed", "outdated"):
            chips.append(C.install_badge(st))
        if self.rift and pkg in app.pc_installs():
            chips.append(C.install_badge("on_pc"))
        actions = self.actions()
        self._wash = ft.Container(left=0, right=0, top=0, bottom=0, border_radius=T.RADIUS)  # cover tint (_tint)
        self._hero = ft.Container(
            ft.Stack([
                C.art_fill(art, radius=T.RADIUS, hero=True, left=0, right=0, top=0, bottom=0,
                           placeholder_icon=C.platform_icon(g)),
                ft.Container(left=0, right=0, top=0, bottom=0, border_radius=T.RADIUS, gradient=ft.LinearGradient(
                    begin=ft.Alignment.CENTER_LEFT, end=ft.Alignment.CENTER_RIGHT,
                    colors=[T.soft(T.BG, 0.97), T.soft(T.BG, 0.80), T.soft(T.BG, 0.25)], stops=[0.0, 0.45, 1.0])),
                self._wash,
                ft.Container(ft.Row([
                    ft.Column([
                        C.ghost(tr("Library"), ft.Icons.ARROW_BACK_ROUNDED, lambda e: app.go("library")),
                        ft.Container(expand=True),
                        C.meta(facts.upper(), T.TEXT_2, weight=ft.FontWeight.W_600),
                        ft.Text(display_title(g, self.twins), size=T.px(34), weight=ft.FontWeight.W_800, color=T.TEXT,
                                max_lines=2, overflow=ft.TextOverflow.ELLIPSIS),
                        ft.Row(chips, spacing=T.S2, wrap=True),
                        ft.Container(height=T.S2),
                        actions,
                    ], spacing=T.S2, expand=True),
                ]), padding=ft.Padding(T.S4, T.S3, T.S5, T.S5), left=0, right=0, top=0, bottom=0),
            ]),
            height=T.px(330), border_radius=T.RADIUS, border=ft.Border.all(1, T.BORDER))
        return self._hero

    def _tint(self, tint: str | None) -> None:
        """The cover's colour (thumbs.compute_tint, already clamped dark): a soft glow around and inside the hero and
        a very faint wash at the top of the page. Properties only, so it can arrive after the page is on screen."""
        if not tint:
            return
        self._hero.shadow = ft.BoxShadow(blur_radius=T.px(90), spread_radius=0, color=T.soft(tint, 0.18),
                                         offset=ft.Offset(0, T.px(10)))
        # from the lower left, behind the title and buttons (dark enough there for the text: ≤ 0.18 on the BG fade)
        self._wash.gradient = ft.RadialGradient(center=ft.Alignment(-0.7, 1.0), radius=1.3,
                                                colors=[T.soft(tint, 0.18), T.soft(tint, 0.0)])
        self._backdrop.gradient = ft.LinearGradient(begin=ft.Alignment.TOP_CENTER, end=ft.Alignment.BOTTOM_CENTER,
                                                    colors=[T.soft(tint, 0.08), T.soft(tint, 0.0)])

    def _fill_tint(self) -> None:
        """Background thread: compute a missing tint, then colour this page if it is still the one shown."""
        tint = thumbs.compute_tint(self.package)
        app = self.app
        if tint and app.route[0] == "game" and app.route[1:2] == (self.package,) and app.game_view is self:
            self._tint(tint)
            C.update(self._hero, self._backdrop)

    def actions(self) -> ft.Control:
        app, g, pkg = self.app, self.g, self.package
        job = app.jobs.busy_with(pkg)
        if job:
            # the install as a transit: the game crossing the portal; app._on_job updates it on every tick
            transit = C.Transit()
            transit.set(job, **app.transit_info(job))
            app.hero_transit = (pkg, transit)
            return ft.Row([
                ft.Container(transit.control, width=T.px(460), padding=ft.Padding(T.S4, T.S3, T.S4, T.S3),
                             bgcolor=T.soft(T.SURFACE, 0.92), border=ft.Border.all(1, T.BORDER),
                             border_radius=T.RADIUS_SM, ink=True, tooltip=tr("Activity"),
                             on_click=lambda e: app.show_activity(True)),
                C.ghost(tr("Cancel"), ft.Icons.CLOSE_ROUNDED, lambda e: app.jobs.cancel(job)),
            ], spacing=T.S2, vertical_alignment=ft.CrossAxisAlignment.END)
        app.hero_transit = None
        buttons: list[ft.Control] = []
        plays = app.play_options(g)
        for i, (label, icon, handler, disabled, tip) in enumerate(plays + app.install_options(g)):
            if i < len(plays) and not disabled:
                handler = self._starting(i, handler, tr("Starting on Frame…") if label == tr("Play on Frame")
                                         else tr("Starting on this PC…"))
            buttons.append(C.primary(label, icon, handler, disabled, tip, big=True) if i == 0 else
                           C.secondary(label, icon, handler, disabled, tip))
        if C.is_media_player(g) and g.get("kind") != "rift" and app.frame_state == "connected" and \
                C.install_state(g, app.frame_info) in ("installed", "outdated"):
            buttons.append(C.secondary(tr("Add videos"), ft.Icons.VIDEO_LIBRARY_OUTLINED,
                                       lambda e: app.go("files", pkg), False,
                                       tr("Upload videos into this player's storage on the Frame.")))
        if g.get("kind") not in ("rift", "linux") and app.frame_state == "connected" and \
                C.install_state(g, app.frame_info) in ("installed", "outdated"):
            buttons.append(C.secondary(tr("Back up saves"), ft.Icons.SAVE_ROUNDED,
                                       lambda e: app.backup_saves(pkg)))
        # "…": the game's menu (app.popmenu, built when it opens) under the button; the tap's local + global
        # positions give the button's box (Flet can't report where a control is)
        size = T.px(40)
        btn = ft.Container(ft.Icon(ft.Icons.MORE_HORIZ_ROUNDED, color=T.TEXT_2, size=T.ICON_M), width=size,
                           height=size, border_radius=size / 2, alignment=ft.Alignment.CENTER,
                           tooltip=tr("More actions"))

        def hover(e):
            btn.bgcolor = T.soft(T.TEXT, 0.08) if e.data in (True, "true") else None
            C.update(btn)
        btn.on_hover = hover

        def down(e):
            gx, gy = e.global_position.x, e.global_position.y
            lx, ly = (e.local_position.x, e.local_position.y) if e.local_position else (size / 2, size / 2)
            self._more_box = (gx - lx, gy - ly, gx - lx + size, gy - ly + size)
            self.open_more_menu()
        self.more_button = ft.GestureDetector(content=btn, on_tap_down=down, mouse_cursor=ft.MouseCursor.CLICK)
        self.hero_buttons = ft.Row(buttons + [self.more_button], spacing=T.S2, wrap=True,
                                   vertical_alignment=ft.CrossAxisAlignment.CENTER)
        return self.hero_buttons

    def open_more_menu(self, at=None) -> None:
        """The game's "…" menu: at `at`, else under the "…" button (once it was clicked), else near the hero."""
        entries = self.app.game_actions(self.package, quick=False)
        box = getattr(self, "_more_box", None)
        if at is not None or box is None:
            self.app.popmenu.show(entries, at=at or (T.px(560), T.px(300)))
        else:
            self.app.popmenu.show(entries, below=box)

    def _starting(self, i: int, handler, text: str):
        """A Play button that starts the game, then says "Starting on Frame…" with a spinner for as long as a card's
        Play shows it (CoverButton.STARTING_S) — the click visibly did something while Steam brings the game up."""
        def go(e):
            handler(e)
            row = self.hero_buttons
            old = row.controls[i]
            busy = (C.primary(text, C.spinner("s", T.ON_ACCENT), lambda e: None, big=True) if i == 0 else
                    C.secondary(text, C.spinner("s"), lambda e: None))
            row.controls[i] = busy
            C.update(row)

            async def restore():
                import asyncio

                await asyncio.sleep(C.CoverButton.STARTING_S)
                if row.controls[i] is busy:
                    row.controls[i] = old
                    C.update(row)
            try:
                e.control.page.run_task(restore)
            except Exception:  # noqa: BLE001 - the page went away meanwhile
                pass
        return go

    # ---------------------------------------------------------------- sections
    def where(self) -> ft.Control:
        app, g, pkg = self.app, self.g, self.package
        cards = []
        st = C.install_state(g, app.frame_info)
        last = g.get("last_test") or {}
        diff = C.settings_diff(g, app.frame_info)
        if diff:
            def names(ids):
                return ", ".join(tr(base.get(i).title) if i in base.REGISTRY else i for i in ids)
            changed = "; ".join(filter(None, [tr("on: {names}").format(names=names(diff[0])) if diff[0] else "",
                                              tr("off: {names}").format(names=names(diff[1])) if diff[1] else ""]))
        frame_line = {"installed": tr("Installed"),
                      "outdated": (tr("Installed · patches changed ({changed}) — update to apply")
                                   .format(changed=changed) if diff else tr("Installed · a newer build is ready")),
                      "missing": tr("Not installed"), None: tr("Frame not connected")}[st]
        frame_ok = st in ("installed", "outdated")

        def log_button(on_pc: bool) -> list[ft.Control]:
            # the last launch test's full log, on the card of the place it ran
            path = last.get("log_path")
            if not path or (last.get("target") == "This PC") != on_pc:
                return []
            return [C.icon_btn(ft.Icons.DESCRIPTION_OUTLINED, tr("Last launch test's log"),
                               lambda e: app.show_log_file(path, app._title(pkg)))]
        # Oculus/LibOVR Rift games need Revive, which can't run on the Frame — be honest about it
        patches = (g.get("recipe") or {}).get("patches", {})
        rift_oculus = self.rift and "pcvr.revive" in patches
        rift_repack = self.rift and "pcvr.repack_launcher" in patches
        rift_platform = self.rift and (g["analysis"].get("extra") or {}).get("platform_sdk")
        frame_color = (T.TEXT_3 if (rift_oculus or rift_platform) and not frame_ok else
                       T.OK if st == "installed" else T.WARN if st == "outdated" else T.TEXT_3)
        drive = C.frame_drive(g, app.frame_info) if frame_ok else None  # a microSD card (GitHub #90)
        frame_line += C.drive_note(drive)
        if drive and drive.get("missing"):
            frame_color = T.WARN
        frame_sub = (tr("Oculus game: it needs Revive, which doesn't run on the Frame. Play it on this PC.")
                     if rift_oculus else
                     tr("Needs the Meta Horizon app for its license check, so it crashes on the Frame. Play it on "
                     "this PC.") if rift_platform else
                     tr("Uses its own Revive — experimental on the Frame") if rift_repack and not last else
                     C.test_line(last.get("verdict"), last.get("milestone")) if last
                     else tr("Runs directly — no Revive needed") if self.rift else
                     tr("Runs directly on SteamOS, from the Frame's Steam library") if self.linux else "")
        cards.append(self.target_card(
            G.FRAME, tr("Steam Frame"), frame_line, frame_color, frame_sub,
            log_button(False) + ([
                C.icon_btn(G.TEST, C.tip(tr("Launch test on the Frame. ") + HELP["launch_test"]),
                           lambda e: app.test_game(pkg, "frame"), not frame_ok),
                C.icon_btn(ft.Icons.DELETE_OUTLINE_ROUNDED, C.tip(tr("Uninstall from the Frame. ") + HELP["uninstall"]),
                           lambda e: app.uninstall(pkg, "frame"), not frame_ok)] if frame_ok else [])))
        if self.rift:
            dep = app.pc_installs().get(pkg)
            cards.append(self.target_card(
                G.PC, tr("This PC (Steam and Revive)"),
                (tr("In your Steam library · launch settings changed — update it") if C.pc_outdated(g, dep) else
                 tr("In your Steam library")) if dep else tr("Not installed"),
                (T.WARN if C.pc_outdated(g, dep) else T.PC) if dep else T.TEXT_3,
                (tr("Revive {value} · {value2} backend")
                 .format(value=dep.get('revive_version') or '', value2=dep.get('backend') or 'openxr')
                 if dep.get("revive_win") else tr("Its own Revive · runs the game directly")
                 if dep.get("launch") == "repack" else tr("Runs the game directly")) if dep else "",
                log_button(True) + ([C.icon_btn(G.TEST, tr("Launch test on this PC"),
                                                lambda e: app.test_game(pkg, "pc")),
                                     C.icon_btn(ft.Icons.DELETE_OUTLINE_ROUNDED, tr("Uninstall from this PC…"),
                                                lambda e: app.uninstall(pkg, "pc"))] if dep else [])))
        return C.section(tr("Where it's installed"), ft.Row(cards, spacing=T.S3), help="where")

    def target_card(self, icon, name, line, color, sub, buttons) -> ft.Control:
        return C.card(ft.Row([
            ft.Container(C.as_icon(icon, T.px(22), color), width=T.px(44), height=T.px(44),
                         border_radius=T.px(10), bgcolor=T.soft(color, 0.14), alignment=ft.Alignment.CENTER),
            ft.Column([C.body(name, T.TEXT, weight=ft.FontWeight.W_600), C.body(line, color, size=T.T_META)]
                      + ([C.meta(sub)] if sub else []), spacing=T.px(2), expand=True),
            *buttons,
        ], spacing=T.S3), expand=True)

    def session_callout(self) -> ft.Control | None:
        """"Last session": what FramePort found in the log of the game's last real play session on the Frame
        (pipeline.triage_session): its frame rate, each finding in plain words and its fix, a question for symptoms
        only the player sees, Dismiss."""
        from ...validate.session import shown_findings

        app, pkg = self.app, self.package
        ls = self.g.get("last_session") or {}
        findings = [f for f in shown_findings(ls) if f.get("id") not in (ls.get("answered") or [])]
        if not ls or ls.get("dismissed") or not findings:
            return None
        applied = set(ls.get("applied") or [])
        fps = ls.get("fps") or {}
        head = tr("Last session · ended {ago}").format(ago=_ago(ls.get("ended") or ls.get("time")))
        if fps:
            head += " · " + tr("{fps} fps on a {hz} Hz display").format(fps=f"{fps['median']:g}", hz=fps["target"])
        rows: list[ft.Control] = [ft.Row([C.body(head, T.TEXT, weight=ft.FontWeight.W_600),
                                          C.help_icon("last_session")], spacing=T.px(4))]
        for f in findings:
            sugg = list(f.get("suggest") or [])
            done = bool(sugg) and set(sugg) <= applied
            buttons: list[ft.Control] = []
            if f.get("question") and sugg and not done:
                buttons += [C.meta(f["question"], T.TEXT),
                            C.secondary(tr("Yes, fix it"), ft.Icons.HEALING_OUTLINED,
                                        lambda e, s=sugg, i=f["id"]: app.apply_session_fix(pkg, s, i)),
                            C.ghost(tr("No"), on_click=lambda e, i=f["id"]: app.answer_session_question(pkg, i))]
            elif sugg and not done:
                live = pipeline.adapter_only(sugg)
                buttons.append(C.secondary(tr("Try this setting") if live else tr("Rebuild with this patch"),
                                           ft.Icons.HEALING_OUTLINED, lambda e, s=sugg: app.apply_session_fix(pkg, s),
                                           tooltip=C.tip(tr("Changes: ") + ", ".join(sugg))))
            elif done:
                buttons.append(C.meta(tr("Done — start the game again to see whether it helped."), T.OK))
            if f.get("report"):
                buttons.append(C.ghost(tr("Report a problem…"), ft.Icons.BUG_REPORT_OUTLINED,
                                       lambda e: app.report_problem_dialog(pkg)))
            rows.append(ft.Column([C.body(f["diagnosis"], T.TEXT_2, selectable=True),
                                   *([ft.Row(buttons, spacing=T.S2, run_spacing=T.S2, wrap=True)] if buttons else [])],
                                  spacing=T.px(6)))
        rows.append(ft.Row([C.ghost(tr("Dismiss"), on_click=lambda e: app.dismiss_session(pkg))]))
        severe = any(f.get("severity") in ("fatal", "error") for f in findings)
        return C.callout(ft.Column(rows, spacing=T.S2), "warn" if severe else "info", ft.Icons.HISTORY_ROUNDED)

    def notes(self) -> list[ft.Control]:
        g, pkg = self.g, self.package
        recipe = library.recipe_from_dict(g["recipe"])
        entry = catalog.lookup(pkg)
        out = []
        session = self.session_callout()
        if session is not None:
            out.append(session)
        if not self.rift and not self.linux and self.app.frame_state == "connected":
            from ...patches.applicability import uses_scene
            from .frame import room_state

            if uses_scene(library.analysis_from_dict(g["analysis"])):
                state = room_state(self.app)
                if state["status"] is not None and not state["status"].get("room"):
                    out.append(C.callout(ft.Column([
                        C.body(tr("Scan your room for mixed reality"), T.TEXT),
                        C.body(tr(HELP["mr_room"])),
                        C.secondary(tr("Room setup"), ft.Icons.VIEW_IN_AR_ROUNDED,
                                    lambda e: self.app.go("frame")),
                    ], spacing=T.S2), "info"))
        extra = g["analysis"].get("extra", {})
        missing =C.missing_libraries(g, self.app.frame_info) if self.linux else []
        if missing:
            out.append(C.callout(ft.Column([
                C.body(tr("It won't start on the Frame: SteamOS lacks these libraries and the app doesn't include "
                          "them. Install a build that includes them."),
                       T.TEXT),
                C.meta(", ".join(missing), T.TEXT_2, selectable=True)], spacing=T.px(4)), "error",
                ft.Icons.EXTENSION_OFF_OUTLINED))
        if self.rift and g.get("exe_confirmed") is False:
            out.append(C.callout(ft.Row([
                C.body(tr("FramePort picked {value} to start this game, but isn't sure. Check it before "
                          "installing.").format(value=g.get('exe', '').rsplit('/', 1)[-1]),
                       T.TEXT, expand=True),
                C.secondary(tr("Check…"), ft.Icons.TERMINAL_ROUNDED, lambda e: self.app.choose_exe(pkg))]), "warn",
                ft.Icons.HELP_OUTLINE_ROUNDED))
        if self.rift and extra.get("platform_sdk"):
            out.append(C.callout(tr("It checks your Oculus license: it needs the Oculus app on this PC and may quit "
                                    "right after starting."),
                                 "warn"))
        installed = C.install_state(g, self.app.frame_info) in ("installed", "outdated")
        if should_ask_to_share(g, installed):
            def dismiss(e):
                library.set_fields(pkg, share_dismissed=True)
                self.app.render()
            out.append(C.callout(ft.Column([
                C.body(tr("Tried it in the headset? Share how it runs, and your recipe can become the built-in one "
                          "for everyone."), T.TEXT),
                ft.Row([
                    C.secondary(tr("It works: share…"), ft.Icons.THUMB_UP_OUTLINED,
                                lambda e: self.app.share_config_dialog(pkg, "works")),
                    C.secondary(tr("It has issues: share…"), ft.Icons.BUILD_CIRCLE_OUTLINED,
                                lambda e: self.app.share_config_dialog(pkg, "issues")),
                    C.ghost(tr("It doesn't run: report…"), ft.Icons.BUG_REPORT_OUTLINED,
                            lambda e: self.app.report_problem_dialog(pkg)),
                    C.ghost(tr("Not now"), on_click=dismiss),
                ], spacing=T.S2, run_spacing=T.S2, wrap=True),
            ], spacing=T.S2), "info", ft.Icons.VOLUNTEER_ACTIVISM_OUTLINED))
        conflicts = catalog.merge_conflicts(pkg) if recipe.source == "catalog (user)" else []
        if conflicts:
            # the catalog changed settings the user's saved recipe changed too: theirs were kept (GitHub #440/#480)
            def keep_mine(e):
                catalog.keep_user_entry(pkg)
                self.app.render()
            out.append(C.callout(ft.Column([
                C.body(tr("FramePort's tested recipe for this game was updated. Its other changes were added to your "
                          "saved recipe, but your own choice was kept for: {items}.").format(
                              items=", ".join(conflicts)), T.TEXT),
                ft.Row([
                    C.secondary(tr("Use the tested recipe…"), ft.Icons.AUTO_FIX_HIGH_ROUNDED,
                                lambda e: self.app.reset_recipe(pkg)),
                    C.ghost(tr("Keep mine"), on_click=keep_mine),
                ], spacing=T.S2, run_spacing=T.S2, wrap=True),
            ], spacing=T.S2), "info", ft.Icons.NEW_RELEASES_OUTLINED))
        if g.get("catalog_update") and recipe.source == "user":
            def take_update(e):
                from ... import pipeline

                pipeline.apply_catalog_update(pkg)
                self.app.toast(tr("New recipe applied. Click Update on Frame to install it."))
                self.app.render()
            out.append(C.callout(ft.Row([
                C.body(tr("A newer tested recipe is available. It wasn't applied because you changed this game's "
                          "settings."), T.TEXT, expand=True),
                C.secondary(tr("Use the new recipe"), ft.Icons.AUTO_FIX_HIGH_ROUNDED, take_update)],
                vertical_alignment=ft.CrossAxisAlignment.CENTER), "info", ft.Icons.NEW_RELEASES_OUTLINED))
        from .link_dialog import link_check_text, link_update_text, update_from_link

        link_update = link_update_text(g)
        if link_update:
            out.append(C.callout(ft.Row([
                C.body(link_update, T.TEXT, expand=True),
                C.secondary(tr("Download update"), ft.Icons.SYSTEM_UPDATE_ROUNDED,
                            lambda e: update_from_link(self.app, [pkg]))]), "info", ft.Icons.SYSTEM_UPDATE_ROUNDED))
        link_check = link_check_text(g)
        if link_check and not self.app.jobs.busy_with(pkg):
            # the automatic check runs every 6 h: this asks the install link now
            out.append(ft.Row([
                C.meta(link_check, expand=True),
                C.secondary(tr("Check for updates"), ft.Icons.REFRESH_ROUNDED,
                            lambda e: update_from_link(self.app, [pkg]))],
                vertical_alignment=ft.CrossAxisAlignment.CENTER))
        if g.get("steam_name_stale") and installed:
            out.append(C.callout(ft.Row([
                C.body(tr("The Frame's Steam library still shows the old name."), T.TEXT, expand=True),
                C.secondary(tr("Update name on Frame"), ft.Icons.DRIVE_FILE_RENAME_OUTLINE_OUTLINED,
                            lambda e: self.app.update_steam_art(pkg))]), "info",
                ft.Icons.DRIVE_FILE_RENAME_OUTLINE_OUTLINED))
        elif g.get("steam_art_stale") and installed:
            out.append(C.callout(ft.Row([
                C.body(tr("The Frame's Steam library still shows the old artwork."), T.TEXT, expand=True),
                C.secondary(tr("Update art on Frame"), ft.Icons.IMAGE_OUTLINED,
                            lambda e: self.app.update_steam_art(pkg))]), "info", ft.Icons.IMAGE_OUTLINED))
        min_sdk = extra.get("min_sdk")
        too_new = not self.rift and not self.linux and too_new_android(min_sdk)
        if too_new:
            # whatever the recipe says: the manifest asks for a newer Android (a warning only, a launch test decides)
            out.append(C.callout(tr("It needs Android {version}; the Frame has Android 11. Such apps often crash at "
                                    "start, but not always: a launch test tells.").format(
                                        version=android_version(min_sdk), api=min_sdk),
                                 "warn", ft.Icons.PHONELINK_ERASE_ROUNDED))
        if pipeline.missing_obb(g):
            out.append(C.callout(tr("Game data (.obb) is missing. Put it in a folder named {package} next to the APK "
                                    "and add the folder again.").format(package=pkg), "error",
                                 ft.Icons.FOLDER_OFF_OUTLINED))
        renamed = pipeline.renamed_obbs(g)  # a download's main.203.<pkg>-003.obb (#450/#481): fixed on the Frame
        if renamed:
            out.append(C.callout(tr("Data files with a changed name are installed on the Frame under the name the "
                                    "game looks for; the files on this PC stay as they are: {files}").format(
                                        files=", ".join(f"{o.name} → {o.wanted}" for o in renamed)),
                                 "info", ft.Icons.DRIVE_FILE_RENAME_OUTLINE_OUTLINED))
        notes = {  # names FramePort can't fix by itself: a renamed build's OBB next to the original APK (#129), …
            "another-app": tr("{name} is named for another app, so the game won't find it. Rename it to {wanted}, "
                              "scan again and install it again."),
            "duplicate": tr("{name} looks like a copy of {wanted}, which is there too. The game only reads "
                            "{wanted}, so the copy can go."),
            "ambiguous": tr("Several data files could be {wanted} (for example {name}). Keep the right one, "
                            "rename it to {wanted}, scan again and install it again."),
            "unclear-version": tr("{name} has no version number in its name, so the number at its end may be the "
                                  "version. Rename it to the name the game expects (for example {wanted}), scan again "
                                  "and install it again."),
        }
        for o in pipeline.misnamed_obbs(g):
            out.append(C.callout(notes[o.reason].format(name=o.name, wanted=o.wanted), "warn",
                                 ft.Icons.DRIVE_FILE_RENAME_OUTLINE_OUTLINED))
        web = (extra.get("web_wrapper") or None) if not self.rift and not self.linux else None
        if web:
            out.append(C.callout(ft.Column([
                C.body(tr("This is a website in an app: it opens in Meta's browser, which the Frame doesn't "
                          "have. If nothing opens, visit the website in a browser."), T.TEXT)]
                + ([C.meta(web["url"], T.TEXT_2, selectable=True)] if web.get("url") else []), spacing=T.px(4)),
                "warn", ft.Icons.LANGUAGE_ROUNDED))
        # a Google Daydream / Cardboard build (no Oculus support in it): its VR has no way to the headset (#335)
        gvr = (extra.get("google_vr") if not self.rift and not self.linux and extra.get("vr_kind") != "quest"
               else "")
        if gvr:
            out.append(C.callout(tr("This is a Google {platform} VR build. Its VR can't reach the Frame's headset, so "
                                    "it runs as a flat window at best, usually without working controls. An Oculus "
                                    "build of the game (Meta Quest, Oculus Go or Gear VR) works the normal way.")
                                 .format(platform="Daydream" if gvr == "daydream" else "Cardboard"),
                                 "warn", ft.Icons.VIEW_IN_AR_ROUNDED))
        static = " ".join(engine.blocker_notes(library.analysis_from_dict(g["analysis"]))) \
            if (too_new or web or gvr) else ""
        if static and recipe.notes.strip() == static:
            pass  # the recipe's note says the same (shown above)
        elif recipe.status == "unsupported":
            out.append(C.callout(recipe.notes or tr("This game can't run on the Steam Frame."), "error"))
        elif recipe.notes and not (self.rift and extra.get("platform_sdk")):
            out.append(C.callout(recipe.notes, "info"))
        if entry and entry.pcvr_alternative:
            out.append(C.callout(tr("PC VR alternative: {pcvr_alternative}")
                                 .format(pcvr_alternative=entry.pcvr_alternative), "pc"))
        from .library import counterparts

        links = []
        for r in counterparts(g, self.games):
            other_rift = r.get("kind") == "rift"
            links.append(C.ghost(tr("Also in your library: {value} version")
                                 .format(value=tr("Rift") if other_rift else tr("Quest")),
                                 G.PC if other_rift else G.FRAME,
                                 lambda e, p=r["package"]: self.app.open_game(p), color=T.ACCENT))
        if links:
            out.append(ft.Row(links, spacing=T.S2, wrap=True))
        warns = engine.warnings(recipe, library.analysis_from_dict(g["analysis"]) if g.get("analysis") else None)
        if warns:
            out.append(C.callout("\n".join(warns), "warn"))
        return out

    def about(self) -> ft.Control | None:
        from ...artwork import details as det

        d = self.g.get("details") or {}
        shots = det.screenshot_files(self.package)
        if not d.get("description") and not shots and not d.get("genres"):
            if "details" in self.g:
                return None
            return C.section(tr("About this game"), C.card(ft.Row([
                C.spinner(),
                C.meta(tr("Looking up the store description and screenshots…"))], spacing=T.S2)))
        parts: list[ft.Control] = []
        if shots:
            strip = ft.Row(spacing=T.S3, scroll=ft.ScrollMode.AUTO)
            for i, shot in enumerate(shots):
                url = thumbs.asset_url(thumbs.thumb(shot, 480, shot.stem))
                strip.controls.append(ft.Container(
                    C.art_fill(url, radius=T.RADIUS_SM, width=T.px(256), height=T.px(144)), border_radius=T.RADIUS_SM,
                    on_click=lambda e, i=i: self.lightbox(shots, i), ink=True, tooltip=tr("View screenshot")))
            parts.append(strip)
        facts = [(k, d.get(k)) for k in ("developer", "publisher", "release_date") if d.get(k)]
        if facts:
            parts.append(ft.Row([ft.Column([C.meta({"developer": "Developer", "publisher": "Publisher",
                                                     "release_date": "Released"}[k]), C.body(v, T.TEXT)],
                                           spacing=T.px(2))
                                 for k, v in facts], spacing=T.S6, wrap=True))
        if d.get("genres"):
            parts.append(ft.Row([C.pill(g, T.TEXT_2) for g in d["genres"][:8]], spacing=T.px(6), wrap=True))
        text = det.plain_description(d.get("description") or d.get("short") or "")
        if text:
            long = len(text) > 480
            short = text[:480].rsplit(" ", 1)[0] + "…"
            body = C.body(short if long else text, T.TEXT, selectable=True)
            parts.append(body)
            if long:
                state = {"open": False}

                def more(e):
                    state["open"] = not state["open"]
                    body.value = text if state["open"] else short
                    e.control.content = tr("Show less") if state["open"] else tr("Show more")
                    body.update()
                    e.control.update()
                parts.append(C.ghost(tr("Show more"), on_click=more, color=T.ACCENT))
        links = det.store_links(d)
        if links:
            parts.append(ft.Row([C.ghost(label, ft.Icons.OPEN_IN_NEW_ROUNDED, color=T.ACCENT, url=url)
                                 for label, url in links], spacing=T.S2, wrap=True))
        names = {"oculusdb": "Meta store (OculusDB)", "steam": "Steam store", "sidequest": "SideQuest listing"}
        src = ", ".join(names.get(s, s) for s in d.get("sources") or [])
        return C.section(tr("About this game"), C.card(ft.Column(parts, spacing=T.S4)),
                         subtitle=tr("From the {src}").format(src=src) if src else None)

    def lightbox(self, shots: list, index: int) -> None:
        page = self.app.page
        state = {"i": index}
        img = ft.Image(src=thumbs.asset_url(shots[index]), fit=ft.BoxFit.CONTAIN, width=T.px(1100), height=T.px(620),
                       border_radius=T.RADIUS_SM)
        counter = C.meta(f"{index + 1} / {len(shots)}")

        def show(delta):
            state["i"] = (state["i"] + delta) % len(shots)
            img.src = thumbs.asset_url(shots[state["i"]])
            counter.value = f"{state['i'] + 1} / {len(shots)}"
            img.update()
            counter.update()
        page.show_dialog(C.viewer(
            ft.Container(ft.Column([img, ft.Row([
                C.icon_btn(ft.Icons.CHEVRON_LEFT_ROUNDED, tr("Previous"), lambda e: show(-1)), counter,
                C.icon_btn(ft.Icons.CHEVRON_RIGHT_ROUNDED, tr("Next"), lambda e: show(1)),
                ft.Container(expand=True), C.ghost(tr("Close"), on_click=lambda e: page.pop_dialog())])],
                spacing=T.S2, tight=True), width=T.px(1100))))

    def tags(self) -> ft.Control:
        from .library import all_tags, auto_tags, normalize_tag, user_tags

        pkg = self.package
        row = ft.Row(spacing=T.S2, run_spacing=T.S2, wrap=True)

        def save(tags):
            library.set_fields(pkg, tags=tags)
            self.g = library.game(pkg)
            fill()
            row.update()

        def remove(tag):
            save([t for t in user_tags(self.g) if t != tag])

        def add(e):
            tag = normalize_tag(e.control.value)
            e.control.value = ""
            if tag and tag.lower() not in {t.lower() for t in user_tags(self.g)}:
                save(user_tags(self.g) + [tag])
            else:
                e.control.update()

        field = C.field(hint_text=tr("Add a tag"), width=T.px(150), text_size=T.T_META, border_radius=T.px(20),
                        content_padding=ft.Padding(T.px(12), T.px(6), T.px(12), T.px(6)), on_submit=add)

        def fill():
            mine = user_tags(self.g)
            chips = [ft.Container(ft.Row([C.body(t, T.TEXT, size=T.T_META),
                                          ft.Icon(ft.Icons.CLOSE_ROUNDED, size=T.px(13), color=T.TEXT_2)],
                                         spacing=T.px(4), tight=True),
                                  bgcolor=T.ACCENT_SOFT, border_radius=T.px(20),
                                  padding=ft.Padding(T.px(10), T.px(5), T.px(8), T.px(5)),
                                  on_click=lambda e, t=t: remove(t), tooltip=tr("Remove tag"), ink=True)
                     for t in mine]
            chips += [ft.Container(C.meta(t), border=ft.Border.all(1, T.BORDER), border_radius=T.px(20),
                                   padding=ft.Padding(T.px(10), T.px(5), T.px(10), T.px(5)),
                                  tooltip=tr("Added automatically from the engine, VR API or store genre."))
                      for t in auto_tags(self.g) if t.lower() not in {m.lower() for m in mine}]
            used = {x for g in self.games for x in user_tags(g)}
            suggestions = [t for t in all_tags(self.games) if t in used and t not in mine][:6]
            chips.append(field)
            chips += [ft.Container(C.meta("+ " + t, T.ACCENT), padding=ft.Padding(T.px(6), T.px(5), T.px(6), T.px(5)),
                                   on_click=lambda e, t=t: save(user_tags(self.g) + [t]), tooltip=tr("Add this tag"),
                                   border_radius=T.px(20), ink=True)
                      for t in suggestions]
            row.controls = chips
        fill()
        return C.section(tr("Tags"), row, subtitle=tr("Group and filter your library"), help="tags")

    def linux_summary(self) -> ft.Control:
        """A Linux app has nothing to patch: what FramePort installs, and how it starts."""
        g, pkg = self.g, self.package
        extra = (g.get("analysis") or {}).get("extra") or {}
        vr = bool(extra.get("openxr"))
        lead = tr("Installs the app unchanged, unpacked on the Frame, with an entry in its Steam library") \
            if extra.get("appimage") else tr("Installs the app unchanged, with an entry in the Frame's Steam library")
        change = C.ghost(tr("Change…"), ft.Icons.TERMINAL_ROUNDED, lambda e: self.app.choose_exe(pkg)) \
            if self.app.linux_programs(g) else None
        rows = [
            C.kv(tr("Program"), ft.Row([C.body(g.get("exe") or "", T.TEXT, selectable=True)]
                                       + ([change] if change else []), spacing=T.S2, wrap=True)),
            C.kv(tr("AppImage"), tr("Yes") if extra.get("appimage") else tr("No"), "appimage"),
            C.kv(tr("Processor"), tr("Built for PCs (x86_64): runs through a translator, slower")
                 if extra.get("x86_64") else tr("Built for the Frame (arm64)"), "linux_x86"),
            C.kv(tr("VR"), tr("Yes") if vr else tr("No: a 2D app")),
            C.kv(tr("Source"), extra.get("source") or g.get("game_dir") or ""),
            C.kv(tr("Desktop Mode"), ft.Column([
                C.switch(tr("In the app menu"), value=g.get("desktop_entry", True) is not False,
                         on_change=self.set_desktop_entry),
                C.switch(tr("On the desktop"), value=g.get("desktop_icon", True) is not False,
                         disabled=g.get("desktop_entry", True) is False, on_change=self.set_desktop_icon),
            ], spacing=T.S1), "desktop_entry"),
        ]
        if extra.get("vr_overlay"):  # a SteamVR overlay app (wrist watch, fps counter, ...)
            rows.append(C.kv(tr("SteamVR overlay"), C.switch(
                tr("Start with SteamVR"), value=g.get("vr_overlay_autostart", True) is not False,
                on_change=self.set_overlay_autostart), "vr_overlay"))
        return C.section(tr("What FramePort will do"), C.card(ft.Column([
            ft.Row([ft.Icon(ft.Icons.TERMINAL_ROUNDED, color=T.PC, size=T.px(18)),
                    C.body(lead, T.TEXT, weight=ft.FontWeight.W_500, expand=True)], spacing=T.S2),
            *rows], spacing=T.S3)), help="linux_app")

    def set_desktop_entry(self, e) -> None:
        """A Linux app's Desktop Mode entry (GitHub #84): kept with the game, applied on the Frame at once when it's
        installed there (else at the next install)."""
        app, pkg, on = self.app, self.package, bool(e.control.value)

        def work():
            library.set_fields(pkg, desktop_entry=on)
            if app.frame_state == "connected" and app.target and \
                    C.install_state(self.g, app.frame_info) in ("installed", "outdated"):
                app.target.set_desktop_entry(pkg, on)
            app.toast(tr("Added to Desktop Mode") if on else tr("Removed from Desktop Mode"))
        app.run_bg(work)

    def set_desktop_icon(self, e) -> None:
        """The app's copy on Desktop Mode's desktop, apart from its menu entry (GitHub #212)."""
        app, pkg, on = self.app, self.package, bool(e.control.value)

        def work():
            library.set_fields(pkg, desktop_icon=on)
            if app.frame_state == "connected" and app.target and \
                    C.install_state(self.g, app.frame_info) in ("installed", "outdated"):
                app.target.set_desktop_entry(pkg, self.g.get("desktop_entry", True) is not False, icon=on)
            app.toast(tr("Added to the desktop") if on else tr("Removed from the desktop"))
        app.run_bg(work)

    def set_overlay_autostart(self, e) -> None:
        """A Linux overlay app started by SteamVR itself (SteamVR's auto-launch): kept with the game, applied on the
        Frame at once when it's installed there."""
        app, pkg, on = self.app, self.package, bool(e.control.value)

        def work():
            library.set_fields(pkg, vr_overlay_autostart=on)
            if app.frame_state == "connected" and app.target and \
                    C.install_state(self.g, app.frame_info) in ("installed", "outdated"):
                app.target.set_vr_overlay(pkg, on)
            app.toast(tr("Starts with SteamVR") if on else tr("Start it from the library"))
        app.run_bg(work)

    def recipe_summary(self) -> ft.Control:
        if self.linux:
            return self.linux_summary()
        recipe = library.recipe_from_dict(self.g["recipe"])
        entry = catalog.lookup(recipe.recipe_source or self.package)
        on = [base.get(pid) for pid in recipe.patches if pid in base.REGISTRY or _known(pid)]
        visible = [p for p in on if not p.default_on or p.category in ("pcvr",)]
        if entry and recipe.recipe_source:  # another game's catalog recipe, chosen by the user (#508)
            lead = (tr("Recipe of {title} from the catalog, chosen by you") if recipe.source != "user" else
                    tr("Your custom recipe, from {title}'s catalog recipe")).format(title=entry.title)
            icon, color = G.RECIPE, T.ACCENT
        elif entry and recipe.source.startswith("catalog"):
            lead = f"Known-good recipe for this game, tested {entry.verified.get('date', '')}".strip(", ")
            icon, color = G.RECIPE, T.OK
        elif recipe.source == "user":
            lead, icon, color = tr("Your custom recipe"), ft.Icons.TUNE_ROUNDED, T.ACCENT
        else:
            lead, icon, color = tr("Suggested by FramePort from the game's engine"), \
                ft.Icons.AUTO_AWESOME_ROUNDED, T.ACCENT
        chips = [ft.Container(C.body(C.patch_title(p.title), T.TEXT, size=T.T_META),
                              tooltip=C.tip(tr(recipe.reasons.get(p.id) or p.description)),
                              bgcolor=T.SURFACE_3, border_radius=T.RADIUS_XS,
                              padding=ft.Padding(T.px(10), T.px(5), T.px(10), T.px(5)))
                 for p in visible]
        base_count = len(on) - len(visible)
        if base_count > 0:
            chips.append(C.with_help(C.meta(tr("+ {base_count} standard patches").format(base_count=base_count)),
                                     "standard_fixes"))
        as_is = recipe.as_is
        flat = library.analysis_from_dict(self.g["analysis"]).vr_kind == "none" if self.g.get("analysis") else False
        if flat:
            # an Android app without VR: the APK is never changed, but launch patches (e.g. the navigation bar) apply
            lead, icon, color = tr("Android app without VR: installed unchanged and shown as a flat window"), \
                ft.Icons.TABLET_ANDROID_ROUNDED, T.PC
        elif as_is and self.rift:
            # a pre-patched Rift copy still needs a VR runtime on the Frame: Revive is added at launch, not to its files
            lead, icon, color = (tr("Your copy is installed unchanged (the Frame's copy gets launch patches)") +
                                 (tr(" · Revive provides the Oculus runtime") if "pcvr.revive" in recipe.patches
                                  else "")), \
                ft.Icons.INVENTORY_2_ROUNDED, T.PC
        elif as_is:
            lead, icon, color = tr("Installs the game unchanged: your copy is already patched"), \
                ft.Icons.INVENTORY_2_ROUNDED, T.PC
            chips = []

        def toggle_as_is(e):
            r = library.recipe_from_dict(library.game(self.package)["recipe"])
            r.as_is = bool(e.control.value)  # Revive stays as it is: it isn't a change to the game's files
            r.source = "user"
            pipeline.set_recipe(self.package, r)
            self.app.open_game(self.package, advanced=self.advanced)
        switch = C.with_help(C.switch(value=as_is, active_color=T.PC, on_change=toggle_as_is,
                                       label=(tr("Already patched: don't change the game's files") if self.rift else
                                              tr("Already patched: install unchanged"))), "as_is")
        return C.section(
            tr("What FramePort will do"),
            C.card(ft.Column([
                ft.Row([C.as_icon(icon, T.px(18), color), C.body(lead, T.TEXT, weight=ft.FontWeight.W_500,
                                                                     expand=True)], spacing=T.S2),
                ft.Row(chips, spacing=T.S2, run_spacing=T.S2, wrap=True) if chips else
                (ft.Container() if as_is else C.meta(tr("Nothing to patch: it runs unchanged."))),
                ft.Divider(),
                *([] if flat else [switch]),
                self.recipe_buttons(),
            ], spacing=T.S3)),
            action=C.ghost(tr("Hide patches") if self.advanced else tr("Customize"), ft.Icons.TUNE_ROUNDED,
                           lambda e: self.app.open_game(self.package, advanced=not self.advanced),
                           tooltip=None if self.advanced else tr("See every patch and turn them on or off.")),
            help="recipe")

    def recipe_buttons(self) -> ft.Control:
        """The recipe's actions (reset, save as known-good, share) under its card: they act on what the card shows,
        and the game's "…" menu stays shorter (GitHub #414)."""
        actions = self.app.game_actions(self.package, recipe=True)
        return ft.Row([C.ghost(label, icon, handler, tooltip=C.tip(HELP[key]))
                       for (label, icon, handler), key in zip(actions, RECIPE_HELP, strict=False)],
                      spacing=T.S1, run_spacing=T.S1, wrap=True)

    def advanced_panel(self) -> ft.Control:
        app, g, package = self.app, self.g, self.package
        recipe = library.recipe_from_dict(g["recipe"])
        analysis = library.analysis_from_dict(g["analysis"])
        shown, hidden = engine.visible_patches(analysis, recipe)
        listed = {p.id for p in (shown + hidden if self.show_all else shown)}
        state = {"recipe": recipe}
        warn = C.body("", T.WARN)
        technical = bool(library.setting("ui.patch_details", False))  # remembered for every game
        # workarounds the last build left out because OVRPort's output already had the fix (patches/upstream.py)
        superseded = (g.get("build") or {}).get("superseded") or {}
        upstream_note = tr("Left out of the last build: OVRPort now does this itself.")

        def save(r):
            r.source = "user"
            pipeline.set_recipe(package, r)
            warn.value = "\n".join(engine.warnings(r, analysis))
            C.update(warn)

        def toggle(pid):
            def handler(e):
                r = state["recipe"]
                if e.control.value:
                    patch = base.get(pid)
                    r.patches[pid] = {"value": patch.params[0].default} if patch.category == "adapter" else \
                        {q.key: (r.patches.get(pid) or {}).get(q.key, q.default) for q in patch.params}
                    r.reasons[pid] = r.reasons.get(pid) or tr("Enabled by you.")
                else:
                    r.patches.pop(pid, None)
                before = set(r.patches)
                save(r)
                if set(r.patches) != before:
                    # saving switched other patches too (the 32-bit bridge turns OVRPort & co. off): show them
                    app.open_game(package, advanced=True, show_all=self.show_all)
            return handler

        def set_value(pid, kind):
            def handler(e):
                try:
                    v = float(e.control.value) if kind == "float" else int(float(e.control.value))
                except ValueError:
                    return
                state["recipe"].patches[pid] = {"value": v}
                save(state["recipe"])
            return handler

        def choose(pid, key):
            def handler(e):
                r = state["recipe"]
                value = e.control.value or ""
                if value:  # a non-default choice is stored as the patch's parameter
                    r.patches[pid] = {key: value}
                    r.reasons[pid] = tr("Chosen by you.")
                else:
                    if pid == "device.headset_model":
                        r.patches[pid] = {}  # the empty choice is Quest 3, the always-on default
                    else:
                        r.patches.pop(pid, None)
                save(r)
            return handler

        def set_param(pid, key):
            def handler(e):
                r = state["recipe"]
                r.patches.setdefault(pid, {})[key] = e.control.value or ""
                r.reasons[pid] = r.reasons.get(pid) or tr("Set by you.")
                save(r)
                app.open_game(package, advanced=True, show_all=self.show_all)  # the switch shows it's on now
            return handler

        def set_flag(pid, key):
            def handler(e):
                r = state["recipe"]
                r.patches.setdefault(pid, {})[key] = bool(e.control.value)
                r.reasons[pid] = r.reasons.get(pid) or tr("Set by you.")
                save(r)
            return handler

        sections = []
        for cat in ("pcvr", "frame", "overport", "adapter", "device"):
            if cat == "adapter":  # one row: the settings themselves are in the Game settings dialog (plain words)
                if app.has_game_settings(g):
                    from .adapter_dialog import default, recipe_values

                    vals = recipe_values(g)
                    changed = sum(1 for k, v in vals.items() if v != default(k))
                    fixed = [base.get(pid).title for pid in superseded if pid.startswith("adapter.")]
                    fixed_note = [C.meta(tr("Left out of the last build, OVRPort now does it itself: {names}").format(
                        names=", ".join(tr(t) for t in fixed)), T.TEXT_3)] if fixed else []
                    sections.append(C.card(ft.Row([
                        ft.Column([ft.Row([C.body(CATEGORY_TITLES[cat], T.TEXT, weight=ft.FontWeight.W_600),
                                           C.help_icon("cat_adapter")], spacing=T.S2),
                                   C.meta(tr_n("{n} setting changed from the default",
                                               "{n} settings changed from the default", changed) if changed
                                          else tr("All at their defaults")), *fixed_note], spacing=T.px(2),
                                  expand=True),
                        C.secondary(tr("Change settings…"), ft.Icons.TUNE_ROUNDED,
                                    lambda e: app.settings_dialog(package)),
                    ], spacing=T.S3), padding=ft.Padding(T.S4, T.S3, T.S4, T.S3)))
                continue
            rows = []
            for p in [p for p in base.all_patches()
                      if p.category == cat and p.id in listed and p.id != "device.foveation"]:
                on = p.id in recipe.patches
                reason = recipe.reasons.get(p.id, "")
                # plain by default; "Show technical details" adds the exact description, the id and the parameters
                sub = [C.meta(tr(p.summary or p.description), T.TEXT_2)]
                if technical and p.summary:
                    sub.append(C.meta(tr(p.description), T.TEXT_3, selectable=True))
                if reason:
                    shown = tr(reason).replace("overport", "OVRPort") if technical else \
                        plain_reason(reason, p.default_on)
                    sub.insert(0, C.meta(shown, T.SECONDARY))  # where a patch came from: information, not an action
                if on and p.id in superseded:
                    sub.append(C.meta(upstream_note, T.TEXT_3))
                extra = None
                choices = getattr(p, "CHOICES", None)
                if choices:  # a plain choice instead of a switch + text field (e.g. Proton: Experimental / Stable)
                    current = recipe.params(p.id).get(p.params[0].key, "") if on else ""
                    keys = [k for k, _label in choices]
                    if current not in keys:  # a tool name typed under technical details
                        choices = (*choices, (current, current))
                    picker = C.dropdown(value=current, width=T.px(280),
                                        options=[ft.DropdownOption(key=k, text=tr(label)) for k, label in choices],
                                        on_select=choose(p.id, p.params[0].key))
                    controls = [picker]
                    rows.append(ft.Container(ft.Row([
                        ft.Column([ft.Row([C.body(C.patch_title(p.title, technical), T.TEXT,
                                                 weight=ft.FontWeight.W_500)]
                                          + ([C.pill(tr("experimental"), T.WARN,
                                                     tooltip=C.tip(HELP["experimental"]))]
                                             if p.experimental else []), spacing=T.S2, wrap=True), *sub],
                                  spacing=T.px(3), expand=True),
                        ft.Column(controls, spacing=T.S2, width=T.px(280)),
                    ], spacing=T.S3), padding=ft.Padding(T.S4, T.px(10), T.S4, T.px(10)), border=ft.Border(
                        top=ft.BorderSide(1, T.BORDER))))
                    continue
                # a patch's own options; FIELDS = its text fields are shown too (e.g. the Frame folder to share)
                flags = any(q.kind == "bool" for q in p.params) or bool(getattr(p, "FIELDS", False))
                if on and flags:  # a patch's own options (e.g. the gamepad's button layout), under it while it's on
                    params = recipe.params(p.id)
                    for q in p.params:
                        sub.append(C.switch(tr(q.help), value=bool(params.get(q.key, q.default)),
                                            on_change=set_flag(p.id, q.key)) if q.kind == "bool" else
                                   C.field(value=str(params.get(q.key, q.default) or ""), hint_text=tr(q.help),
                                           on_blur=set_param(p.id, q.key)))
                if not technical or flags:
                    pass
                elif cat == "adapter":
                    val = recipe.params(p.id).get("value", p.params[0].default)
                    extra = C.field(value=str(val), width=T.px(90), on_blur=set_value(p.id, p.params[0].kind))
                elif p.params:
                    q = p.params[0]
                    multi = q.kind == "text"
                    extra = C.field(value=str(recipe.params(p.id).get(q.key, q.default) or ""), hint_text=q.help,
                                    width=T.px(260), multiline=multi, min_lines=1, max_lines=4 if multi else 1,
                                    on_blur=set_param(p.id, q.key))
                rows.append(ft.Container(ft.Row([
                    ft.Column([ft.Row([C.body(C.patch_title(p.title, technical), T.TEXT, weight=ft.FontWeight.W_500)]
                                      + ([C.pill(tr("experimental"), T.WARN, tooltip=C.tip(HELP["experimental"]))]
                                         if p.experimental else [])
                                      + ([C.meta(p.id)] if technical else []), spacing=T.S2, wrap=True), *sub],
                              spacing=T.px(3), expand=True),
                    *([extra] if extra else []),
                    C.switch(value=on, on_change=toggle(p.id)),
                ], spacing=T.S3), padding=ft.Padding(T.S4, T.px(10), T.S4, T.px(10)), border=ft.Border(
                    top=ft.BorderSide(1, T.BORDER))))
            if not rows:
                continue
            count = sum(1 for p in base.all_patches() if p.category == cat and p.id in recipe.patches)
            sections.append(C.card(ft.Column([
                ft.Container(ft.Row([C.body(CATEGORY_TITLES[cat], T.TEXT, weight=ft.FontWeight.W_600),
                                     C.help_icon(f"cat_{cat}"), C.meta(tr("{count} on").format(count=count))],
                                    spacing=T.S2),
                             padding=ft.Padding(T.S4, T.S3, T.S4, T.S3)),
                *rows], spacing=0), padding=0))

        def set_alt(e):
            state["recipe"].use_alt = e.control.value
            save(state["recipe"])
        def set_technical(e):
            library.set_setting("ui.patch_details", bool(e.control.value))
            app.open_game(package, advanced=True, show_all=self.show_all)
        top = [C.with_help(C.switch(tr("Show technical details"),
                                    value=technical, on_change=set_technical), "patch_details")]
        if recipe.alt_patches:
            alt = ", ".join(recipe.alt_patches if technical else
                            [tr(base.get(p).title) if p in base.REGISTRY else p for p in recipe.alt_patches])
            top.append(C.with_help(C.switch(label=tr("Install the second build (") + alt
                                             + ")", value=recipe.use_alt, on_change=set_alt),
                                   "alt_build"))
        if hidden:
            top.append(C.with_help(C.switch(
                label=tr("Show all patches ({len} don't apply to this game)").format(len=len(hidden)),
                value=self.show_all,
                on_change=lambda e: app.open_game(package, advanced=True,
                                                                         show_all=e.control.value)), "show_all"))
        warn.value = "\n".join(engine.warnings(recipe, analysis))
        return C.section(tr("Patches"), *top, warn, *sections,
                         subtitle=tr("Changes apply to the next install. Hover a patch above to see why it's there."))

    def details(self) -> ft.Control:
        g, a = self.g, self.g["analysis"]
        rows = [C.kv(tr("Package"), g["package"])]
        if self.linux:
            rows += [C.kv(tr("Folder"), g.get("game_dir") or ""),
                     C.kv(tr("Size"), tr("{value:.1f} GiB").format(value=(g.get("data_bytes") or 0) / 2**30)
                          if (g.get("data_bytes") or 0) >= 2**30 else
                          tr("{value:.0f} MiB").format(value=(g.get("data_bytes") or 0) / 2**20))]
            return ft.ExpansionTile(title=C.body(tr("Details"), T.TEXT, weight=ft.FontWeight.W_600), controls=[
                ft.Container(ft.Column(rows, spacing=T.S2), padding=ft.Padding(T.S4, 0, T.S4, T.S4))],
                bgcolor=T.SURFACE, collapsed_bgcolor=T.SURFACE)
        if self.rift:
            rows += [C.kv(tr("Folder"), g.get("game_dir") or ""), C.kv(tr("Program"), g.get("exe") or ""),
                     C.kv(tr("Type"), f"{a['abis'][0]} · {a['graphics']}"),
                     C.kv(tr("Size"), tr("{value:.1f} GiB")
                          .format(value=(a.get('extra', {}).get('data_bytes') or 0) / 2**30))]
        else:
            rows += [C.kv(tr("Version"), a.get("version") or ""),
                     C.kv(tr("Processor"), ", ".join(a.get("abis") or []), "abis"),
                     C.kv(tr("Graphics"), a.get("graphics") or "", "graphics"), C.kv(tr("APK"), g.get("apk") or ""),
                     C.kv(tr("Data"), tr("{value:.1f} GiB").format(value=(g.get('data_bytes') or 0) / 2**30)
                          + (f" · {g.get('data_dir')}" if g.get("data_dir") else ""))]
            if g.get("bundle"):  # added from an app bundle: APK/Data above are FramePort's unpacked copy
                rows.append(C.kv(tr("App bundle"), g["bundle"]))
        b = g.get("build") or {}
        if b.get("apk"):
            rows.append(C.kv(tr("Last build"), b["apk"]))
        rows.append(C.kv(tr("Recipe"), (g.get("recipe") or {}).get("source", ""), "recipe_source"))
        return ft.ExpansionTile(title=C.body(tr("Details"), T.TEXT, weight=ft.FontWeight.W_600), controls=[
            ft.Container(ft.Column(rows, spacing=T.S2), padding=ft.Padding(T.S4, 0, T.S4, T.S4))],
            bgcolor=T.SURFACE, collapsed_bgcolor=T.SURFACE)

    def build(self) -> ft.Control:
        if not self.g:
            return C.empty_state(ft.Icons.SEARCH_OFF_ROUNDED, tr("Game not found"),
                                 tr("It was removed from the library."),
                                 C.primary(tr("Back to library"), on_click=lambda e: self.app.go("library")))
        about = self.about()
        self._backdrop = ft.Container(left=0, right=0, top=0, height=T.px(560))  # the cover tint's page wash
        body = [self.hero(), *self.notes(), self.where(), *([about] if about else []), self.tags(),
                self.recipe_summary()]
        if self.advanced and not self.linux:  # (a Linux app has no patches)
            body.append(self.advanced_panel())
        body.append(self.details())
        app = self.app

        def remember(e):
            app.game_scroll = e.pixels
        col = ft.Column([ft.Container(ft.Column(body, spacing=T.S5), padding=ft.Padding(0, 0, T.S3, T.S6))],
                        scroll=ft.ScrollMode.AUTO, on_scroll=remember, scroll_interval=100,
                        left=0, right=0, top=0, bottom=0)
        app.game_view = self
        known, tint = thumbs.cached_tint(self.package)
        self._tint(tint)
        if not known:
            app.page.run_thread(self._fill_tint)
        offset = getattr(app, "game_scroll", 0.0)
        if offset > 0:  # back to where the user was, once the new page is on screen
            def restore():
                try:
                    app.page.run_task(col.scroll_to, offset=offset, duration=0)
                except Exception:  # noqa: BLE001 - the page changed again meanwhile
                    pass
            threading.Timer(0.08, restore).start()
        return ft.Stack([self._backdrop, col], expand=True)


def _known(pid: str) -> bool:
    try:
        base.get(pid)
        return True
    except KeyError:
        return False

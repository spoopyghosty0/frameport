"""FramePort desktop GUI (Flet). The shell: sidebar (navigation, Frame connection, activity), routing, background
jobs and the actions views call. Views live in ui/views/, styling in ui/theme.py + ui/components.py.

    Library → Game (one click: patch/check → install → add to Steam → launch test) · Frame · Settings · Welcome

The UI only calls `frameport.pipeline`, the targets and the toolchain; long work runs as queued background jobs
(ui/jobs.py) shown in the activity panel.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path

import flet as ft

from .. import deeplink, pipeline
from ..core import applog, library
from ..errors import explain
from ..frame import monitor as M
from ..frame.connection import NOT_IN_LIBRARY, AgentFailed
from ..i18n import fmt_size, tr, tr_n
from ..install import drives
from ..recommend import catalog
from . import components as C
from . import frame_card as FC
from . import glyphs as G
from . import jobs as jobs_module
from . import theme as T
from .components import install_state  # noqa: F401  (re-exported: tests and older callers import it from here)
from .jobs import Job

# what "Add an APK…" and "Update with a newer APK…" offer: APKs and app bundles (sources/bundles.py)
APP_EXTENSIONS = ["apk", *(e.lstrip(".") for e in deeplink.BUNDLE_EXTS)]

NAV = [("library", tr("Library"), ft.Icons.GRID_VIEW_OUTLINED),
       ("frame", tr("Steam Frame"), G.FRAME),
       ("files", tr("Files"), ft.Icons.FOLDER_OPEN_ROUNDED),
       ("screenshots", tr("Screenshots"), G.SHOT),
       ("live", tr("Live view"), G.LIVE),
       ("keyboard", tr("Type on Frame"), G.KEYS),
       ("monitor", tr("Monitor"), ft.Icons.MONITOR_HEART_OUTLINED),
       ("room", tr("Room"), ft.Icons.VIEW_IN_AR_ROUNDED),
       ("settings", tr("Settings"), ft.Icons.TUNE_ROUNDED)]
POLL_SECONDS = 30
_link_state = {"owner": None, "thread": None, "closing": False}  # install links go to the newest window session


def _stop_link_watch() -> None:
    """The window is closing: no more heartbeats, so a link clicked now starts FramePort again (a heartbeat left
    behind made the handler script think the closed window would take it)."""
    from .. import urlhandler

    _link_state["closing"] = True
    urlhandler.stop_heartbeat()


def _watch_links() -> None:
    """Heartbeat for the link handler scripts (FramePort runs) + hand queued install links to the window; a second
    start of FramePort brings this window to the front (core/instance.py)."""
    from .. import urlhandler
    from ..core import instance

    while not _link_state["closing"]:
        urlhandler.heartbeat()
        app = _link_state["owner"]
        if app is not None and instance.take_focus_request():  # FramePort was started again: show this window
            app.page.run_task(app.bring_to_front)
        if app is not None:
            for link in urlhandler.take_links():
                applog.log.info("install link received")
                app.page.run_thread(app.open_install_link, link, True)
        time.sleep(1)



def window_geometry(saved: dict | None, scale: float) -> dict:
    """Window properties for the start from the saved `ui.window` setting: the size (first start: 16:10 sized for the
    UI scale), the position when it is plausible (a window left on a monitor that is gone would open off screen; far
    off values are ignored, the system then places it) and maximized."""
    saved = saved or {}
    w, h = saved.get("size") or (round(1280 * scale), round(780 * scale))
    out = {"width": max(int(w), 1000), "height": max(int(h), 680)}
    pos = saved.get("pos")
    if isinstance(pos, (list, tuple)) and len(pos) == 2 and all(isinstance(v, (int, float)) for v in pos) \
            and -16000 < pos[0] < 16000 and -8 <= pos[1] < 9000:
        out["left"], out["top"] = int(pos[0]), int(pos[1])
    if saved.get("maximized"):
        out["maximized"] = True
    return out

REDUCE_MOTION = "ui.reduce_motion"  # library setting: no view fades, no portal pulse (Settings → Appearance)


def reduce_motion_setting() -> bool:
    return bool(library.setting(REDUCE_MOTION, False))


def scan_report_lines(report: pipeline.ScanReport) -> list[str]:
    """A scan's summary of games already in the library that it found elsewhere (pipeline.ScanReport)."""
    out = []
    if report.moved:
        out.append(tr_n("Updated the location of {n} game", "Updated the location of {n} games", len(report.moved)))
    if report.updated:
        out.append(tr_n("{n} game now uses the other version found there",
                        "{n} games now use the other versions found there", len(report.updated)))
    if report.other_version:
        out.append(tr_n("{n} game has another version there (left alone: Update with a newer version… on its page)",
                        "{n} games have another version there (left alone: Update with a newer version… on their "
                        "pages)", len(report.other_version)))
    if report.other_copy:
        out.append(tr_n("{n} game is already in the library from another folder",
                        "{n} games are already in the library from other folders", len(report.other_copy)))
    return out


SIDEBAR_WIDTH = 236  # logical px before the UI scale (content_insets)


class FramePortApp:
    def __init__(self, page: ft.Page):
        from .views.library import load_filters

        pop_dialog_skips_toasts()
        self.page = page
        self.target = None  # FrameLeptonTarget when connected
        self.frame_info: dict | None = None
        self.frame_drives: list[dict] | None = None  # the agent's `drives`, fetched at connect (space check)
        self.frame_state = "none"  # none | connecting | connected | offline
        self.pairing = None
        self.route: tuple = ("library",)
        self.lib_filters = load_filters()
        self.search_field: ft.TextField | None = None
        self.welcome_started = False
        self._pc_cache: tuple[float, dict] | None = None
        self.hero_transit = None  # (package, components.Transit) on the open game page while a job runs for it
        self.game_view = None  # the game page last built (views/game.GameView: its cover tint arrives later)
        self.library_view = None  # created once (views/library.LibraryView), re-mounted on every visit
        self.files_view = None  # likewise (views/files.FilesView): keeps the location/folder between visits
        self.screenshots_view = None  # likewise (views/screenshots.ScreenshotsView): keeps the game filter
        self.live_view = None  # likewise (views/live.LiveView): owns the running stream, which outlives the tab
        self.keyboard_view = None  # likewise (views/keyboard.KeyboardView): its keyboard exists only while it's shown
        self.monitor_view = None  # likewise (views/monitor.MonitorView): its stream runs only while it's shown
        self.room_view = None  # likewise (views/room.RoomView): owns the browser 3D view's server until disconnect
        self._typing_on_frame = False
        self.exe_queue: list[str] = []  # games whose executable the user should confirm (after a scan)
        self._failures: list[Job] = []  # failed installs/tests, shown together when the queue is done
        self.jobs = jobs_module.shared()  # one queue per process, shared by every window session
        self.jobs.subscribe(self._on_job)
        self._handled_jobs: set[int] = set()  # finished jobs this session has reacted to (pop-ups, refreshes)
        from ..frame.monitor_hub import MonitorHub

        # one `_monitor` stream for everything that shows live Frame data (subscribers: "card" = the sidebar's live
        # Frame card, "monitor" = the Monitor tab); it runs only while someone subscribes
        self.monitor_hub = MonitorHub(lambda: self.target if self.frame_state == "connected" else None)
        from .popmenu import PopMenu

        self.popmenu = PopMenu(self)  # every context menu and the game page's "…" (FramePort's own, with submenus)
        self.live_card = bool(library.setting(FC.SETTING, True))  # Settings → Appearance (kept here: no I/O on ticks)
        self.reduce_motion = reduce_motion_setting()  # Settings → Appearance: no view fades / portal pulse
        self.settings_view = None  # the Settings page last built (views/settings.SettingsView: its index scrolls)
        self._pulsed_state = "none"  # frame_state when the sidebar last looked (the portal pulses on "connected")
        self._card_sample: dict | None = None  # the newest sample the card got (games + battery)
        self._card_state = "idle"  # the hub's state as the card last heard it
        self._card_fps = FC.fps_history()  # the running game's fps, 2 minutes
        self._card_pkg: str | None = None
        self._card_art: dict[str, str | None] = {}  # package -> artwork thumbnail URL (looked up once)
        self._card_shown = 0.0
        self._card_push = C.LoopUpdater(page)  # the card's updates from the stream's thread
        page.on_close = lambda e: (self.jobs.unsubscribe(self._on_job),  # session gone: stop drawing into it
                                   self.stop_live(),  # and stop a live view (it would keep the Frame encoding)
                                   self.stop_keyboard(), self.stop_monitor(), self.stop_room(),
                                   self.monitor_hub.close(),
                                   _link_state.update(owner=None) if _link_state["owner"] is self else None)
        from .announcer import Announcer
        from .updater import Updater

        self.updater = Updater(self)  # new FramePort releases (sidebar card, Library bar, one-click update)
        # maintainer announcements (pop-up once, not on a first start); before updater.start() saves this start
        self.announcer = Announcer(self)

        page.title = tr("FramePort")
        for problem in T.load_user_themes(themes_dir()):  # installed theme files (Settings → Appearance)
            applog.log.warning("theme file skipped: %s", problem)
        T.set_theme(T.theme_from_setting(library.setting("ui.theme")))
        G.install(Path(assets_dir()))  # the logo + FramePort's icons, served like artwork
        T.apply(page)
        page.padding = 0
        page.window.min_width, page.window.min_height = 1000, 680
        if not page.web:
            # 16:10 sized for the UI scale (the first start used to open too narrow at 125 %: toolbars were cut off);
            # later starts reopen where the window was left: size, position (GitHub #32: always top left on Windows),
            # maximized
            for key, value in window_geometry(library.setting("ui.window"), T.SCALE).items():
                setattr(page.window, key, value)
            page.window.on_event = self._on_window_event
            self._log_window("ready")
            if sys.platform == "win32" and (icon := G.window_icon(Path(assets_dir()))):
                page.window.icon = str(icon)  # source runs: FramePort's icon instead of Flet's
        page.on_keyboard_event = self._on_key
        if page.web:  # the library's right-click menu; otherwise the browser shows its own
            try:
                page.run_task(ft.BrowserContextMenu().disable)
            except Exception:  # noqa: BLE001
                pass
        self._build_shell()
        from .views.welcome import needed

        self.go("welcome" if needed() else "library")
        threading.Thread(target=self._startup, daemon=True).start()
        threading.Thread(target=self._poll, daemon=True).start()
        self._start_auto_pair()
        threading.Thread(target=self._backfill_covers, daemon=True).start()
        self.updater.start()
        self.announcer.start()
        self._bundle_warning()
        self.run_bg(self._refresh_catalog)  # confirmed game configs from GitHub main (no release needed)
        self.run_bg(self._check_link_updates)  # newer versions of games installed from install links
        _link_state["owner"] = self
        if _link_state["thread"] is None:
            import atexit

            from .. import urlhandler

            _link_state["thread"] = threading.Thread(target=_watch_links, daemon=True)
            _link_state["thread"].start()
            atexit.register(_stop_link_watch)
            self.run_bg(urlhandler.apply_setting)  # framedrop:// + frameport:// → FramePort (Settings → General)

    async def bring_to_front(self) -> None:
        win = self.page.window
        if win.minimized:
            win.minimized = False
            C.update(self.page)
        await win.to_front()

    # ================================================================== shell
    def _build_shell(self) -> None:
        """The window: sidebar (logo, navigation, update/activity/Frame cards), the view area and the activity panel.
        Built again by restyle() with the new theme's colours."""
        from .views.activity import ActivityPanel

        # a new route fades in (150 ms); same-route redraws swap the content in place. Not Flet's AnimatedSwitcher:
        # it gives its content a new Flutter key at every rebuild, and any pop-up, menu or toast rebuilds the page,
        # so the shown view was built again from scratch: lists jumped back to the top (GitHub #411)
        self.switcher = ft.Container(ft.Container(), expand=True)
        self._shown_route: tuple | None = None
        self.body = ft.Container(self.switcher, expand=True, padding=ft.Padding(T.S6, T.S5, T.S5, 0))
        self.nav_col = ft.Column(spacing=T.px(2))
        self.conn_card = ft.Container()
        self.power_row = ft.Container(visible=False)  # the Frame's power button (sleep / restart / shut down)
        self.activity_card = ft.Container()
        self.activity = ActivityPanel(self)
        from . import easter

        wordmark = C.wordmark(T.px(easter.WORDMARK_PX))
        self._portal_mark = wordmark.data  # the wordmark's portal (dual themes): pulses once on connect; easter eggs

        self.logo_egg = easter.Logo(self, T.px(34))  # (ui/easter.py: a holiday badge, seven quick clicks)
        sidebar = ft.Container(ft.Column([
            ft.Container(ft.Row([
                self.logo_egg.control,
                wordmark], spacing=T.S3),
                padding=ft.Padding(T.S1, T.S2, 0, T.S5)),
            self.nav_col,
            ft.Container(expand=True),
            self.updater.card,
            self.activity_card,
            self.conn_card,
            self.power_row,  # under the Frame card (owner's choice)
        ], spacing=T.S2), width=T.px(SIDEBAR_WIDTH), bgcolor=T.SIDEBAR, padding=T.S4,
            border=None if T.DUAL else ft.Border(right=ft.BorderSide(1, T.BORDER)))
        # dual themes: the sidebar's edge is the portal, blue at the top into orange at the bottom
        edge = [ft.Container(width=2, gradient=C.portal_gradient(vertical=True, opacity=0.7))] if T.DUAL else []
        self.page.controls = [ft.Row([sidebar, *edge, self.body, self.activity.root], expand=True, spacing=0,
                                     vertical_alignment=ft.CrossAxisAlignment.STRETCH)]

    def content_insets(self) -> tuple[float, float]:
        """How much of the window's left (the sidebar + its edge) and right (the activity panel, when open) isn't the
        content area: pop-ups about the content (announcements) centre over what's between."""
        return T.px(SIDEBAR_WIDTH) + (2 if T.DUAL else 0), float(self.activity.root.width or 0)

    def restyle(self, theme: str) -> None:
        """Switch the colour theme while running (Settings → Appearance): new tokens, the window rebuilt, the views
        FramePort keeps between visits recreated (the files/screenshots views start at their first location again;
        a running live view keeps its stream and only redraws)."""
        T.set_theme(theme)
        T.apply(self.page)
        open_activity = self.activity.open
        self.updater.build_card()
        self._build_shell()
        if hasattr(self, "_nav"):
            del self._nav  # _refresh_sidebar builds the sidebar's controls again
        self.stop_monitor()  # its stream runs only while the tab is shown (a theme switch happens in Settings)
        self.stop_room()  # (its browser page's server; a new one starts with the next "Open full 3D view")
        self.library_view = self.files_view = self.screenshots_view = self.monitor_view = self.room_view = None
        if self.keyboard_view is not None and self.keyboard_view.stopped:
            self.keyboard_view = None
        for view in (self.live_view, self.keyboard_view):
            if view is not None:
                view.root = None  # rebuilt on its next visit
        self.activity.set_open(open_activity)
        self.render()

    def _log_window(self, event: str) -> None:
        if sys.platform == "win32":
            from ..diag import display

            try:  # diagnostics only: never let a window property stop the app from starting
                display.record_window(event, self.page.window, theme=T.THEME, reduce_motion=self.reduce_motion)
            except Exception as exc:  # noqa: BLE001
                applog.log.debug("window diagnostics: %s", exc)

    def _on_window_event(self, e) -> None:
        """Remember the window's size and position (once a resize/move ends; not while maximized or full screen) and
        whether it is maximized."""
        win, change = self.page.window, None
        if e.type not in (ft.WindowEventType.MOVE, ft.WindowEventType.RESIZE):
            self._log_window(getattr(e.type, "value", str(e.type)))
        if e.type == ft.WindowEventType.CLOSE:
            _stop_link_watch()  # also when maximized (that returns below)
        if e.type in (ft.WindowEventType.MAXIMIZE, ft.WindowEventType.UNMAXIMIZE):
            change = {"maximized": e.type == ft.WindowEventType.MAXIMIZE}
        elif win.maximized or win.full_screen:
            return
        elif e.type == ft.WindowEventType.RESIZED and win.width and win.height:
            change = {"size": [round(win.width), round(win.height)]}
            if win.left is not None and win.top is not None:  # resizing from the left/top edge moves it too
                change["pos"] = [round(win.left), round(win.top)]
        elif e.type in (ft.WindowEventType.MOVED, ft.WindowEventType.CLOSE) and win.left is not None and \
                win.top is not None:
            change = {"pos": [round(win.left), round(win.top)]}
            if e.type == ft.WindowEventType.CLOSE:  # the app is going away: write it now
                library.update_setting("ui.window", lambda v: {**(v or {}), **change}, {})
                return
        if change:
            self.page.run_thread(library.update_setting, "ui.window", lambda v: {**(v or {}), **change}, {})

    def top_bar(self, heading: str, subtitle: str = "", actions: list[ft.Control] | None = None) -> ft.Control:
        heads = [C.title(heading), C.body(subtitle)] if subtitle else [C.title(heading)]
        if not actions:
            return ft.Column(heads, spacing=T.px(2))
        # the actions wrap (right-aligned) in a narrow window instead of squeezing the heading away
        return ft.Row([ft.Column(heads, spacing=T.px(2), expand=1),
                       ft.Container(ft.Row(actions, spacing=T.S3, run_spacing=T.S2, wrap=True,
                                           alignment=ft.MainAxisAlignment.END,
                                           vertical_alignment=ft.CrossAxisAlignment.CENTER), expand=2)],
                      vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=T.S3)

    def _build_sidebar_controls(self) -> None:
        """The sidebar's controls are created once and only their properties change: rebuilding them while a job
        reports progress (several times a second) swallowed clicks — the pressed control was gone on release."""
        nav = {}
        for key, label, icon in NAV:
            ic = C.as_icon(icon, T.px(20), T.TEXT_2)
            tx = ft.Text(label, size=T.px(14), weight=ft.FontWeight.W_500, color=T.TEXT_2, expand=True)
            badge = C.dot(T.OK, 7)
            badge.visible = False
            row = [ic, tx, badge]
            if key == "live":  # (easter egg: a little studio sign blinks while the live view streams)
                self._on_air = ft.Container(
                    ft.Text(tr("ON AIR"), size=T.px(8.5), weight=ft.FontWeight.W_800, color="#FFFFFF", no_wrap=True),
                    padding=ft.Padding(T.px(5), T.px(1), T.px(5), T.px(1)), border_radius=T.px(3), bgcolor=T.ERROR,
                    shadow=ft.BoxShadow(blur_radius=8, color=T.soft(T.ERROR, 0.6)), visible=False, opacity=1,
                    animate_opacity=ft.Animation(420, ft.AnimationCurve.EASE_IN_OUT),
                    tooltip=tr("The live view is streaming."))
                row.append(self._on_air)
            box = ft.Container(ft.Row(row, spacing=T.S3, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                               padding=ft.Padding(T.S3, T.px(10), T.S3, T.px(10)), border_radius=T.RADIUS_SM, ink=True,
                               on_click=lambda e, k=key: self.go(k))
            nav[key] = (box, ic, tx, badge)
        self.nav_col.controls = [v[0] for v in nav.values()]
        # activity card: a "running" layout and an "idle" layout, switched by visibility
        self._act_title = ft.Text("", size=T.px(12), weight=ft.FontWeight.W_600, color=T.TEXT, expand=True, max_lines=1,
                                  overflow=ft.TextOverflow.ELLIPSIS)
        # the game on its way from the PC through the portal (% and speed: the line under the track)
        self._act_transit = C.Transit(compact=True)
        self._act_running = ft.Column([
            ft.Row([C.spinner(), self._act_title], spacing=T.S2), self._act_transit.control],
            spacing=T.px(6), visible=False)
        self._act_idle_text = C.meta(tr("No activity"), expand=True, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
        self._act_idle = ft.Row([ft.Icon(ft.Icons.HISTORY_ROUNDED, size=T.px(16), color=T.TEXT_3), self._act_idle_text],
                                spacing=T.S2)
        self._act_box = ft.Container(ft.Column([self._act_running, self._act_idle], spacing=0), padding=T.S3,
                                     border_radius=T.RADIUS_SM, border=ft.Border.all(1, T.BORDER), ink=True,
                                     tooltip=tr("Activity"),
                                     on_click=lambda e: self.show_activity(not self.activity.open))
        self.activity_card.content = self._act_box
        # connection card: the battery ring (the Frame's icon inside it without a reading), name, connection line;
        # below it the live "now playing" row (ui/frame_card.py), shown while a game runs
        ring = T.px(40)
        self._conn_dot = C.dot(T.TEXT_3, 8)
        self._conn_name = C.body(tr("Steam Frame"), T.TEXT, weight=ft.FontWeight.W_600, max_lines=1,
                                 overflow=ft.TextOverflow.ELLIPSIS)
        self._conn_line = C.meta(tr("Not set up"), max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
        self._conn_ring = C.gauge(0, 40)
        self._conn_bat_text = ft.Text("", size=T.px(12), weight=ft.FontWeight.W_700, color=T.TEXT)
        self._conn_icon = C.as_icon(G.FRAME, T.px(20), T.TEXT_2)
        from . import easter

        # (easter egg: at 100 % on the charger the ring alone pulses, with a glow behind it)
        self._conn_glow = easter.ring_glow(ring, T.OK)
        self._conn_ring.scale = 1.0
        self._conn_ring.animate_scale = ft.Animation(300, ft.AnimationCurve.EASE_OUT_BACK)
        self._conn_bat = ft.Container(ft.Stack([
            self._conn_glow, self._conn_ring,
            ft.Container(ft.Stack([self._conn_icon, self._conn_bat_text], alignment=ft.Alignment.CENTER),
                         alignment=ft.Alignment.CENTER, width=ring, height=ring)], width=ring, height=ring,
            clip_behavior=ft.ClipBehavior.NONE),
            width=ring, height=ring)
        self._conn_extra = ft.Container(C.meta(""), visible=False, tooltip=C.tip(C.HELP["frame_summary"]))
        art = T.px(36)
        self._np_art = ft.Container(width=art, height=art, border_radius=T.RADIUS_XS, bgcolor=T.SURFACE_2,
                                    alignment=ft.Alignment.CENTER,
                                    content=ft.Icon(ft.Icons.SPORTS_ESPORTS_OUTLINED, size=T.px(18), color=T.TEXT_3))
        self._np_title = ft.Text("", size=T.px(13), weight=ft.FontWeight.W_600, color=T.TEXT, max_lines=1,
                                 overflow=ft.TextOverflow.ELLIPSIS)
        self._np_line = C.meta("", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
        self._np_fps = ft.Text("–", size=T.px(16), weight=ft.FontWeight.W_700, color=T.TEXT)
        self._np_spark = C.Sparkline(T.OK, height=24, slots=FC.FPS_POINTS, min_slots=FC.FPS_POINTS)
        self._np_box = ft.Container(ft.Column([
            ft.Row([self._np_art,
                    ft.Column([self._np_title, self._np_line], spacing=0, expand=True, tight=True),
                    ft.Column([self._np_fps, C.meta(tr("fps"))], spacing=0, tight=True,
                              horizontal_alignment=ft.CrossAxisAlignment.END)],
                   spacing=T.S2, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            ft.Container(self._np_spark.control, height=T.px(24)),
        ], spacing=T.px(6), tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            padding=ft.Padding(T.S2, T.S2, T.S2, T.px(6)), border_radius=T.RADIUS_XS, bgcolor=T.SURFACE_2, ink=True,
            visible=False, tooltip=tr("Open the Monitor"), on_click=lambda e: self.go("monitor"))
        self.conn_card.content = ft.Container(ft.Column([
            ft.Row([
                self._conn_bat,
                ft.Column([self._conn_name,
                           ft.Row([self._conn_dot, ft.Container(self._conn_line, expand=True)], spacing=T.px(6),
                                  vertical_alignment=ft.CrossAxisAlignment.CENTER),
                           self._conn_extra], spacing=1, expand=True),
            ], spacing=T.S3, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            self._np_box,
        ], spacing=T.S3, tight=True), padding=T.S3, border_radius=T.RADIUS_SM, bgcolor=T.SURFACE, ink=True,
            border=ft.Border.all(1, T.BORDER), on_click=lambda e: self.go("frame"))
        # the Frame's power: three equal buttons in one bar styled like the cards around it (icon over a label)
        def power_button(action: str, label: str, icon, tip: str) -> ft.Control:
            return ft.Container(
                ft.Column([ft.Icon(icon, size=T.px(17), color=T.TEXT_2),
                           ft.Text(label, size=T.T_META, color=T.TEXT_2, max_lines=1, no_wrap=True)],
                          spacing=T.px(2), tight=True, horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                expand=True, alignment=ft.Alignment.CENTER, padding=ft.Padding(0, T.px(7), 0, T.px(6)),
                border_radius=T.RADIUS_SM, ink=True, tooltip=C.tip(tip),
                on_click=lambda e: self.frame_power(action))
        divider = ft.Container(width=1, height=T.px(26), bgcolor=T.BORDER)
        self.power_row.content = ft.Container(ft.Row([
            power_button("sleep", tr("Sleep"), ft.Icons.BEDTIME_OUTLINED, tr("Put the Frame to sleep")),
            divider,
            power_button("restart", tr("Restart"), ft.Icons.RESTART_ALT_ROUNDED, tr("Restart the Frame")),
            ft.Container(width=1, height=T.px(26), bgcolor=T.BORDER),
            power_button("shutdown", tr("Shut down"), ft.Icons.POWER_SETTINGS_NEW_ROUNDED, tr("Turn the Frame off")),
        ], spacing=0, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor=T.SURFACE, border=ft.Border.all(1, T.BORDER), border_radius=T.RADIUS_SM, padding=T.px(2))
        self._nav = nav  # last: _refresh_sidebar (also called from job threads) treats it as "all built"

    def _refresh_sidebar(self, update: bool = True) -> None:
        if not hasattr(self, "_nav"):
            self._build_sidebar_controls()
        for key, (box, ic, tx, badge) in self._nav.items():
            on = self.route[0] == key or (key == "library" and self.route[0] == "game")
            # dual themes: the tab fades from the blue portal into the orange one, with a white icon
            C.selected_style(box, on, ic, tx)
            tx.weight = ft.FontWeight.W_600 if on else ft.FontWeight.W_500
            badge.visible = key == "frame" and self.frame_state == "connected"
        cur = self.jobs.current()
        queued = len(self.jobs.pending())
        self._act_running.visible, self._act_idle.visible = bool(cur), not cur
        self._act_box.bgcolor = T.SURFACE if cur else None
        self._act_box.border = ft.Border.all(1, T.ACCENT if cur else T.BORDER)
        if cur:
            self._act_title.value = cur.title
            more = tr(" · {queued} more queued").format(queued=queued) if queued else ""
            self._act_transit.set(cur, **self.transit_info(cur), extra=more)
        elif self.jobs.paused == "frame":
            self._act_idle_text.value = tr("Paused: waiting for your Frame")
            self._act_idle_text.color = T.WARN
        elif self.jobs.paused == "battery":
            self._act_idle_text.value = tr("Paused: low battery — plug in the Frame")
            self._act_idle_text.color = T.WARN
        else:
            recent = next((j for j in self.jobs.recent(1)), None)
            self._act_idle_text.value = tr("No activity") if not recent else \
                f"{recent.title} · " + {"done": tr("done"), "failed": tr("failed"),
                                        "cancelled": tr("canceled")}.get(recent.state, "")
            self._act_idle_text.color = T.ERROR if recent and recent.state == "failed" else T.TEXT_3
        st = self.frame_state
        if st != self._pulsed_state:
            if st == "connected":
                self._pulse_portal()
            self._pulsed_state = st
        color = {"connected": T.OK, "connecting": T.WARN, "offline": T.ERROR}.get(st, T.TEXT_3)
        self._conn_dot.bgcolor = color
        self._conn_name.value = (self.target.label if self.target else None) or self._saved_name() or tr("Steam Frame")
        self._conn_line.value = {"connected": tr("Connected"), "connecting": tr("Connecting…"),
                                 "offline": tr("Offline")}.get(
            st, tr("Not set up"))
        self._conn_line.color = color
        self.power_row.visible = st == "connected"
        self.sync_on_air(update=False)
        self._sync_card()
        self._apply_card()
        if st == "connected" and self.frame_info:
            pr = (self.frame_info.get("proton") or {}).get("ready")
            quest = tr("Quest ✓") if self.frame_info.get("lepton") else tr("Quest ✗")
            self._conn_extra.content.value = quest + "   " + \
                (tr("PC VR ✓") if pr else tr("PC VR —"))
            self._conn_extra.visible = True
        else:
            self._conn_extra.visible = False
        if update:
            C.update(self.nav_col, self.activity_card, self.power_row, self.conn_card)

    def sync_on_air(self, update: bool = True) -> None:
        """The Live view tab's "ON AIR" sign: shown and blinking while a live view streams (an easter egg)."""
        from . import easter

        sign = getattr(self, "_on_air", None)
        live = self.live_view.live if self.live_view is not None else None
        on = bool(live and live.running) and easter.enabled()
        if sign is None or sign.visible == on:
            return
        sign.visible, sign.opacity = on, 1
        if update:
            C.update(sign)
        if on and not self.reduce_motion:
            threading.Thread(target=self._blink_on_air, args=(sign,), daemon=True).start()

    def _blink_on_air(self, sign: ft.Container) -> None:
        bright = True
        while sign.visible and sign is getattr(self, "_on_air", None):
            time.sleep(0.9)
            bright = not bright
            sign.opacity = 1 if bright or not sign.visible else 0.3
            C.update(sign)

    # ------------------------------------------------------------------ live Frame card
    def _sync_card(self) -> None:
        """Keep the card's monitor subscription in step: subscribed while connected and the setting is on, paused
        while files are uploaded to the Frame (the link is busy), gone otherwise."""
        hub = self.monitor_hub
        if not (self.live_card and self.frame_state == "connected" and self.target is not None):
            if hub.subscribed("card"):
                hub.unsubscribe("card")
                self._card_sample, self._card_state = None, "idle"
            return
        if not hub.subscribed("card"):
            self._card_sample, self._card_state = None, "idle"
            hub.subscribe("card", FC.CARD_MODULES, FC.CARD_INTERVAL, self._on_card_sample, self._on_card_state)
        hub.pause("card", FC.uploading(self.jobs.current()))

    def set_live_card(self, on: bool) -> None:
        """Settings → Appearance: show the running game on the Frame card (or not), at once."""
        self.live_card = bool(on)
        library.set_setting(FC.SETTING, self.live_card)
        self._refresh_sidebar()

    def _on_card_state(self, name: str, state: str, detail) -> None:
        self._card_state = state
        if state != "live":  # lost / error / connecting: no stale game on the card, battery from the poll
            self._apply_card()
            self._card_push(self.conn_card)

    def _on_card_sample(self, s: dict) -> None:
        """A sample for the card (the stream's thread): remember it, keep the fps history, redraw at most once a
        second (with the Monitor open the stream runs faster than the card's 5 s)."""
        game = M.main_game(s)
        pkg = game.get("package") if game else None
        if pkg != self._card_pkg:
            self._card_pkg = pkg
            self._card_fps.clear()
        if game:
            self._card_fps.add("fps", game.get("fps"), s.get("t"))
            if pkg not in self._card_art:  # once per game, here (library + thumbnail lookups are file I/O)
                from ..artwork import thumbs
                from .views.library import CARD_ART

                self._card_art[pkg] = thumbs.url(pkg, CARD_ART, width=160, wait=False) if library.game(pkg) else None
        was = self._card_sample
        self._card_sample, self._card_state = s, "live"
        shown_game = M.main_game(was) is not None
        now = time.monotonic()
        if now - self._card_shown < 1.0 and shown_game == bool(game):
            return
        self._card_shown = now
        self._apply_card()
        self._card_push(self.conn_card)

    def _apply_card(self) -> None:
        """The card's battery ring and "now playing" row from the newest sample (no I/O: also called on render)."""
        if not hasattr(self, "_nav"):
            return
        connected = self.frame_state == "connected"
        s = self._card_sample if connected and self.live_card and self._card_state == "live" else None
        bat = s.get("battery") if s and s.get("battery") else (self.frame_info or {}).get("battery") \
            if connected else None
        ring = FC.battery_ring(bat)
        from . import easter

        if bat is not getattr(self, "_bat_seen", None):  # (a new reading: did it just reach 100 % on the charger?)
            if easter.charged_now(getattr(self, "_bat_seen", None), bat) and not self.reduce_motion \
                    and easter.enabled():
                easter.ring_pulse(self._conn_ring, self._conn_glow)
            self._bat_seen = bat
        self._conn_icon.visible = ring is None
        self._conn_bat_text.visible = ring is not None
        if ring is None:
            self._conn_ring.value = 0
            self._conn_bat.tooltip = None
        else:
            from .battery import charging

            if not getattr(self._conn_ring, "_pulsing", False):  # (the charge-complete spin steps the value itself)
                self._conn_ring.value = ring["value"]
            self._conn_ring.color = {"warn": T.WARN, "charging": T.OK}.get(ring["level"], T.OK)
            self._conn_bat_text.value = ring["text"]
            self._conn_bat_text.color = T.WARN if ring["level"] == "warn" else T.TEXT
            self._conn_bat.tooltip = (tr("Frame battery: charging") if charging(bat) else
                                      tr("Frame battery: not charging")) + f" · {bat.get('percent', 0)}%"
        np = FC.now_playing(s, self._card_fps.get("fps")) if s else None
        self._np_box.visible = np is not None
        if np is None:
            return
        url = self._card_art.get(np["package"])
        if self._np_art.data != np["package"]:
            self._np_art.data = np["package"]
            self._np_art.image = ft.DecorationImage(src=url, fit=ft.BoxFit.COVER) if url else None
            self._np_art.content.visible = not url
        self._np_title.value = np["title"]
        self._np_line.value = np["line"]
        color = {"ok": T.OK, "warn": T.WARN, "error": T.ERROR}.get(np["level"], T.TEXT_3)
        self._np_fps.value, self._np_fps.color = np["fps_text"], color
        self._np_spark.set_color(color if np["level"] != "none" else T.OK)
        self._np_spark.set(self._card_fps.get("fps"), target=np["target"], hi=(np["target"] or 72) * 1.15)

    def _saved_name(self) -> str | None:
        from ..frame.connection import saved_targets

        s = saved_targets()
        return s[0].label if s else None

    def go(self, route: str, *args) -> None:
        self.popmenu.close(update=False)  # (render updates the page)
        # a redraw of the same game page (a switch in its patch list, Customize, ...) keeps the scroll position;
        # another page or game starts at the top
        if not (route == "game" and self.route[:1] == ("game",) and self.route[1:2] == args[:1]):
            self.game_scroll = 0.0
        if self.route[0] == "keyboard" and route != "keyboard":
            self.stop_keyboard()  # leaving the tab removes the virtual keyboard from the Frame
        if self.route[0] == "monitor" and route != "monitor":
            self.stop_monitor()  # leaving the tab ends the Frame's monitor stream
        if route == "frame" and self.route[0] != "frame":
            from ..frame import autopair

            autopair.rescan_soon()  # the user looks for a Frame: the automatic pairing's scan stops backing off
        self.route = (route, *args)
        self.render()

    def render(self) -> None:
        from .views.frame import FrameView
        from .views.game import GameView
        from .views.library import LibraryView
        from .views.settings import SettingsView
        from .views.welcome import WelcomeView

        kind = self.route[0]
        try:
            if kind == "library":
                if self.library_view is None:
                    self.library_view = LibraryView(self)
                view = self.library_view.mount()
            elif kind == "game":
                view = GameView(self, *self.route[1:]).build()
            elif kind == "frame":
                view = FrameView(self).build()
            elif kind == "files":
                from .views.files import FilesView

                if self.files_view is None:
                    self.files_view = FilesView(self)
                view = self.files_view.mount(*self.route[1:])
            elif kind == "screenshots":
                from .views.screenshots import ScreenshotsView

                if self.screenshots_view is None:
                    self.screenshots_view = ScreenshotsView(self)
                view = self.screenshots_view.mount(*self.route[1:])
            elif kind == "live":
                from .views.live import LiveView

                if self.live_view is None:
                    self.live_view = LiveView(self)
                view = self.live_view.mount()
            elif kind == "keyboard":
                from .views.keyboard import KeyboardView

                if self.keyboard_view is None:
                    self.keyboard_view = KeyboardView(self)
                view = self.keyboard_view.mount()
            elif kind == "monitor":
                from .views.monitor import MonitorView

                if self.monitor_view is None:
                    self.monitor_view = MonitorView(self)
                view = self.monitor_view.mount()
            elif kind == "room":
                from .views.room import RoomView

                if self.room_view is None:
                    self.room_view = RoomView(self)
                view = self.room_view.mount()
            elif kind == "settings":
                self.settings_view = SettingsView(self)
                view = self.settings_view.build()
            else:
                view = ft.Row([WelcomeView(self).build()], alignment=ft.MainAxisAlignment.CENTER, expand=True,
                              vertical_alignment=ft.CrossAxisAlignment.START)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            view = C.empty_state(ft.Icons.ERROR_OUTLINE_ROUNDED, tr("Something went wrong"), explain(exc),
                                 C.primary(tr("Back to library"), on_click=lambda e: self.go("library")))
        self._show_view(view)
        self._refresh_sidebar(update=False)
        self.page.update()
        if kind == "library":
            self.library_view.refresh_async()

    def _show_view(self, view: ft.Control) -> None:
        """Put a view into the body: a new route gets a new wrapper that fades in (150 ms, none with Reduce motion:
        sent at opacity 0, raised to 1 once Flutter has it); a redraw of the same route replaces the wrapper's
        content (no animation)."""
        if self.route != self._shown_route or not isinstance(self.switcher.content, ft.Container):
            self._shown_route = self.route
            fade = not self.reduce_motion
            wrapper = ft.Container(view, expand=True, alignment=ft.Alignment.TOP_LEFT, opacity=0.0 if fade else 1.0,
                                   animate_opacity=ft.Animation(150, ft.AnimationCurve.EASE_OUT) if fade else None)
            self.switcher.content = wrapper
            if fade:
                self._fade_in(wrapper)
        else:
            self.switcher.content.content = view

    def _fade_in(self, wrapper: ft.Container) -> None:
        """Raise a new view's wrapper to full opacity just after render() sent it at 0 (a later route may have
        replaced it meanwhile: then nothing)."""
        async def show():
            await asyncio.sleep(0.03)
            if wrapper.opacity != 1.0:
                wrapper.opacity = 1.0
                if self.switcher.content is wrapper:
                    C.update(wrapper)
        try:
            self.page.run_task(show)
        except Exception:  # noqa: BLE001 - no running page (tests): show it at once
            wrapper.opacity = 1.0

    def set_reduce_motion(self, on: bool) -> None:
        self.reduce_motion = bool(on)
        library.set_setting(REDUCE_MOTION, self.reduce_motion)

    def _install_milestone(self, package: str | None) -> None:
        """A game installed on the Frame: the 1st, 10th and 100th different game get a little celebration, once ever
        (ui/easter.record_install: updates and reinstalls don't count; recorded even with easter eggs off, so turning
        them on later can't bring an old milestone back), after the install's own toast has been read."""
        from . import easter

        message = easter.record_install(package)
        if message and easter.enabled():
            def later():
                time.sleep(2.5)
                easter.celebrate(self, message)
            self.page.run_thread(later)

    def _pulse_portal(self) -> None:
        """The wordmark's portal grows and settles once (the Frame just connected)."""
        mark = self._portal_mark
        if mark is None or self.reduce_motion:
            return

        async def pulse():
            import asyncio

            mark.scale = 1.35
            C.update(mark)
            await asyncio.sleep(0.25)
            mark.scale = 1.0
            C.update(mark)
        try:
            self.page.run_task(pulse)
        except Exception:  # noqa: BLE001 - no event loop (tests, closing): it's only decoration
            pass

    def refresh_view(self) -> None:
        """Bring the visible view up to date after a state change without blocking: the library updates only the
        cards that changed; other views re-render."""
        if self.route[0] == "library" and self.library_view is not None:
            self._refresh_sidebar()
            self.library_view.refresh_async()
        elif self.route[0] in ("game", "frame", "welcome", "settings"):
            self.render()
        elif self.route[0] == "files" and (self.files_view is None or self.files_view.root is None
                                           or self.frame_state != "connected"):
            self.render()  # connected / disconnected: switch between the browser and "connect first"
        elif self.route[0] == "screenshots" and (self.screenshots_view is None or self.screenshots_view.root is None
                                                 or self.frame_state != "connected"):
            self.render()
        elif self.route[0] == "live" and (self.live_view is None or self.live_view.root is None
                                          or self.frame_state != "connected"):
            self.render()
        elif self.route[0] == "keyboard" and (self.keyboard_view is None or self.keyboard_view.root is None
                                              or self.keyboard_view.stopped or self.frame_state != "connected"):
            if self.frame_state != "connected":
                self.stop_keyboard()
            self.render()
        elif self.route[0] == "monitor" and (self.monitor_view is None or self.monitor_view.root is None
                                             or self.monitor_view.stopped or self.frame_state != "connected"):
            if self.frame_state != "connected":
                self.stop_monitor()
            self.render()
        elif self.route[0] == "room":
            if self.room_view is None or self.room_view.root is None or self.frame_state != "connected":
                self.render()
            else:
                self.room_view.refresh()  # (scan progress, the room loading: properties only)
        else:
            self._refresh_sidebar()

    def stop_live(self) -> None:
        if self.live_view is not None:
            self.live_view.stop()

    def stop_keyboard(self) -> None:
        if self.keyboard_view is not None:
            self.keyboard_view.stop()

    def stop_monitor(self) -> None:
        if self.monitor_view is not None:
            self.monitor_view.stop()

    def stop_room(self) -> None:
        if self.room_view is not None:
            self.room_view.stop()

    def open_game(self, package: str, advanced: bool = False, show_all: bool = False) -> None:
        self.go("game", package, advanced, show_all)

    def navigate(self, index: int, **kw) -> None:  # older callers (scripts)
        routes = [key for key, _, _ in NAV]
        self.go(routes[index] if 0 <= index < len(routes) else "library")

    def show_activity(self, on: bool) -> None:
        self.activity.set_open(on)
        self.page.update()

    def toast(self, message: str, error: bool = False, action: str | None = None, on_action=None) -> None:
        """A temporary notification: closes itself (errors and ones with a button stay a little longer) or with its
        X. persist=False: Flutter otherwise keeps a snack bar with an action open until it's swiped away."""
        self.page.show_dialog(ft.SnackBar(
            ft.Text(message, color=T.TEXT), bgcolor=T.soft(T.ERROR, 0.9) if error else T.SURFACE_3,
            action=action, on_action=on_action, behavior=ft.SnackBarBehavior.FLOATING, width=T.px(520),
            shape=ft.RoundedRectangleBorder(radius=T.RADIUS_SM), duration=8000 if error else 6000 if action else 4000,
            persist=False, show_close_icon=True, close_icon_color=T.TEXT_2))

    def run_bg(self, fn, *args) -> None:
        def wrapper():
            try:
                fn(*args)
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc()
                applog.log.exception("background task failed")
                self.toast(explain(exc), error=True)
        self.page.run_thread(wrapper)

    def copy(self, text: str) -> None:
        try:
            self.page.run_task(ft.Clipboard().set, text)
            self.toast(tr("Copied"))
        except Exception:  # noqa: BLE001
            self.toast(tr("Couldn't copy — select the text instead"), error=True)

    def _on_key(self, e: ft.KeyboardEvent) -> None:
        if self.popmenu.handle_key(e.key):
            return  # an open menu takes every key (arrows, Enter, Esc; nothing reaches the search behind it)
        if self._typing_on_frame:
            return  # Type on Frame is open: Esc and shortcuts belong to the Frame
        lib = self.library_view if self.route[0] == "library" else None
        if e.key == "Escape" and self.activity.open:
            self.show_activity(False)
        elif e.key == "Escape" and lib and lib.search_focused and lib.search.value:
            lib.clear_search()  # Esc in the search clears it
        elif (e.key == "Backspace" and self.route[0] == "files" and self.files_view is not None
              and not (e.ctrl or e.alt or e.meta or e.shift) and not C.dialog_open(self.page)):
            self.files_view.go_up()  # like a file manager: Backspace goes to the folder above (GitHub #411)
        elif e.key.upper() == "F" and (e.ctrl or e.meta) and self.route[0] == "library" and self.search_field:
            try:
                self.page.run_task(self.search_field.focus)
            except Exception:  # noqa: BLE001
                pass
        elif lib:  # type to search: keys typed anywhere on the Library go to its search
            from .views.library import should_capture, typed_char

            dialog = C.dialog_open(self.page)
            if (e.key == "Backspace" and not (e.ctrl or e.alt or e.meta) and not dialog and not lib.search_focused
                    and lib.search.value):
                lib.type_key(None, backspace=True)
                return
            char = typed_char(e.key, e.shift, e.ctrl, e.alt, e.meta)
            if should_capture(self.route[0], dialog, lib.search_focused, char, lib.search.value or ""):
                lib.type_key(char)

    # ================================================================== jobs
    def _on_job(self, job: Job | None) -> None:
        self._refresh_sidebar()
        self.activity.refresh()
        self._keep_frame_awake()
        if job and job.state in ("done", "failed", "cancelled") and job.finished and id(job) not in self._handled_jobs:
            self._handled_jobs.add(id(job))
            if job.kind == "app-update" and job.state != "done":
                self.updater.restart = None  # the update didn't get ready: don't quit
            self.updater.on_jobs_changed()  # an update waiting for the queue to empty installs now
            if job.kind in ("install", "test", "uninstall", "tool-frame") and self.target:
                self.refresh_frame(quiet=True, with_drives=job.kind != "test")
            if job.kind == "tool-frame" and self.route[0] == "files" and self.files_view is not None:
                # show what an upload added  # re-renders when the Frame's list changed (e.g. after an uninstall)
                self.files_view.load()
            if job.kind == "install" and job.package and job.package in self._records():
                self._record(job.package, to=job.to, state="paused" if job.state == "cancelled" else "failed",
                             error=job.error, stage=job.stage)
            summary = job.summary or {}
            if job.kind in ("install", "test") and (job.state == "failed" or
                                                    (job.state == "done" and summary.get("verdict") == "fail")):
                self._failures.append(job)
            if not any(j.active and j.kind in ("install", "test") for j in self.jobs.jobs) and self._failures:
                failures, self._failures = self._failures, []
                self.page.run_thread(lambda: self.show_failures(failures))
            if job.state == "done":
                msg = job.result if isinstance(job.result, str) else tr("{title}: done").format(title=job.title)
                pkg = job.package
                self.toast(msg, action=tr("Open") if pkg and self.route[:2] != ("game", pkg) else tr("Details"),
                           on_action=(lambda e: self.open_game(pkg)) if pkg and self.route[:2] != ("game", pkg)
                           else (lambda e: self.show_activity(True)))
                if job.kind == "install" and job.to == "frame" and summary.get("verdict") != "fail":
                    self._install_milestone(job.package)
            elif job.state == "failed":
                msg = tr("{title} failed: {error}").format(title=job.title, error=job.error)
                pkg = job.package
                if job.kind in ("install", "test") and pkg:  # one click to the diagnostics + prefilled issue
                    self.toast(msg, error=True, action=tr("Report a problem…"),
                               on_action=lambda e: self.report_problem_dialog(pkg))
                else:
                    self.toast(msg, error=True, action=tr("Details"),
                               on_action=lambda e: self.show_activity(True))
            self.refresh_view()
            if job.kind in ("scan", "task") and self.exe_queue:  # (a task: a newer PC VR game version)
                self.page.run_thread(self.next_exe_choice)
        elif job and job.active and job.package and self.route[:2] == ("game", job.package):
            pkg, transit = self.hero_transit or (None, None)
            if pkg == job.package and transit is not None:  # the hero's transit: properties only, no re-render
                transit.set(job, **self.transit_info(job))
                C.update(transit.control)
            elif job.state == "running":
                self.render()
        elif job and job.state == "running" and job.package and self.route[0] == "library" and \
                not getattr(job, "_card_marked", 0):
            job._card_marked = 1  # "Working…" badge on the card
            self.refresh_view()

    def submit(self, title: str, run, package: str | None = None, kind: str = "task", open_panel: bool = False,
               to: str = "frame") -> Job:
        # jobs that use the Frame wait for it (queue paused) when it drops off the network, instead of failing
        needs_frame = kind in ("install", "test", "uninstall", "tool-frame") and to == "frame"
        job = self.jobs.submit(Job(title, run, package, kind, to=to, needs_frame=needs_frame))
        if open_panel:
            self.show_activity(True)
        elif self.route[0] == "game":
            self.render()
        else:
            self.refresh_view()
        return job

    def job_followups(self, job: Job) -> list[ft.Control]:
        out = []
        summary = getattr(job, "summary", None)
        if job.kind == "install" and job.state in ("failed", "cancelled") and job.package and \
                job.package in self._records():
            out.append(C.primary(tr("Resume"), ft.Icons.PLAY_ARROW_ROUNDED,
                                 lambda e: self._submit_install(job.package, getattr(job, "to", "frame"),
                                                                apk_only=getattr(job, "apk_only", False))))
        if job.kind in ("install", "test") and job.package and (summary or {}).get("verdict") == "pass":
            from .views.game import should_ask_to_share

            g = library.game(job.package) or {}
            if should_ask_to_share(g, True):
                out.append(C.secondary(tr("Works in the headset? Share…"), ft.Icons.VOLUNTEER_ACTIVISM_OUTLINED,
                                       lambda e: self.share_config_dialog(job.package)))
        if summary and summary.get("suggestions") and job.package:
            sugg = summary["suggestions"]
            label = (tr("Reinstall with Proton Experimental") if sugg == [pipeline.PROTON_TOOL]
                     else tr("Reinstall with suggested patches"))
            out.append(C.primary(label, ft.Icons.HEALING_OUTLINED,
                                 lambda e: (pipeline.apply_suggestions(job.package, sugg),
                                            self.install(job.package, getattr(job, "to", "frame")))))
        if job.package and job.state != "running" and library.game(job.package):
            out.append(C.ghost(tr("Open game"), ft.Icons.ARROW_FORWARD_ROUNDED, lambda e: self.open_game(job.package)))
        return out

    # ================================================================== game actions
    def pc_installs(self) -> dict:
        from ..targets.pc_revive import local_installs

        if not self._pc_cache or time.time() - self._pc_cache[0] > 2:
            self._pc_cache = (time.time(), local_installs())
        return self._pc_cache[1]

    def transit_info(self, job: Job) -> dict:
        """What the install transit shows for a job besides its progress (title, destination, cover), looked up once
        per job: the transit follows every progress tick."""
        cache = self.__dict__.setdefault("_transit_infos", {})
        info = cache.get(job.id)
        if info is None:
            from ..artwork import thumbs

            pkg = job.package
            g = library.game(pkg) if pkg else None
            dest = tr("this PC") if job.to == "pc" else \
                (self.target.label if self.target else None) or self._saved_name() or tr("Steam Frame")
            info = {"title": self._title(pkg) if g else job.title, "dest": dest,
                    "art": thumbs.url(pkg, ("icon", "square", "portrait"), 96, wait=False) if g else None,
                    "icon": C.platform_icon(g or {})}
            if len(cache) > 50:
                cache.clear()
            cache[job.id] = info
        return info

    def _title(self, pkg: str) -> str:
        from .views.library import display_title, twins

        g = library.game(pkg)
        if g:
            return display_title(g, twins(library.games()))
        # a game on the Frame that isn't in this library (Frame page → Installed): the name it has there
        on_frame = next((d for d in (self.frame_info or {}).get("installed", []) if d.get("package") == pkg), None)
        return (on_frame or {}).get("title") or pkg

    def install_options(self, g: dict) -> list[tuple]:
        """[(label, icon, on_click, disabled, tooltip)] — the first is the primary action."""
        pkg = g["package"]
        connected = self.frame_state == "connected"
        st = C.install_state(g, self.frame_info)
        frame_label = {"installed": tr("Reinstall on Frame"),
                       "outdated": tr("Update on Frame")}.get(st, tr("Install on Frame"))
        blocked = (g.get("recipe") or {}).get("status") == "unsupported" and g.get("kind") != "rift"
        if blocked and connected:  # known blocker: still allowed (e.g. to try a fix), after a warning
            frame_label = {"installed": tr("Reinstall anyway…"),
                           "outdated": tr("Update anyway…")}.get(st, tr("Install anyway…"))
            return [(frame_label, ft.Icons.WARNING_AMBER_ROUNDED, lambda e: self.install_blocked(pkg), False,
                     tr("Marked \"Can't run\": ") + ((g.get("recipe") or {}).get("notes") or tr("a known blocker")))]
        frame_opt = (frame_label, G.FRAME, lambda e: self.install(pkg, "frame"), False, None) \
            if connected else (tr("Connect your Frame"), ft.Icons.LINK_ROUNDED, lambda e: self.go("frame"), False,
                               tr("Connect your Steam Frame first."))
        if g.get("kind") != "rift":
            return [frame_opt]
        from ..core import winhost

        on_pc = pkg in self.pc_installs()
        stale = on_pc and C.pc_outdated(g, self.pc_installs()[pkg])
        pc_label = (tr("Update on this PC") if stale else tr("Reinstall on this PC") if on_pc
                    else tr("Install on this PC"))
        pc_opt = (pc_label,
                  G.PC, lambda e: self.install(pkg, "pc"), not winhost.available(),
                  tr("The launch settings changed since the install — update the Steam shortcut.") if stale else
                  None if winhost.available() else tr("Needs Windows (or WSL)."))
        return [frame_opt, pc_opt] if connected or not winhost.available() else [pc_opt, frame_opt]

    def play_options(self, g: dict) -> list[tuple]:
        """[(label, icon, on_click, disabled, tooltip)] for where the game is installed and can be started now."""
        pkg = g["package"]
        out = []
        if self.frame_state == "connected" and C.install_state(g, self.frame_info) in ("installed", "outdated"):
            out.append((tr("Play on Frame"), ft.Icons.PLAY_ARROW_ROUNDED, lambda e: self.play(pkg, "frame"), False,
                        tr("Starts the game on the Frame — put the headset on.")))
        if g.get("kind") == "rift" and pkg in self.pc_installs() and \
                not ((g.get("analysis") or {}).get("extra") or {}).get("flat"):
            out.append((tr("Play on this PC"), ft.Icons.PLAY_ARROW_ROUNDED, lambda e: self.play(pkg, "pc"), False,
                        tr("Starts the game in SteamVR on this PC.")))
        return out

    PLAY_COOLDOWN = 20  # s: a second Play while Steam/Lepton still start the game only gets Steam's AppError_16

    def play(self, pkg: str, to: str = "frame") -> None:
        title = self._title(pkg)
        started = getattr(self, "_play_started", {})
        self._play_started = started
        if time.time() - started.get((pkg, to), 0) < self.PLAY_COOLDOWN:
            self.toast(tr("{title} is already starting — put the headset on").format(title=title))
            return
        started[(pkg, to)] = time.time()

        def work():
            try:
                res = self._target_for(to).launch(pkg) or {}
            except Exception as exc:
                started.pop((pkg, to), None)  # a failed start can be retried right away
                if not isinstance(exc, AgentFailed) or to != "frame" or NOT_IN_LIBRARY not in str(exc):
                    raise
                self._add_then_play(pkg, title)  # e.g. the shortcut step failed during the install
                return
            library.set_fields(pkg, last_played=time.time())
            steam = res.get("steam") or {}
            if to == "frame" and steam:  # what the Frame's Steam logged about this launch (GitHub #21/#30)
                if res.get("first_try"):
                    applog.log.info("Play %s: Steam refused the library entry %s; devkit entry: %s", pkg,
                                    res["first_try"].get("lines"), res.get("gameid"))
                applog.log.info("Play %s (%s): Steam %s %s", pkg, res.get("via"), steam.get("result"),
                                steam.get("lines"))
            if to == "frame" and res.get("fallback_error"):
                applog.log.info("Play %s: devkit entry failed: %s", pkg, res["fallback_error"])
            if to == "frame" and res.get("first_try") and steam.get("result") != "error":
                # Steam ignored FramePort's library entry: the game was added the way Valve's devkit tool does it
                self.toast(tr("The Frame's Steam didn't accept {title}, so it was added as \"Devkit Game: …\". "
                              "Starting it now — put the headset on.").format(title=title))
            elif to == "frame" and steam.get("result") == "error" and steam.get("code") == 16:
                # AppError_16: "WaitingPrevProcess" - the game is still starting or running (GitHub #41)
                self.toast(tr("{title} is already running on the Frame — put the headset on").format(title=title))
            elif to == "frame" and steam.get("result") == "error":  # 9 = "Game configuration unavailable"
                started.pop((pkg, to), None)
                self.toast(tr("The Frame's Steam couldn't start {title} (error {code}). Please report it.").format(
                    title=title, code=steam.get("code")), error=True,
                           action=tr("Report a problem…"), on_action=lambda e: self.report_problem_dialog(pkg))
            elif to == "frame":
                self.toast(tr("Starting {title} on the Frame — put the headset on").format(title=title))
            elif res.get("steamvr") is False:
                msg = tr("Starting {title}, but SteamVR isn't running, so it may open flat. "
                         "Start SteamVR and try again.").format(title=title)
                self.toast(msg, error=True)
            else:
                self.toast(tr("Starting SteamVR and {title} — put the headset on").format(title=title))
        self.run_bg(work)

    def _add_then_play(self, pkg: str, title: str) -> None:
        def run(job: Job):  # (jobs get the Job, not a reporter: this raised TypeError in 0.6.3)
            target = self._target_for("frame")
            status = target.add_to_library([pkg], job.reporter)
            if status.get("state") == "waiting":  # Desktop Mode is open (FramePort on the Frame) or a game runs
                return (tr("{title} joins the Frame's Steam library when you're back in Gaming Mode — start it "
                           "there").format(title=title) if status.get("reason") == "desktop" else
                        tr("{title} joins the Frame's Steam library once the running game closes")
                        .format(title=title))
            if not any(a.get("package") == pkg for a in status.get("added", [])):
                raise RuntimeError(tr("{title} couldn't be added to the Frame's Steam library: {why}").format(
                    title=title, why="; ".join(status.get("errors") or []) or tr("no answer from the Frame")))
            time.sleep(15)  # Steam restarted: give it time to load the library before asking it to launch
            target.launch(pkg)
            library.set_fields(pkg, last_played=time.time())
            return tr("Starting {title} on the Frame — put the headset on").format(title=title)
        self.toast(tr("Adding {title} to the Frame's Steam library — Steam restarts once").format(
            title=title))
        self.submit(tr("Add to Steam library: {title}").format(title=title), run, pkg, "tool-frame")

    def quick_action(self, g: dict) -> tuple[str | None, str | None]:
        """(tooltip, kind) for a library card's round button; kind: play | install | update | reinstall (None: no
        button, e.g. while a job runs for the game or before a Frame is connected)."""
        pkg = g["package"]
        if self.jobs.busy_with(pkg):
            return None, None
        play = self.play_options(g)
        if play:
            return play[0][0], "play"
        opts = [o for o in self.install_options(g) if o[2] and not o[3]]
        if not opts or opts[0][1] == ft.Icons.LINK_ROUNDED:  # "Connect your Frame" isn't a quick action
            return None, None
        if opts[0][1] == G.PC:  # installing on this PC comes first
            dep = self.pc_installs().get(pkg)
            kind = "update" if dep and C.pc_outdated(g, dep) else "reinstall" if dep else "install"
        else:
            kind = {"installed": "reinstall", "outdated": "update"}.get(C.install_state(g, self.frame_info), "install")
        return opts[0][0], kind

    def primary_action(self, pkg: str) -> None:
        g = library.game(pkg)
        opts = [o for o in self.play_options(g) + self.install_options(g) if o[2] and not o[3]]
        if opts:
            opts[0][2](None)

    def game_actions(self, pkg: str, quick: bool = True, recipe: bool = False) -> list:
        """A game's menu (menus.menu_sections: items, menus.Submenu groups, dividers), shown by app.popmenu.
        quick=True is the library's right-click menu; False is the game page's "…" menu, the same structure without
        what the page's hero has (play/install, Open game page, Select, progress + Cancel while a job runs).
        recipe=True: the recipe's actions alone (menus.recipe_actions: the recipe card's buttons)."""
        from .menus import MenuState, menu_sections, recipe_actions

        g = library.game(pkg)
        if not g:
            return []
        rift, linux = g.get("kind") == "rift", g.get("kind") == "linux"
        job = self.jobs.busy_with(pkg)
        connected = self.frame_state == "connected"
        lv = self.library_view
        handlers: dict[str, Callable] = {
            "progress": lambda e: self.show_activity(True),
            "cancel": lambda e: self.jobs.cancel(job),
            "open": lambda e: self.open_game(pkg),
            "select": lambda e: (lv.selected.add(pkg), lv.set_select_mode(True)),
            "settings": lambda e: self.settings_dialog(pkg),
            "screenshots": lambda e: self.go("screenshots", pkg),
            "files": lambda e: self.go("files", pkg),
            "rename": lambda e: self.rename_game(pkg),
            "find_art": lambda e: self.find_artwork(pkg),
            "custom_art": lambda e: self.custom_artwork(pkg),
            "steam_art": lambda e: self.update_steam_art(pkg),
            "reset_recipe": lambda e: self.reset_recipe(pkg),
            "pick_recipe": lambda e: self.pick_recipe(pkg),
            "save_recipe": lambda e: self.save_known_good(pkg),
            "share": lambda e: self.share_config_dialog(pkg),
            "test_frame": lambda e: self.test_game(pkg, "frame"),
            "test_pc": lambda e: self.test_game(pkg, "pc"),
            "analyze": lambda e: self.reanalyze(pkg),
            "build": lambda e: self.build_game(pkg),
            "program": lambda e: self.choose_exe(pkg),
            "details": lambda e: self.refresh_details(pkg),
            "logs": lambda e: self.collect_logs(pkg),
            "report": lambda e: self.report_problem_dialog(pkg),
            "move": lambda e: self.move_game(pkg),
            "update_app": lambda e: self.update_app_only(pkg),
            "youtube_8k": lambda e: self.youtube_8k(pkg),
            "new_apk": lambda e: self.page.run_task(self.update_with_apk, pkg),
            "new_version": lambda e: self.page.run_task(self.update_with_version, pkg),
            "check_link": lambda e: self._update_from_link([pkg]),
            "uninstall_frame": lambda e: self.uninstall(pkg, "frame"),
            "uninstall_pc": lambda e: self.uninstall(pkg, "pc"),
            "remove": lambda e: self.remove_from_library(pkg),
            "backup_saves": lambda e: self.backup_saves(pkg),
            "restore_saves": lambda e: self.restore_saves(pkg),
            "saves_folder": lambda e: self.open_saves_folder(pkg),
        }
        if recipe:
            return recipe_actions(g, handlers.__getitem__)
        enabled = (lambda opts: [(label, icon, handler) for label, icon, handler, disabled, _ in opts
                                 if handler and not disabled])
        busy = bool(job)
        on_frame = connected and C.install_state(g, self.frame_info) in ("installed", "outdated")
        st = MenuState(
            quick=quick, connected=connected, job=busy, on_frame=on_frame,
            saves=on_frame and not rift and not linux,
            on_pc=rift and pkg in self.pc_installs(),
            plays=[] if busy or not quick else enabled(self.play_options(g)),
            installs=[] if busy or not quick else enabled(self.install_options(g)),
            settings=self.has_game_settings(g), programs=rift or (linux and bool(self.linux_programs(g))),
            selectable=lv is not None,
            media_button=C.is_media_player(g) and not rift,
            movable=connected and C.frame_drive(g, self.frame_info) is not None, android=not rift and not linux,
            new_version=rift or linux, link=deeplink.can_check_link(g.get("link")))
        return menu_sections(g, st, handlers.__getitem__)

    @staticmethod
    def linux_programs(g: dict) -> list[str]:
        """The other arm64 programs a Linux app could start with (empty for a lone AppImage/program)."""
        extra = (g.get("analysis") or {}).get("extra") or {}
        cands = [] if extra.get("files") else list(extra.get("candidates") or [])
        return cands if len(cands) > 1 else []

    def install(self, pkg: str, to: str = "frame", confirmed: bool = False) -> Job | None:
        if confirmed:
            return self._submit_install(pkg, to)
        self.install_many([pkg], to)
        return None

    # ---------------------------------------------------------------- queueing several installs
    def upload_estimate(self, pkgs: list[str], to: str = "frame") -> int:
        """Bytes these installs add on the target: the APK, plus the game's data unless it's installed already
        (updates only re-send what changed)."""
        info = getattr(self, "frame_info", None) or {}
        installed = {d.get("package") for d in info.get("installed", [])} if to == "frame" else set()
        return sum(self._upload_bytes(p, p in installed) for p in pkgs)

    @staticmethod
    def _upload_bytes(pkg: str, installed: bool, apk_only: bool = False) -> int:
        g = library.game(pkg) or {}
        if g.get("kind") == "rift":
            return 0 if installed else int((g.get("analysis") or {}).get("extra", {}).get("data_bytes") or 0)
        apk, total = (g.get("build") or {}).get("apk") or g.get("apk"), 0
        try:
            total += Path(apk).stat().st_size if apk else 0
        except OSError:
            pass
        return total if installed or apk_only else total + int(g.get("data_bytes") or 0)

    def space_shortfalls(self, pkgs: list[str]) -> list[tuple[dict, int, int]]:
        """Frame drives these installs would overfill (the drive each game goes to: its own when installed, else the
        one chosen for new games), from the drive list fetched at connect (`frame_drives`)."""
        info = getattr(self, "frame_info", None) or {}
        deps = {d.get("package"): d for d in info.get("installed", [])}
        items = [(deps.get(p), self._upload_bytes(p, p in deps)) for p in pkgs]
        return drives.space_shortfalls(items, drives.install_dest(), getattr(self, "frame_drives", None),
                                       info.get("free_bytes"))

    def _remember_drives(self, target) -> None:
        """Fetch the Frame's drives for the space check before queueing installs (agents before v63 have none)."""
        try:
            self.frame_drives = target.drives()
        except Exception as exc:  # noqa: BLE001 - the check then falls back to internal storage only
            applog.log.info("drive list unavailable: %s", exc)
            self.frame_drives = None

    def install_many(self, pkgs: list[str], to: str = "frame", allow_blocked: bool = False,
                     then: Callable[[], None] | None = None) -> None:
        """Queue installs. Everything that needs a decision is asked first (which program starts each Rift game, one
        at a time; then one dialog per question with a checkbox per game), then all of them run in the background.
        Games marked "Can't run" are skipped unless allow_blocked (the user chose "Install anyway"). `then` runs once
        the installs are queued or there was nothing to queue (not when the user cancels)."""
        from .views.exe_dialog import show_exe_dialog

        if getattr(self, "_asking", False):  # another install's questions are still open
            self.toast(tr("Answer the open install question first"))
            return
        self._asking = True

        def finished() -> None:
            self._asking = False
            if then:
                then()

        def cancel(e=None) -> None:
            self._asking = False
            self.page.pop_dialog()

        def closed(e=None) -> None:  # closed without a button (Esc): like Cancel
            self._asking = False

        games = [library.game(p) for p in pkgs]
        games = [g for g in games if g and not self.jobs.busy_with(g["package"])]
        skipped = [g for g in games if to == "pc" and g.get("kind") != "rift" or
                   not allow_blocked and g.get("kind") != "rift"
                   and (g.get("recipe") or {}).get("status") == "unsupported"]
        games = [g for g in games if g not in skipped]
        if not games:
            why = tr(" ({len} can't be installed there)").format(len=len(skipped)) if skipped else ""
            self.toast(tr("Nothing to install") + why)
            finished()
            return
        need_exe = [g["package"] for g in games if g.get("kind") == "rift" and g.get("exe_confirmed") is False]

        def ask_exe(i=0):
            if i < len(need_exe):
                show_exe_dialog(self, need_exe[i], remaining=len(need_exe) - i - 1, on_done=lambda: ask_exe(i + 1))
            else:
                ask_frame_oculus()

        def ask_frame_oculus():
            # Installing an Oculus/LibOVR Rift game on the Frame: warn that it needs Revive (which can't run there)
            if to != "frame":
                return ask_obb()
            oculus = [g for g in games if g.get("kind") == "rift"
                      and "pcvr.revive" in (g.get("recipe") or {}).get("patches", {})]
            if not oculus:
                return ask_obb()
            boxes = {g["package"]: ft.Checkbox(label=self._title(g["package"]), value=False, active_color=T.ACCENT)
                     for g in oculus}
            pick = C.one_choice()

            def ok(e):
                nonlocal games
                self.page.pop_dialog()
                keep = {p for p, b in boxes.items() if b.value}
                games = [g for g in games if g not in oculus or g["package"] in keep]
                if not games:
                    self.toast(tr("Nothing to install — play these games on this PC"))
                    finished()
                    return
                ask_obb()
            self.page.show_dialog(C.dialog(
                tr("These games can't run on the Steam Frame"),
                ft.Column([
                    C.body(tr("These PC VR games need Revive, which can't run on the Frame. Play them on this PC, "
                           "or tick any to try on the Frame anyway.")),
                    *boxes.values()], spacing=T.S2, tight=True, scroll=ft.ScrollMode.AUTO),
                height=T.px(min(130 + 36 * len(boxes), 480)),  # fits the list; scrolls when long
                modal=True, on_dismiss=pick(closed),
                actions=[C.ghost(tr("Cancel"), on_click=pick(cancel)),
                         C.primary(tr("Continue"), on_click=pick(ok))]))

        def ask_obb():
            # the game expects a data file (.obb) that wasn't found next to its APK: it would hang at start (#85)
            missing = [g for g in games if pipeline.missing_obb(g)]
            if not missing:
                return ask_license()
            boxes = {g["package"]: ft.Checkbox(label=self._title(g["package"]), value=False, active_color=T.ACCENT)
                     for g in missing}
            pick = C.one_choice()

            def ok(e):
                nonlocal games
                self.page.pop_dialog()
                keep = {p for p, b in boxes.items() if b.value}
                games = [g for g in games if g not in missing or g["package"] in keep]
                if not games:
                    self.toast(tr("Nothing to install — add the game data (.obb) first"))
                    finished()
                    return
                ask_license()
            self.page.show_dialog(C.dialog(
                tr("Game data (.obb) not found"),
                ft.Column([
                    C.body(tr("Game data (.obb) is missing, so these games hang at start. Put the .obb files in a "
                              "folder named after the game next to the APK, then add it again.")),
                    *boxes.values()], spacing=T.S2, tight=True, scroll=ft.ScrollMode.AUTO),
                height=T.px(min(150 + 36 * len(boxes), 480)),  # fits the list; scrolls when long
                modal=True, on_dismiss=pick(closed),
                actions=[C.ghost(tr("Cancel"), on_click=pick(cancel)),
                         C.primary(tr("Continue"), on_click=pick(ok))]))

        def ask_license():
            from ..core import winhost

            sdk = [g for g in games
                   if g.get("kind") == "rift" and (g["analysis"].get("extra") or {}).get("platform_sdk")]
            if not sdk or to == "pc" and winhost.oculus_platform_dir():
                return go([g["package"] for g in games])  # the Meta Horizon app provides the Platform SDK here
            frame = to == "frame"
            boxes = {g["package"]: ft.Checkbox(label=self._title(g["package"]), value=not frame,
                                               active_color=T.ACCENT) for g in sdk}
            pick = C.one_choice()

            def ok(e):
                self.page.pop_dialog()
                keep = {p for p, b in boxes.items() if b.value}
                go([g["package"] for g in games if g not in sdk or g["package"] in keep])
            self.page.show_dialog(C.dialog(
                tr("These games need Meta's Horizon app"),
                ft.Column([
                    C.body(tr("The Frame doesn't have Meta's Horizon app, so these games crash at start. Play them on "
                           "this PC, or tick any you still want to try.") if frame else
                           tr("They check your Meta license through the Horizon app, which isn't on this PC, so "
                           "they may quit at start. Untick any to skip.")),
                    *boxes.values()], spacing=T.S2, tight=True, scroll=ft.ScrollMode.AUTO),
                height=T.px(min(130 + 36 * len(boxes), 480)),  # fits the list; scrolls when long
                modal=True, on_dismiss=pick(closed),
                actions=[C.ghost(tr("Cancel"), on_click=pick(cancel)),
                         C.primary(tr("Install"), on_click=pick(ok))]))

        def go(final: list[str]):
            short = self.space_shortfalls(final) if to == "frame" else []
            if short:
                # warn before queueing: the installs would fail one by one once the drive is full (checked per drive:
                # new games go to the drive chosen on the Frame page, installed ones stay where they are)
                lines = []
                for d, need, free in short:
                    if d.get("internal"):
                        lines.append(tr("These installs need about {need}, but the Frame has {free} free.")
                                     .format(need=fmt_size(need), free=fmt_size(max(free, 0))))
                    else:
                        lines.append(tr("These installs need about {need}, but {drive} has {free} free.")
                                     .format(need=fmt_size(need), drive=d.get("label") or d.get("path"),
                                             free=fmt_size(max(free, 0))))
                lines.append(tr("Uninstall games you don't play, install fewer at once, or pick another drive on "
                                "the Frame page."))
                pick = C.one_choice()
                self.page.show_dialog(C.dialog(
                    tr("Not enough space on the Frame"), modal=True, size="s",
                    content=C.body(" ".join(lines)),
                    on_dismiss=pick(closed),
                    actions=[C.ghost(tr("Cancel"), on_click=pick(cancel)),
                             C.secondary(tr("Install anyway"), on_click=pick(lambda e: (self.page.pop_dialog(),
                                                                                         queue(final))))]))
                return
            queue(final)

        def queue(final: list[str]):
            for p in final:
                self._submit_install(p, to)
            if len(final) > 1:
                msg = tr("Queued {len} installs — they run one at a time").format(len=len(final))
                self.toast(msg,
                           action=tr("Activity"), on_action=lambda e: self.show_activity(True))
            if self.library_view:
                self.library_view.set_select_mode(False)
            finished()
        try:
            ask_exe()
        except Exception:
            self._asking = False  # never leave installs blocked behind a question that failed to show
            raise

    def show_failures(self, jobs: list[Job]) -> None:
        """One pop-up for everything that went wrong in a batch: what happened, and Resume / Uninstall / log."""
        installed = {d["package"] for d in (self.frame_info or {}).get("installed", [])}
        recs = self._records()
        rows = []
        for job in jobs:
            pkg, to = job.package, getattr(job, "to", "frame")
            s = job.summary or {}
            fatal = [f for f in s.get("findings", []) if f.get("severity") == "fatal"] or s.get("findings", [])
            if job.state == "failed" and pkg in recs:
                why = tr("It stopped at \u201c{value}\u201d. {error} Resume picks up where it stopped.").format(
                    value=(job.stage or tr("Install")).rstrip("…. "), error=job.error)
            elif job.state == "failed":
                why = job.error
            else:
                why = tr("Installed, but it didn't start: ") + (
                    fatal[0]["diagnosis"] if fatal
                    else tr("it stopped after: {value}").format(value=C.test_result(None, s["milestone"])[1])
                    if s.get("milestone") else tr("it stopped right at the start"))
            buttons = []
            if pkg in recs:
                buttons.append(C.primary(tr("Resume"), ft.Icons.PLAY_ARROW_ROUNDED,
                                         lambda e, p=pkg, t=to: (self.page.pop_dialog(), self._submit_install(p, t))))
            if to == "frame" and (pkg in installed or pkg in recs):
                buttons.append(C.secondary(tr("Uninstall from Frame…"), ft.Icons.DELETE_OUTLINE_ROUNDED,
                                           lambda e, p=pkg: (self.page.pop_dialog(), self.uninstall(p, "frame"))))
            elif to == "pc" and pkg in self.pc_installs():
                buttons.append(C.secondary(tr("Uninstall from this PC…"), ft.Icons.DELETE_OUTLINE_ROUNDED,
                                           lambda e, p=pkg: (self.page.pop_dialog(), self.uninstall(p, "pc"))))
            if job.log_path:
                buttons.append(C.ghost(tr("Launch log"), ft.Icons.DESCRIPTION_OUTLINED,
                                       lambda e, j=job: self.show_log_file(j.log_path, j.title)))
            buttons.append(C.ghost(tr("Report a problem…"), ft.Icons.BUG_REPORT_OUTLINED,
                                   lambda e, p=pkg: (self.page.pop_dialog(), self.report_problem_dialog(p))))
            rows.append(C.card(ft.Column([
                C.body(self._title(pkg) if pkg else job.title, T.TEXT, weight=ft.FontWeight.W_600),
                C.body(why, T.TEXT_2, selectable=True),
                ft.Row(buttons, spacing=T.S2, wrap=True),
            ], spacing=T.S2)))
        n = len(jobs)
        failed = [j for j in jobs if j.state == "failed"]
        if failed:  # what a failed install never touches, said where the user worries about it
            rows.append(C.meta(tr("Your saves on the Frame and each game's signing key are kept.")))
        one = self._title(jobs[0].package) if jobs[0].package else jobs[0].title
        self.page.show_dialog(C.dialog(
            tr_n("{n} game ran into a problem", "{n} games ran into problems", n) if n > 1 else
            tr("{value} didn't finish installing").format(value=one) if failed else
            tr("{value} installed, but didn't start").format(value=one),
            ft.Column(rows, spacing=T.S3, scroll=ft.ScrollMode.AUTO, tight=True),
            height=T.px(min(160 * n + 20, 520)),
            actions=[C.ghost(tr("Details"), on_click=lambda e: (self.page.pop_dialog(), self.show_activity(True))),
                     C.primary(tr("Close"), on_click=lambda e: self.page.pop_dialog())]))

    def show_log_file(self, path: str | None, title: str = "") -> None:
        """The full launch log in a viewer where it can be selected and copied as a whole."""
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace") if path else ""
        except OSError as exc:
            text = tr("Couldn't read {path}: {exc}").format(path=path, exc=explain(exc))
        lines = text.splitlines()
        shown = "\n".join(lines[-4000:])
        self.page.show_dialog(C.dialog(
            tr("Launch log · {title}").format(title=title),
            ft.Column([
                C.meta(f"{path} · " + (tr_n("{n} line", "{n} lines", len(lines)) if len(lines) <= 4000 else
                                       tr("{n} lines, the last 4000 shown").format(n=len(lines))),
                       selectable=True),
                ft.Container(ft.Column([ft.Text(shown, size=T.px(11), font_family="monospace", color=T.TEXT_2,
                                                selectable=True)], scroll=ft.ScrollMode.AUTO),
                             bgcolor=T.BG, border_radius=T.RADIUS_SM, padding=T.S3, expand=True),
            ], spacing=T.S2), size="l", height=T.px(620),
            actions=[C.ghost(tr("Copy all"), ft.Icons.CONTENT_COPY_ROUNDED, lambda e: self.copy(text)),
                     C.primary(tr("Close"), on_click=lambda e: self.page.pop_dialog())]))

    def _records(self) -> dict:
        return dict(library.setting("ui.installs") or {})

    def _record(self, pkg: str, **fields) -> None:
        def change(recs):
            recs = dict(recs or {})
            if fields.get("remove"):
                recs.pop(pkg, None)
            else:
                recs[pkg] = {**recs.get(pkg, {}), **fields, "time": time.time()}
            return recs
        library.update_setting("ui.installs", change, {})

    def unfinished_installs(self) -> dict:
        """Installs that were queued/running when the app closed, or were cancelled or failed."""
        known = library.load()["games"]  # one read for all records
        return {p: r for p, r in self._records().items() if not self.jobs.busy_with(p) and p in known}

    def resume_installs(self) -> None:
        for pkg, r in self.unfinished_installs().items():
            self._submit_install(pkg, r.get("to", "frame"), apk_only=bool(r.get("apk_only")))
        self.toast(tr("Resuming — copied files are skipped"), action=tr("Activity"),
                   on_action=lambda e: self.show_activity(True))

    def forget_installs(self) -> None:
        library.set_setting("ui.installs", {})
        self.refresh_view()

    def _submit_install(self, pkg: str, to: str = "frame", apk_only: bool = False) -> Job | None:
        """apk_only: update only the app and leave the game data on the Frame as it is (discussion #180: OBBs
        changed on the Frame, e.g. mods, would otherwise be replaced by the PC's copies)."""
        if self.jobs.busy_with(pkg):
            return None
        g = library.game(pkg)
        if not g:
            return None  # removed from the library meanwhile
        rift = g.get("kind") == "rift"
        # An explicit install action on a current game is the existing "Reinstall" action.
        force = to == "frame" and C.install_state(g, getattr(self, "frame_info", None)) == "installed"
        where = tr("your Frame") if to == "frame" else tr("this PC")
        self._record(pkg, to=to, state="queued", apk_only=apk_only)

        def run(job: Job):
            rep = job.reporter
            self._record(pkg, to=to, state="running")
            as_is = library.recipe_from_dict(library.game(pkg)["recipe"]).as_is
            rep.stage("Checking the game" if rift or as_is else "Patching the game")
            if rift or to != "frame":
                info = pipeline.build_game(pkg, rep)
                if not info["ok"]:
                    raise RuntimeError(tr("the game failed its checks (see the list above)"))
            rep.check_cancel()
            target = self._target_for(to)
            result = pipeline.install_game(pkg, target, rep, apk_only=apk_only, force=force)
            self._record(pkg, remove=True)  # installed; the launch test below is a separate question
            if to == "frame":  # the install sent the current artwork to the Frame's Steam library
                library.update_game(pkg, lambda e: e.pop("steam_art_stale", None))
            if to == "pc":  # a PC launch test would start the game on the user's desktop — skip it
                rep.stage("Installed")
                return tr("{get} is installed on this PC — start it with Play or from your Steam library").format(
                    get=g.get('title'))
            rep.check_cancel()
            if pipeline.is_overlay_app(library.game(pkg) or {}):  # nothing to see without a game: no launch test
                rep.stage("Installed")
                return tr("{get} is installed on {where}: SteamVR shows it over your games").format(
                    get=g.get('title'), where=where)
            if result.get("launch_test_required") is False or not library.setting("install.launch_test", True):
                rep.stage("Installed")
                return tr("{get} is installed on {where}: put the headset on and launch it from your Steam "
                          "library").format(get=g.get('title'), where=where)
            summary = pipeline.test_game(pkg, target, rep)
            job.summary, job.to, job.log_path = summary, to, summary.get("log_path")
            rep.stage(f"Launch test: {'passed' if summary['verdict'] == 'pass' else summary['verdict']}")
            ok = summary["verdict"] == "pass"
            return (tr("{get} is ready on {where} — put the headset on and start it from your Steam library")
                    .format(get=g.get('title'), where=where)
                    if ok else tr("{get} is installed on {where}, but the launch test needs a look")
                    .format(get=g.get('title'), where=where))
        job_title = tr("Update the app of {title} on Frame").format(title=self._title(pkg)) if apk_only else \
            tr("Install {title} on {value}").format(title=self._title(pkg),
                                                     value='Frame' if to == 'frame' else 'this PC')
        job = self.submit(job_title, run, pkg, "install", to=to)
        job.apk_only = apk_only  # "Resume" after a failure repeats the same kind of update
        return job

    def update_app_only(self, pkg: str) -> None:
        """Game menu "Update app only": the new build without touching the game data on the Frame (asks first)."""
        if self.jobs.busy_with(pkg):
            return
        pick = C.one_choice()
        self.page.show_dialog(C.dialog(
            tr("Update the app only?"), modal=True, size="s",
            content=C.body(tr("FramePort installs the new build of {title} and leaves its game data (OBB files) on "
                              "the Frame as it is, for example data you changed there. If the new version needs "
                              "new game data, use a normal update instead.").format(title=self._title(pkg))),
            on_dismiss=pick(lambda e: None),
            actions=[C.ghost(tr("Cancel"), on_click=pick(lambda e: self.page.pop_dialog())),
                     C.primary(tr("Update app"), on_click=pick(lambda e: (self.page.pop_dialog(),
                                                                         self._submit_install(pkg, apk_only=True))))]))

    def youtube_8k(self, pkg: str) -> None:
        """Game menu "YouTube 8K (experimental)…" (YouTube VR only): the 8K patch and 8K video codec on or off."""
        from .. import youtube8k

        if self.jobs.busy_with(pkg) or not self.target:
            return
        try:
            on = youtube8k.is_on(self.target.frame)
        except Exception:  # an older agent or a dropped connection: offer both
            on = None
        pick = C.one_choice()

        def start(turn_on: bool):
            def run(job: Job):
                return youtube8k.switch(turn_on, self._target_for("frame"), job.reporter)
            self.page.pop_dialog()
            self.submit(tr("Turning 8K on for YouTube VR") if turn_on else tr("Turning 8K off for YouTube VR"), run,
                        pkg, "install", open_panel=True)

        actions = [C.ghost(tr("Cancel"), on_click=pick(lambda e: self.page.pop_dialog()))]
        if on is not True:
            actions.append(C.primary(tr("Turn on 8K"), on_click=pick(lambda e: start(True))))
        if on is not False:
            actions.append(C.primary(tr("Turn off 8K"), on_click=pick(lambda e: start(False))))
        self.page.show_dialog(C.dialog(
            tr("YouTube 8K (experimental)"), modal=True, size="s",
            content=C.body(tr("8K is {state}. Turning it on updates YouTube VR with the 8K patch and replaces "
                              "FramePort's video codec on the Frame with an 8K build that decodes AV1 on the Frame's "
                              "hardware decoder. Every app FramePort installs uses this codec, so the change can "
                              "affect other apps too. Some 8K videos stutter. Turning it off puts back the normal "
                              "setup (up to 4K60). Either way takes a few minutes.").format(
                state=tr("on") if on else tr("off") if on is False else tr("unknown"))),
            on_dismiss=pick(lambda e: None), actions=actions))

    async def update_with_apk(self, pkg: str) -> None:
        """Game menu "Update with a newer APK…" (GitHub #161): pick the new APK; the game keeps its name, art and
        recipe, and its page then offers Update on Frame."""
        if self.jobs.busy_with(pkg):
            return
        paths = await C.pick_files(self.page, dialog_title=tr("Newer APK of {title}").format(title=self._title(pkg)),
                                   extensions=APP_EXTENSIONS)
        if not paths:
            return
        on_frame = self.frame_state == "connected" and \
            C.install_state(library.game(pkg) or {}, self.frame_info) in ("installed", "outdated")

        def run(job: Job):
            job.reporter.stage(tr("Reading the new APK"))
            try:
                res = pipeline.replace_apk(pkg, Path(paths[0]), job.reporter)
            except pipeline.WrongPackage:
                raise RuntimeError(tr("That APK is a different app, not {title}.").format(
                    title=self._title(pkg))) from None
            if res["older"]:
                self.toast(tr("Heads-up: that APK is an older version than the one before."))
            self.open_game(pkg)
            if on_frame:
                return tr("{title}: newer APK added. Press Update on Frame to install it.").format(
                    title=self._title(pkg))
            return tr("{title}: newer APK added").format(title=self._title(pkg))
        self.submit(tr("Newer APK for {title}").format(title=self._title(pkg)), run, pkg, "task")

    async def update_with_version(self, pkg: str) -> None:
        """Game menu "Update with a newer version…" for Linux apps and PC VR games (GitHub #161): pick the new app
        file or folder (how the app was added) / the new game folder; the game keeps its name, art, tags and switches,
        and its page then offers Update on Frame (or on this PC)."""
        from ..analysis import linux as linux_analysis

        if self.jobs.busy_with(pkg):
            return
        g = library.game(pkg) or {}
        rift = g.get("kind") == "rift"
        title = tr("Newer version of {title}").format(title=self._title(pkg))
        if rift or self._linux_folder_app(g):
            path = await C.pick_dir(self.page, dialog_title=title)
            if not path:
                return
        else:
            paths = await C.pick_files(self.page, dialog_title=title)
            if not paths:
                return
            path = paths[0]
            if not linux_analysis.looks_like_linux_app(Path(path)):
                self.toast(tr("{name} isn't a Linux app (AppImage, Linux program or .zip/.tar archive)")
                           .format(name=Path(path).name), error=True)
                return
        on_frame = self.frame_state == "connected" and \
            C.install_state(g, self.frame_info) in ("installed", "outdated")
        on_pc = rift and pkg in self.pc_installs()

        def run(job: Job):
            job.reporter.stage(tr("Reading the new version"))
            res = pipeline.replace_source(pkg, Path(path), job.reporter)
            if res.get("different"):
                self.toast(tr("Heads-up: {name} looks like a different app than {title}.").format(
                    name=res.get("name") or Path(path).name, title=self._title(pkg)))
            if rift and res["entry"].get("exe_confirmed") is False:  # which program starts it? (asked after the job)
                self.exe_queue.append(pkg)
            self.open_game(pkg)
            if on_frame or on_pc:
                return tr("{title}: newer version added. Press Update to install it.").format(
                    title=self._title(pkg))
            return tr("{title}: newer version added").format(title=self._title(pkg))
        self.submit(tr("Newer version for {title}").format(title=self._title(pkg)), run, pkg, "task")

    @staticmethod
    def _linux_folder_app(g: dict) -> bool:
        """A Linux app added from a folder (its newer version is a folder too), not from an AppImage/archive."""
        from ..analysis import linux as linux_analysis

        extra = (g.get("analysis") or {}).get("extra") or {}
        source = Path(extra.get("source") or g.get("game_dir") or "")
        if source.exists():
            return source.is_dir()
        return not extra.get("files") and not source.name.lower().endswith(linux_analysis.ARCHIVES)

    def updatable(self) -> list[tuple[str, str]]:
        """[(package, "frame" | "pc")] installs with an update ready (a newer build or changed patch settings)."""
        out = []
        frame_ok = self.frame_state == "connected"
        pc = self.pc_installs() if any(g.get("kind") == "rift" for g in library.games()) else {}
        for g in library.games():
            pkg = g["package"]
            if self.jobs.busy_with(pkg):
                continue
            if frame_ok and C.install_state(g, self.frame_info) == "outdated":
                out.append((pkg, "frame"))
            if pkg in pc and C.pc_outdated(g, pc[pkg]):
                out.append((pkg, "pc"))
        return out

    def update_all(self) -> None:
        """Queue an update for every install marked "update ready" (one at a time, like any install)."""
        todo = self.updatable()
        if not todo:
            self.toast(tr("Everything is up to date"))
            return
        # one batch per target, so every question (e.g. Oculus games on the Frame) is asked once for all games instead
        # of once per game; games marked "Can't run" are included (the user installed them already)
        groups: dict[str, list[str]] = {}
        for pkg, to in todo:
            groups.setdefault(to, []).append(pkg)
        batches = list(groups.items())

        def next_batch(i: int = 0) -> None:
            if i < len(batches):
                to, pkgs = batches[i]
                self.install_many(pkgs, to, allow_blocked=True, then=lambda: next_batch(i + 1))
            else:
                self.show_activity(True)
        next_batch()

    def install_blocked(self, pkg: str) -> None:
        """Install a game marked "Can't run" after saying why it's marked so."""
        g = library.game(pkg) or {}
        notes = (g.get("recipe") or {}).get("notes") or tr("It's known not to run on the Frame.")

        def go(e):
            self.page.pop_dialog()
            self.install_many([pkg], "frame", allow_blocked=True)
        self.page.show_dialog(C.dialog(
            tr("Install {title} anyway?").format(title=self._title(pkg)),
            ft.Column([C.body(tr("This game is marked \"Can't run\" on the Steam Frame:"), T.TEXT_2),
                               C.body(notes),
                               C.body(tr("Install it anyway to try other patches."),
                                      T.TEXT_2)],
                              tight=True),
            actions=[C.ghost(tr("Cancel"), on_click=lambda e: self.page.pop_dialog()),
                     C.primary(tr("Install anyway"), ft.Icons.WARNING_AMBER_ROUNDED, go)]))

    def test_game(self, pkg: str, to: str = "frame") -> Job:
        title = self._title(pkg)

        def run(job: Job):
            target = self._target_for(to)
            if library.game(pkg):
                summary = pipeline.test_game(pkg, target, job.reporter)
            else:  # installed on the Frame but not in this library
                res, _ = target.launch_test(pkg, job.reporter)
                summary = {"verdict": res.verdict, "milestone": res.milestone, "suggestions": []}
            job.summary, job.to, job.log_path = summary, to, summary.get("log_path")
            line = C.test_line(summary["verdict"], summary.get("milestone"))
            return tr("{title}: {line}").format(title=title, line=line)
        return self.submit(tr("Launch test: {title}").format(title=title), run, pkg, "test", to=to)

    def update_steam_art(self, pkg: str) -> Job:
        """Send the game's current artwork to its Steam entry on the Frame (Steam restarts once)."""
        def run(job: Job):
            pipeline.sync_title(pkg, self._target_for("frame"), job.reporter)  # the art, and a new name if any
            return tr("{title}: Steam artwork updated on the Frame").format(title=self._title(pkg))
        return self.submit(tr("Update Steam art: {title}").format(title=self._title(pkg)), run, pkg, "art")

    # Save backups (discussion #352): views/saves_dialog.py, install/saves.py
    def backup_saves(self, pkg: str) -> Job:
        from .views import saves_dialog

        return saves_dialog.backup_saves(self, pkg)

    def restore_saves(self, pkg: str) -> None:
        from .views import saves_dialog

        saves_dialog.restore_dialog(self, pkg)

    def open_saves_folder(self, pkg: str) -> None:
        from .views import saves_dialog

        saves_dialog.open_folder(pkg)

    def backup_all_saves(self) -> Job | None:
        """Frame page: one job backing up every installed Quest game's saves."""
        from .views import saves_dialog

        pkgs = [d.get("package") for d in (self.frame_info or {}).get("installed", [])
                if d.get("package") and d.get("kind") not in ("pcvr", "linux") and not d.get("overlay")]
        return saves_dialog.backup_all(self, pkgs)

    def move_game(self, pkg: str) -> None:
        """Move to…: pick another drive of the Frame (microSD card, internal storage) for an installed game; the copy
        runs as a Frame job (GitHub #90)."""
        from ..install import drives

        title = self._title(pkg)
        here = C.frame_drive(library.game(pkg) or {"package": pkg}, self.frame_info)
        group = ft.RadioGroup(content=ft.Column([C.meta(tr("Looking for drives…"))], spacing=T.S2))
        go = C.primary(tr("Move"), ft.Icons.DRIVE_FILE_MOVE_ROUNDED, disabled=True)
        found: dict[str, dict] = {}

        def picked(e):
            go.disabled = not group.value
            C.update(go)

        group.on_change = picked

        def fill():
            try:
                listed = self.frame_drives = self._target_for("frame").drives()
            except Exception as exc:  # noqa: BLE001
                group.content.controls = [C.meta(tr("Couldn't list the Frame's drives: {error}")
                                                 .format(error=explain(exc)))]
                C.update(group)
                return
            rows = []
            for d in listed:
                key = drives.INTERNAL if d["internal"] else d["install_dir"]
                current = drives.is_on({"drive": here}, d) if here else d["internal"]
                found[key] = d
                note = tr("it's here now") if current else \
                    (d.get("reason") or "") if not d.get("usable") else drives.free_text(d)
                rows.append(ft.Row([
                    ft.Radio(value=key, active_color=T.ACCENT, disabled=current or not d.get("usable")),
                    ft.Icon(ft.Icons.SD_CARD_ROUNDED if d.get("removable") else ft.Icons.STORAGE_OUTLINED,
                            size=T.px(18), color=T.TEXT_2),
                    ft.Column([C.body(tr("Internal storage") if d["internal"] else d["label"], T.TEXT),
                               C.meta(note)], spacing=T.px(2), expand=True),
                ], spacing=T.S2))
            group.content.controls = rows or [C.meta(tr("Only internal storage"))]
            C.update(group)

        def start(e):
            dest = group.value
            if not dest:
                return
            self.page.pop_dialog()
            label = tr("Internal storage") if dest == drives.INTERNAL else found.get(dest, {}).get("label", dest)

            def run(job: Job):
                self._target_for("frame").move(pkg, dest, job.reporter)
                return tr("{title} moved to {label}").format(title=title, label=label)
            self.submit(tr("Move {title} to {label}").format(title=title, label=label), run, pkg, "tool-frame")

        go.on_click = start
        self.page.show_dialog(C.dialog(
            tr("Move {title} to…").format(title=title),
            ft.Column([C.body(C.HELP["move_game"]), group], spacing=T.S3, tight=True), size="s",
            actions=[C.ghost(tr("Cancel"), on_click=lambda e: self.page.pop_dialog()), go]))
        self.run_bg(fill)

    def build_game(self, pkg: str) -> Job:
        def run(job: Job):
            info = pipeline.build_game(pkg, job.reporter)
            return tr("{title}: ready").format(title=self._title(pkg)) if info["ok"] else \
                tr("{title}: checks failed").format(title=self._title(pkg))
        return self.submit(tr("Prepare {title}").format(title=self._title(pkg)), run, pkg, "build")

    def uninstall(self, pkg: str, to: str = "frame") -> None:
        title = self._title(pkg)
        text = tr("Removes {title}'s game files from the Frame. Its saves and own files stay unless you tick the box "
                  "below. Its Steam entry goes away after Steam's next restart.").format(
            title=title) if to == "frame" else \
            tr("Removes {title} from Steam on this PC (Steam restarts once). "
               "The game folder stays.").format(title=title)

        delete_local, extra = self._delete_local_option(pkg)
        delete_data = backup_first = None
        if to == "frame":  # GitHub #130: what the game stored (saves, mods, downloads) used to survive every uninstall
            delete_data, row = C.checkbox(tr("Also delete its saves and everything it stored on the Frame (mods, "
                                             "downloaded content)"), value=False, active_color=T.ERROR)
            rows = [row]
            if (library.game(pkg) or {}).get("kind") not in ("rift", "linux"):  # discussion #352
                backup_first, backup_row = C.checkbox(tr("Back up its saves to this PC before deleting them"),
                                                      value=True, active_color=T.ACCENT, disabled=True)

                def follow(e):
                    backup_first.disabled = not delete_data.value
                    C.update(backup_first)
                delete_data.on_change = follow
                rows.append(ft.Container(backup_row, padding=ft.Padding(T.S5, 0, 0, 0)))
            rows += [extra] if extra is not None else []
            extra = ft.Column(rows, spacing=T.px(8), tight=True) if len(rows) > 1 else row

        def run(job: Job):
            if delete_data and delete_data.value and backup_first and backup_first.value:
                from ..install import saves

                saves.backup(self._target_for(to).frame, pkg, job.reporter)  # fails = nothing deleted
            self._target_for(to).uninstall(pkg, keep_data=not (delete_data and delete_data.value))
            self._pc_cache = None
            if delete_local and delete_local.value:
                done, freed = pipeline.delete_local_files(pkg)
                job.reporter.log(f"deleted {len(done)} item(s) on this PC, {fmt_size(freed)}")
                self.go("library")
                return tr("Uninstalled {title} and deleted its files on this PC ({size})").format(
                    title=title, size=fmt_size(freed))
            return tr("Uninstalled {title}").format(title=title)
        C.confirm(self.page, tr("Uninstall {title}?").format(title=title), text, tr("Uninstall"),
                  lambda: self.submit(tr("Uninstall {title}").format(title=title), run, pkg, "uninstall"), danger=True,
                  extra=extra)

    def _delete_local_option(self, pkg: str) -> tuple[ft.Checkbox | None, ft.Control | None]:
        """The 'Also delete this game's files on this PC' checkbox (off by default) with the paths it would delete."""
        files = pipeline.local_game_files(pkg)
        if not files:
            return None, None
        size = sum((sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.is_dir() else p.stat().st_size)
                   for p in files)
        box, row = C.checkbox(tr("Also delete this game's files on this PC ({size})").format(size=fmt_size(size)),
                              value=False, active_color=T.ERROR)
        from ..core import winhost

        shown = [winhost.to_windows(p) if winhost.is_wsl() else str(p) for p in files]
        return box, ft.Column([row, *[C.body("• " + s, T.TEXT_3) for s in shown[:4]]], spacing=T.px(4), tight=True)

    def remove_from_library(self, pkg: str) -> None:
        title = self._title(pkg)
        delete_local, extra = self._delete_local_option(pkg)

        def remove():
            if delete_local and delete_local.value:
                _done, freed = pipeline.delete_local_files(pkg)  # (removes the library entry too)
                message = tr("Removed {title} and deleted its files on this PC ({size})").format(
                    title=title, size=fmt_size(freed))
            else:
                library.remove_game(pkg)
                message = tr("Removed {title}").format(title=title)
            self.go("library")
            self.toast(message)
        C.confirm(self.page, tr("Remove {title} from the library?").format(title=title),
                  tr("Removes FramePort's entry. Anything installed on the Frame stays."), tr("Remove"), remove,
                  danger=True, extra=extra)

    def rename_game(self, pkg: str) -> None:
        """Rename…: a new name for the game in the library and in Steam (GitHub feature request: Quest games are
        often named like their APK). The name is kept from then on; the automatic name brings the old behaviour."""
        g = library.game(pkg)
        if not g:
            return
        page = self.page
        current = g.get("title") or pkg
        field = C.field(label=tr("Name"), value=current, autofocus=True, width=T.DIALOG_S,
                        max_length=pipeline.TITLE_MAX)
        done = []

        def save(e=None, value=None):
            if done:  # Enter and the button at once: act once
                return
            done.append(True)
            page.pop_dialog()
            self._apply_rename(pkg, field.value if value is None else value)

        def use(name):
            return lambda e: save(value=name)

        field.on_submit = save
        rows: list[ft.Control] = [field]
        suggestions = pipeline.title_suggestions(g)
        if suggestions:
            rows.append(C.meta(tr("Or use:")))
            rows += [C.ghost(name, ft.Icons.HISTORY_ROUNDED, use(name),
                             tooltip=tr("The store's name") if name == pipeline.store_title(g) else
                             tr("FramePort's own name for it")) for name in suggestions]
        page.show_dialog(C.dialog(tr("Rename {title}").format(title=current),
                                  ft.Column(rows, spacing=T.S2, tight=True),
                                  [C.ghost(tr("Cancel"), on_click=lambda e: page.pop_dialog()),
                                   C.primary(tr("Save"), on_click=save)], size="s"))

    def _apply_rename(self, pkg: str, value: str) -> None:
        """Store the new name, then update the game's Steam entry where it's installed and reachable now (the Frame:
        same shortcut, Steam restarts once; this PC's Steam for PC VR games). A Frame that isn't connected gets it
        with the game page's "Update name on Frame" or the next install."""
        from ..artwork.details import title_matched

        previous = library.game(pkg) or {}
        before = previous.get("title")
        refetch = title_matched(previous)
        try:
            g = pipeline.rename_game(pkg, value, refresh_details=False)
        except ValueError as exc:
            self.toast(str(exc), error=True)
            return
        title = self._title(pkg)
        if g.get("title") == before:
            return
        if refetch:
            self.refresh_details(pkg)
        on_frame = self.frame_state == "connected" and \
            C.install_state(g, self.frame_info) in ("installed", "outdated")
        on_pc = g.get("kind") == "rift" and pkg in self.pc_installs()
        if on_frame:
            self.sync_title(pkg, "frame")
        if on_pc:
            self.sync_title(pkg, "pc")
        self.toast(tr("Renamed to {title}. Steam restarts once to show it.").format(title=title)
                   if on_frame or on_pc else tr("Renamed to {title}").format(title=title))
        self.refresh_view()

    def sync_title(self, pkg: str, to: str = "frame") -> Job:
        """A job that gives the installed game its library name in Steam (pipeline.sync_title)."""
        def run(job: Job):
            pipeline.sync_title(pkg, self._target_for(to), job.reporter)
            return tr("{title}: name updated in Steam").format(title=self._title(pkg))
        return self.submit(tr("Rename in Steam: {title}").format(title=self._title(pkg)), run, pkg, "art", to=to)

    def _target_for(self, to: str):
        if to == "pc":
            from ..targets.pc_revive import PcReviveTarget

            self._pc_cache = None
            return PcReviveTarget()
        if not self.target:
            raise RuntimeError(tr("the Frame isn't connected"))
        return self.target

    def reset_recipe(self, pkg: str) -> None:
        """Back to the suggested recipe, after asking (the user's changes to patches and settings are lost)."""
        g = library.game(pkg) or {}
        installed = (self.frame_state == "connected" and C.install_state(g, self.frame_info) in ("installed",
                                                                                                "outdated")) \
            or (g.get("kind") == "rift" and pkg in self.pc_installs())

        def go():
            pipeline.reset_recipe(pkg)
            self.toast(tr("Recipe reset — update the game on the Frame to use it") if installed
                       else tr("Recipe reset"))
            self.refresh_view()
        C.confirm(self.page, tr("Reset {title}'s recipe?").format(title=self._title(pkg)),
                  tr("Your changes to its patches and game settings are replaced by the suggested recipe."),
                  tr("Reset"), go)

    def pick_recipe(self, pkg: str) -> None:
        """Use another game's catalog recipe for this one (GitHub #508): views/recipe_picker."""
        from .views.recipe_picker import show_recipe_picker

        show_recipe_picker(self, pkg)

    def save_known_good(self, package: str) -> None:
        catalog.save_user_entry(catalog.entry_from_library(library.game(package)))
        self.toast(tr("Saved as a known-good recipe"))

    # ================================================================== sharing / diagnostics
    def open_url(self, url: str) -> None:
        from ..core import winhost

        if winhost.is_wsl() and winhost.open_url(url):  # the desktop client would open a Linux browser in WSL
            return
        try:
            self.page.run_task(ft.UrlLauncher().launch_url, url)
        except Exception:  # noqa: BLE001
            winhost.open_url(url)

    def open_issue(self, links, message: str) -> None:
        """Open a prefilled GitHub issue form (diag.issue.IssueLinks), copy its text to the clipboard and offer a
        plain issue with the same text: some browsers open the form with every field empty (GitHub #167)."""
        try:
            self.page.run_task(ft.Clipboard().set, links.body)
        except Exception:  # noqa: BLE001 - the plain issue still works
            pass
        self.open_url(links.form)

        def plain(e):
            self.page.pop_dialog()
            self.open_url(links.plain)
        self.page.show_dialog(C.dialog(
            tr("GitHub issue opened"),
            ft.Column([
                C.body(message, T.TEXT_2),
                C.body(tr("The issue's text is also on your clipboard. If the form's fields are empty, open a plain "
                          "issue instead: it comes filled in."), T.TEXT_3),
            ], tight=True, spacing=T.S3),
            actions=[C.secondary(tr("Form empty? Open a plain issue"), ft.Icons.OPEN_IN_NEW_ROUNDED, on_click=plain),
                     C.ghost(tr("Done"), on_click=lambda e: self.page.pop_dialog())]))

    def _diag_target(self, pkg: str | None):
        g = library.game(pkg) if pkg else None
        if g and g.get("kind") == "rift" and pkg in self.pc_installs() and \
                C.install_state(g, self.frame_info) not in ("installed", "outdated"):
            return self._target_for("pc")
        return self.target if self.frame_state == "connected" else None

    def collect_logs(self, pkg: str | None = None, report: str | None = None) -> None:
        """Diagnostics zip (redacted) → shown in the file manager; report (a description, may be "") also opens a
        prefilled GitHub problem report to attach it to."""
        from ..core import winhost

        target, info = self._diag_target(pkg), self.frame_info

        def run(job: Job):
            path = pipeline.collect_diagnostics([pkg] if pkg else None, target, job.reporter)
            winhost.open_folder(path, select=True)
            if report is not None:
                self.open_issue(pipeline.problem_report_links(pkg, report, path,
                                                              info if target is self.target else None),
                                tr("Drag {name} into the GitHub issue that opened, then submit it.").format(
                                    name=path.name))
                return tr("Saved {name} — drag it into the GitHub issue that opened").format(name=path.name)
            return tr("Saved {name} (in {parent})").format(name=path.name, parent=path.parent)
        job_title = tr("Collect logs: {title}").format(title=self._title(pkg)) if pkg else tr("Collect FramePort logs")
        self.submit(job_title, run, pkg, "diag")

    def report_problem_dialog(self, pkg: str | None = None) -> None:
        text = C.field(label=tr("What happens? (optional)"), multiline=True,
                       min_lines=3, max_lines=8, expand=True)

        def go(e):
            self.page.pop_dialog()
            self.collect_logs(pkg, text.value or "")
        self.page.show_dialog(C.dialog(
            tr("Report a problem · {title}").format(title=self._title(pkg)) if pkg else tr("Report a problem"),
            ft.Column([
                C.body(tr("FramePort saves a diagnostics zip (no game files or personal data) and opens a GitHub "
                       "issue. Drag the zip into it and submit."),
                       T.TEXT_2),
                ft.Row([text, C.help_icon("diag_bundle")]),
            ], tight=True, spacing=T.S3),
            actions=[C.ghost(tr("Cancel"), on_click=lambda e: self.page.pop_dialog()),
                     C.primary(tr("Collect and open GitHub"), ft.Icons.OPEN_IN_NEW_ROUNDED, on_click=go)]))

    def share_config_dialog(self, pkg: str, preset: str | None = None) -> None:
        g = library.game(pkg) or {}
        last = g.get("last_test") or {}
        status = ft.RadioGroup(ft.Row([ft.Radio(value="works", label=tr("Works")),
                                       ft.Radio(value="issues", label=tr("Works with issues"))]),
                                value=preset or ("issues" if g.get("recipe", {}).get("status") == "issues"
                                                 else "works"))
        notes = C.field(label=tr("Notes (what you checked, known issues)"), multiline=True, min_lines=2,
                        max_lines=6, width=T.DIALOG_M)
        played, played_row = C.checkbox(tr("I played it in the headset with this recipe"), value=False)
        send = C.primary(tr("Open GitHub issue"), ft.Icons.OPEN_IN_NEW_ROUNDED, on_click=None)

        def sync(e=None):
            send.disabled = not played.value
            C.update(send)
        played.on_change = sync
        sync()

        def go(e):
            self.page.pop_dialog()
            info = self.frame_info if self.frame_state == "connected" else None

            def work():
                links = pipeline.share_working_config_links(pkg, status.value or "works", notes.value or "", info)
                self.open_issue(links, tr("Saved as known-good. Check the GitHub issue that opened and submit it."))
                library.set_fields(pkg, shared_config=time.time())  # opened: the game page stops asking
            self.run_bg(work)
        send.on_click = go
        self.page.show_dialog(C.dialog(
            tr("Share working recipe · {title}").format(title=self._title(pkg)),
            ft.Column([
                C.body(tr("Opens a GitHub issue with this recipe so others get it too. No game files or personal "
                       "data are sent."), T.TEXT_2),
                *([C.body(C.test_line(last.get("verdict"), last.get("milestone")), T.TEXT_3)] if last else []),
                ft.Row([status, C.help_icon("share_config")]), notes, played_row,
                C.body(tr("Launch tests can't check the picture or controls — only you can."),
                       T.TEXT_3),
            ], tight=True, spacing=T.S3),
            actions=[C.ghost(tr("Cancel"), on_click=lambda e: self.page.pop_dialog()), send]))

    @staticmethod
    def has_game_settings(g: dict | None) -> bool:
        """Quest games built with FramePort's adapter have game settings; PC VR games and 2D Android apps don't."""
        if not g:
            return True  # installed on the Frame but not in this library: a Quest game
        if g.get("kind") in ("rift", "linux") or not g.get("analysis"):
            return g.get("kind") not in ("rift", "linux")
        return library.analysis_from_dict(g["analysis"]).vr_kind != "none"

    def settings_dialog(self, package: str) -> None:
        from .views.adapter_dialog import show_adapter_dialog

        show_adapter_dialog(self, package)

    # ================================================================== library
    async def pick_folder(self, e=None):
        path = await C.pick_dir(self.page, dialog_title=tr("Folder with games (APKs or PC VR games)"))
        if path:
            self.scan(path)

    async def pick_game_folder(self, e=None):
        path = await C.pick_dir(self.page, dialog_title=tr("One PC game folder"))
        if path:
            self.scan(path, single=True)

    async def pick_apk(self, e=None):
        for path in await C.pick_files(self.page, multiple=True, extensions=APP_EXTENSIONS):
            self.scan(path)

    async def pick_windows_exe(self, e=None):
        for path in await C.pick_files(self.page, dialog_title=tr("A Windows program (.exe)"), multiple=True,
                                       extensions=["exe"]):
            self.add_windows_exe(path)

    def add_windows_exe(self, path: str) -> Job:
        """One Windows program: run by Proton on the Frame (flat unless it has VR), like "Add one game folder…"."""
        def run(job: Job):
            job.reporter.stage(tr("Looking at the program"))
            g = pipeline.add_windows_exe(path, job.reporter)
            try:
                from ..artwork import thumbs

                thumbs.prewarm(g["package"])
            except Exception:  # noqa: BLE001 - artwork is optional
                pass
            library.set_setting("ui.welcome_done", True)
            self.open_game(g["package"])
            return tr("Added {title}").format(title=g.get("title"))
        return self.submit(tr("Add {name}").format(name=Path(path).name), run, None, "task")

    def pick_link(self, e=None) -> None:
        from .views.link_dialog import show_paste_dialog

        show_paste_dialog(self)

    def open_install_link(self, text: str, from_web: bool = False) -> None:
        """A framedrop:// / frameport:// link (from a web page's button) or a pasted one: ask, download, install."""
        from .views.link_dialog import open_link

        if from_web and not self.page.web:
            try:
                self.page.run_task(self.page.window.to_front)
            except Exception:  # noqa: BLE001
                pass
        open_link(self, text, pasted=not from_web)

    def add_dropped(self, paths: list[str]) -> None:
        """Files dropped on the Library: APKs, Linux builds, Windows programs, folders, FrameDrop manifests."""
        from . import dropped

        for kind, path in dropped.route(paths):
            if kind == "apk":
                self.scan(path)
            elif kind == "linux":
                self.add_linux(path)
            elif kind == "exe":
                self.add_windows_exe(path)
            elif kind == "manifest":
                self.open_install_link(path)
            elif kind == "folder":
                self.scan(path)
            else:
                self.toast(tr("Can't add {name} — drop an APK or app bundle, a Linux app, a Windows program "
                              "(.exe) or a folder").format(name=Path(path).name), error=True)

    async def pick_linux_app(self, e=None):
        """An AppImage or an archive (.zip/.tar.*) with an arm64 Linux app. Any file can be picked: AppImages often
        have no extension."""
        from ..analysis import linux

        title = tr("A Linux app (AppImage, .zip or .tar.gz)")
        for path in await C.pick_files(self.page, dialog_title=title, multiple=True):
            if linux.looks_like_linux_app(Path(path)):
                self.add_linux(path)
            else:
                self.toast(tr("{name} isn't a Linux app (AppImage, Linux program or .zip/.tar archive)")
                           .format(name=Path(path).name), error=True)

    async def pick_linux_folder(self, e=None):
        path = await C.pick_dir(self.page, dialog_title=tr("Folder with a Linux app"))
        if path:
            self.add_linux(path)

    def add_linux(self, path: str) -> Job:
        """Add a Linux app (GitHub #31; arm64, or x86_64 through FEX) in the background, then open its page."""
        name = Path(path).name

        def run(job: Job):
            job.reporter.stage(tr("Looking at the app"))
            g = pipeline.add_linux_app(path, job.reporter)  # ValueError (not a Linux program): the job fails with it
            pkg = g["package"]
            try:
                from ..artwork import thumbs

                thumbs.prewarm(pkg)  # the card's thumbnail of the placeholder cover
            except Exception:  # noqa: BLE001 - artwork is optional
                pass
            library.set_setting("ui.welcome_done", True)
            self.open_game(pkg)
            extra = (g.get("analysis") or {}).get("extra") or {}
            if len(extra.get("candidates") or []) > 1 and not extra.get("files"):  # (the page has "Change…")
                return tr("Added {title} — it starts {exe}. Wrong program? Change it on its page.").format(
                    title=g.get("title"), exe=g.get("exe", "").rsplit("/", 1)[-1])
            return tr("Added {title}").format(title=g.get("title"))
        return self.submit(tr("Add {name}").format(name=name), run, None, "task")

    def scan_roots(self) -> list[str]:
        """Folders "Rescan folders" scans (core/folders.py; Settings → Library folders lists and edits them)."""
        from ..core import folders

        return folders.rescan_roots()

    def rescan(self, e=None) -> None:
        """Scan the library's folders again for games added since (unchanged games aren't analyzed again) and for games
        whose files moved there (their entries are pointed at the new place)."""
        roots = self.scan_roots()
        if not roots:
            self.toast(tr("No folders to rescan yet — add games with Scan a folder…"))
            return
        for r in roots:
            self.scan(r, only_new=True)
        self.toast(tr_n("Rescanning {n} folder for new and moved games",
                        "Rescanning {n} folders for new and moved games", len(roots)))

    def scan(self, path: str, single: bool = False, only_new: bool = False) -> Job:
        last = {"t": 0.0}
        if not single and Path(path).is_dir():  # remembered for "Rescan folders" (Settings → Library folders)
            from ..core import folders

            folders.remember(path)

        def added_one(entry: dict):
            from ..artwork import thumbs

            try:
                thumbs.prewarm(entry["package"])
            except Exception:  # noqa: BLE001
                pass
            if entry.get("kind") == "rift" and entry.get("exe_confirmed") is False:
                self.exe_queue.append(entry["package"])
            if self.route[0] == "library" and time.time() - last["t"] > 1.0:  # stream new cards in
                last["t"] = time.time()
                self.refresh_view()

        def run(job: Job):
            rep = job.reporter
            rep.stage(tr("Looking for games"))
            report = pipeline.ScanReport()
            added = pipeline.add_path(Path(path), rep, on_added=added_one, force_rift=single, art=True,
                                      only_new=only_new, report=report)
            if self.route[0] == "welcome" and added:
                library.set_setting("ui.welcome_done", True)
                self.route = ("library",)
            n = len(added)
            if report.handled():
                self.refresh_view()  # moved games: their pages show the new place
            if only_new:
                text = tr_n("{n} new game in {name}", "{n} new games in {name}", n,
                            name=Path(path).name) if added else \
                    tr("No new games in {name}").format(name=Path(path).name)
            else:
                text = tr_n("Added {n} game", "Added {n} games", n) if added else \
                    (tr("No new games in that folder") if report.handled() else tr("No games found in that folder"))
            if report.other_version:
                self.offer_newer_versions(report.other_version)
            return " · ".join([text] + scan_report_lines(report))
        return self.submit(tr("Scan {name}").format(name=Path(path).name), run, None, "scan")

    def offer_newer_versions(self, items: list[dict]) -> None:
        """A rescan found another version of games whose own files are gone (pipeline.ScanReport.other_version): ask
        whether to switch to it, like "Update with a newer APK…" from the game's page (GitHub #427)."""
        items = [i for i in items if library.game(i["package"])]
        if not items:
            return
        rows = ft.Column(spacing=T.S3, tight=True)

        def use(chosen: list[dict]):
            def handler(e):
                self.page.pop_dialog()
                for item in chosen:
                    self._use_found_version(item)
            return handler

        for item in items:
            rows.controls.append(ft.Row([
                ft.Column([ft.Text(item["title"], weight=ft.FontWeight.W_600, color=T.TEXT),
                           ft.Text(tr("Found: {path}").format(path=item["path"]), size=T.px(12), color=T.TEXT_2,
                                   selectable=True)],
                          spacing=T.S1, expand=True, tight=True),
                C.secondary(tr("Use this version"), on_click=use([item]))], spacing=T.S3))
        intro = ft.Text(tr("The files these games used are gone, and the folder now has another version. Switch to "
                           "it? The name, artwork, tags and your settings stay; then press Update on Frame."),
                        color=T.TEXT_2)
        actions = [C.ghost(tr("Not now"), on_click=lambda e: self.page.pop_dialog())]
        if len(items) > 1:
            actions.append(C.primary(tr("Use all"), on_click=use(items)))
        self.page.show_dialog(C.dialog(tr_n("Another version of {n} game found", "Other versions of {n} games found",
                                            len(items)),
                                       ft.Column([intro, rows], spacing=T.S4, tight=True,
                                                 scroll=ft.ScrollMode.AUTO if len(items) > 4 else None),
                                       actions))

    def _use_found_version(self, item: dict) -> None:
        pkg = item["package"]
        if self.jobs.busy_with(pkg):
            return
        on_frame = self.frame_state == "connected" and \
            C.install_state(library.game(pkg) or {}, self.frame_info) in ("installed", "outdated")

        def run(job: Job):
            job.reporter.stage(tr("Reading the new version"))
            pipeline.replace_source(pkg, Path(item["path"]), job.reporter)
            self.refresh_view()
            if on_frame:
                return tr("{title}: newer version added. Press Update to install it.").format(title=self._title(pkg))
            return tr("{title}: newer version added").format(title=self._title(pkg))
        self.submit(tr("Newer version for {title}").format(title=self._title(pkg)), run, pkg, "task")

    # ------------------------------------------------------------------ executable choice / artwork
    def next_exe_choice(self) -> None:
        from .views.exe_dialog import show_exe_dialog

        while self.exe_queue:
            pkg = self.exe_queue.pop(0)
            g = library.game(pkg)
            if g and g.get("exe_confirmed") is False:
                show_exe_dialog(self, pkg, remaining=len(self.exe_queue), on_done=self.next_exe_choice)
                return

    def reanalyze(self, pkg: str) -> None:
        def run(job: Job):
            pipeline.reanalyze(pkg, job.reporter)
            return tr("{title}: analyzed again").format(title=self._title(pkg))
        self.submit(tr("Analyze {title} again").format(title=self._title(pkg)), run, pkg, "task")

    def _refresh_catalog(self, force: bool = False) -> int:
        """New/changed confirmed configs from the repo's main branch; games following the catalog get them (their
        page then offers Update on Frame). Quiet unless something changed or `force` (Settings → Check now)."""
        from ..recommend import catalog

        n = catalog.refresh_remote(force=force)
        if n:
            library.load()  # re-derives recipes whose catalog entry changed
            self.refresh_view()
            self.toast(tr_n("{n} game recipe was updated", "{n} game recipes were updated", n))
        elif force:
            self.toast(tr("Game recipes are up to date"))
        return n

    def _update_from_link(self, pkgs: list[str]) -> None:
        """Ask the install links of these games for a newer version now (the game menu's "Check for updates")."""
        from .views.link_dialog import update_from_link

        update_from_link(self, pkgs)

    def _check_link_updates(self, force: bool = False) -> list[str]:
        """Games installed from an install link whose manifest names a newer version now (pipeline.
        check_link_updates; at most every 6 h): the Library bar and the game page offer the update."""
        before = {g["package"] for g in library.games() if g.get("link_update")}
        found = pipeline.check_link_updates(force=force)
        new = [p for p in found if p not in before]
        if set(found) != before:
            self.refresh_view()
        from .views.link_dialog import update_from_link

        # the toast's own button: without one it said an update exists but offered no way to get it
        update = lambda pkgs: (lambda e: update_from_link(self, pkgs))  # noqa: E731
        if new:
            self.toast(tr_n("An update is available for {name}", "Updates are available for {n} games",
                            len(new), name=self._title(new[0])), action=tr("Update"), on_action=update(new))
        elif force:  # Settings → Check now
            if not found:
                self.toast(tr("Games from install links are up to date"))
            else:
                self.toast(tr_n("{n} update is waiting in the Library", "{n} updates are waiting in the Library",
                                len(found)), action=tr("Update"), on_action=update(found))
        if force and self.route[0] == "settings":
            self.render()  # the "last checked" line
        return found

    def frame_power(self, action: str, force: bool = False) -> None:
        """Sleep / restart / shut down the Frame (agent `power`, run a few seconds later so the answer arrives)."""
        heading = {"sleep": tr("Put the Frame to sleep?"), "restart": tr("Restart the Frame?"),
                   "shutdown": tr("Shut down the Frame?")}[action]
        text = {"sleep": tr("The Frame goes to sleep in a few seconds. Wake it with its power button."),
                "restart": tr("The Frame restarts in a few seconds. FramePort reconnects when it's back."),
                "shutdown": tr("The Frame turns off in a few seconds. Turn it on again with its power button.")}[action]
        if force:
            heading, text = tr("A game is running on the Frame"), tr("It will be closed without saving. Continue?")
        label = {"sleep": tr("Sleep"), "restart": tr("Restart"), "shutdown": tr("Shut down")}[action]

        def go():
            def work():
                target = self.target
                if not target:
                    self.toast(tr("The Frame isn't connected"), error=True)
                    return
                try:
                    target.frame.agent("power", action=action, force=force, timeout=30)
                except AgentFailed as exc:
                    if "game is running" in str(exc) and not force:
                        self.page.run_thread(lambda: self.frame_power(action, force=True))
                        return
                    raise
                done = {"sleep": tr("The Frame goes to sleep now."), "restart": tr("The Frame is restarting."),
                        "shutdown": tr("The Frame is shutting down.")}[action]
                self.toast(done)
            self.run_bg(work)
        C.confirm(self.page, heading, text, label, go, danger=action != "sleep" or force)

    def type_on_frame(self) -> None:
        self.go("keyboard")

    def choose_exe(self, pkg: str) -> None:
        from .views.exe_dialog import show_exe_dialog

        show_exe_dialog(self, pkg)

    def refresh_details(self, pkg: str) -> Job:
        def run(job: Job):
            d = pipeline.fetch_details(pkg, job.reporter)
            n = len(d.get("screenshots") or [])
            sources = ', '.join(d.get('sources') or []) or tr("nowhere")
            return tr("{title}: details from {value}").format(title=self._title(pkg), value=sources) + \
                (tr(", {n} screenshots").format(n=n) if n else "")
        return self.submit(tr("Store details: {title}").format(title=self._title(pkg)), run, pkg, "art")

    def find_artwork(self, pkg: str) -> None:
        from .views.art_dialog import show_art_dialog

        show_art_dialog(self, pkg)

    def custom_artwork(self, pkg: str) -> None:
        from .views.art_dialog import show_custom_art_dialog

        show_custom_art_dialog(self, pkg)

    # ================================================================== Frame
    def _startup(self):
        from ..frame.connection import parse_target, saved_targets

        self.run_bg(self._analysis_refresh)
        self._art_backfill()
        saved = saved_targets()
        if saved:
            self.connect(saved[0], quiet=True)
            return
        from ..frame.discovery import browse

        for f in browse(4, scan=False):
            self.connect(parse_target(f"{f.user}@{f.host}"), quiet=True)
            break

    def _analysis_refresh(self) -> None:
        """Games analysed by an older FramePort lack fields newer fixes depend on (GitHub #104): their APKs are read
        again once, in the background. Not a job: ~8 s per large APK, and the queue would hold the user's installs
        for minutes (a build of such a game analyses it first itself). Recipes the user didn't edit then follow."""
        if pipeline.refresh_data_files():
            self.refresh_view()
        if not pipeline.outdated_analyses():
            return
        n = pipeline.refresh_analyses()
        if n:
            self.refresh_view()
            self.toast(tr_n("{n} game was analyzed again for new patches",
                            "{n} games were analyzed again for new patches", n))

    def _art_backfill(self) -> None:
        """Rift games added before automatic artwork (or while offline): fetch it once in the background."""
        from ..artwork import sources

        games = library.games()
        art = [g["package"] for g in games
               if g.get("kind") == "rift" and not g.get("art_source") and not sources.has_art(g["package"])]
        info = [g["package"] for g in games if "details" not in g]
        if not art and not info:
            return

        def run(job: Job):
            n = len(art) + len(info)
            for i, pkg in enumerate(art):
                job.reporter.check_cancel()
                job.reporter.progress(i / n, self._title(pkg))
                pipeline.fetch_art(pkg, job.reporter)
            for i, pkg in enumerate(info, len(art)):
                job.reporter.check_cancel()
                job.reporter.progress(i / n, self._title(pkg))
                pipeline.fetch_details(pkg, job.reporter)
            return tr_n("Store details for {n} game", "Store details for {n} games", n)
        self.submit(tr("Find artwork and store details"), run, kind="art")

    def _poll(self):
        """Keep the connection card honest: refresh when connected, retry quietly when offline."""
        from ..frame.connection import saved_targets

        while True:
            time.sleep(10 if self.jobs.paused else POLL_SECONDS)
            if self.jobs.paused == "frame":
                self.retry_frame(quiet=True)
                continue
            if self.jobs.current() or self.jobs.paused == "battery":
                self._battery_check(fetch=True)  # the job is using the connection: only ask for the battery
                continue
            try:
                if self.frame_state == "connected":
                    self.refresh_frame(quiet=True, background=False)
                    self._battery_check(fetch=False)
                    if self.frame_state == "connected" and self.monitor_hub.state == "error":
                        self.monitor_hub.reconnect()  # the monitor stream failed to start: try again
                elif self.frame_state == "offline" and saved_targets():
                    self.connect(saved_targets()[0], quiet=True)
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def _start_auto_pair(self) -> None:
        """Frames in Developer Mode pair themselves (frame/autopair.py): while nothing is connected, one that lets
        FramePort in is connected, one that doesn't is offered FramePort's key through Valve's pairing (approve in
        the headset after opening Settings → Developer → Pair new host). Never in an isolated data dir (tests,
        screenshots: they'd connect to a real Frame on the network) or with FRAMEPORT_NO_AUTO_PAIR."""
        from ..frame import autopair, devkit, pairing

        self.auto_pair_status = ""
        if os.environ.get("FRAMEPORT_HOME") or os.environ.get("FRAMEPORT_NO_AUTO_PAIR"):
            return

        def active() -> bool:
            return (self.frame_state in ("none", "offline") and bool(library.setting("frame.auto_pair", True))
                    and not pairing.asking(self.pairing))

        def ready(target) -> None:
            self.auto_pair_status = ""
            if self.frame_state != "connected":
                self.connect(target)

        def status(kind: str, detail: str) -> None:
            text = (tr("{frame} is in Developer Mode — on it, open Settings → Developer → Pair new host and "
                       "approve FramePort.").format(frame=detail) if kind == "waiting"
                    else explain(RuntimeError(detail)))
            if text != self.auto_pair_status:
                self.auto_pair_status = text
                if self.route[0] == "frame":
                    self.refresh_view()

        self.auto_pairer = autopair.AutoPairer(autopair.find_devkits, autopair.try_login, devkit.register, ready,
                                               active, status).start()

    def _check_frame_restart(self, info: dict | None) -> None:
        """The Frame restarted without shutting down (a crash, a GPU reset) soon after a FramePort game started: say
        so, with Report a problem (Reddit 2026-10-03: "Resident Evil 4 crashes the Frame after the opening cutscene").
        Uses the last boot seen (kept in settings, so a crash while FramePort was closed counts too)."""
        from . import restart

        boot = (info or {}).get("boot") or {}
        if not boot.get("boot_id"):
            return
        seen = library.setting("frame.boot_id")
        if seen == boot["boot_id"]:
            return
        library.set_setting("frame.boot_id", boot["boot_id"])
        lost = restart.power_loss_game(boot, seen)
        if lost is not None:  # the power chip reports a sudden power loss: not the game's fault (GitHub #598)
            applog.log.info("Frame lost power while %s was running: %s", lost["package"], boot)
            self.toast(tr("Your Frame lost power and restarted while {title} was running (its power chip reported a "
                          "sudden power loss). The game didn't cause it.").format(
                title=lost.get("title") or lost["package"]))
            return
        game = restart.crashed_game(boot, seen)
        if game is None:
            return
        applog.log.info("Frame restarted unexpectedly after %s was started: %s", game["package"], boot)
        library.upsert_game(game["package"], frame_restart=boot.get("boot_time")) if library.game(game["package"]) \
            else None
        pkg = game["package"]
        self.toast(tr("Your Frame restarted while {title} was running. If the game caused it, please report "
                      "it.").format(title=game.get("title") or pkg), error=True,
                   action=tr("Report a problem…"), on_action=lambda e: self.report_problem_dialog(pkg))

    def _sync_save_snapshots(self) -> None:
        """Connection/poll hook: disk and SSH work stay off rendering paths."""
        if getattr(self, "_save_snapshots_busy", False) or self.target is None:
            return
        target = self.target
        self._save_snapshots_busy = True

        def work():
            from ..install import saves

            try:
                saves.sync_snapshots(target.frame)
                self._save_snapshots_error = None
            except Exception as exc:  # noqa: BLE001 - retry on the next connection poll
                applog.log.exception("syncing automatic save backups failed")
                if isinstance(exc, saves.SavesError) and str(exc) != getattr(self, "_save_snapshots_error", None):
                    self._save_snapshots_error = str(exc)
                    self.toast(tr("Couldn't sync save backups: {error}").format(error=str(exc)), error=True)
            finally:
                self._save_snapshots_busy = False
        self.run_bg(work)

    def _check_sessions(self, info: dict | None) -> None:
        """A FramePort game's play session ended since FramePort last looked (agent v70 `last_play`): fetch and triage
        its log on a background thread (pipeline.triage_session); the game page shows the result ("Last session")."""
        if getattr(self, "_sessions_busy", False):
            return
        try:
            due = pipeline.sessions_due((info or {}).get("installed") or [])
        except Exception:  # noqa: BLE001 (never fail the connection refresh over it)
            applog.log.exception("checking for finished play sessions failed")
            return
        if not due or self.target is None:
            return
        self._sessions_busy, target = True, self.target

        def work():
            found = []  # games whose session has something to try: one pop-up for all of them (a burst at the
            # first connection used to show one per game, and the Library flickered under them)
            try:
                for pkg, lp, fetch in due:
                    if not fetch:
                        pipeline.mark_session_checked(pkg, lp["end"])
                        continue
                    try:
                        summary = pipeline.triage_session(pkg, target)
                    except Exception as exc:  # noqa: BLE001 (an older agent, the connection dropped: look next time)
                        applog.log.warning("session triage of %s failed: %s", pkg, exc)
                        if isinstance(exc, AgentFailed):  # the agent answered: asking again won't help
                            pipeline.mark_session_checked(pkg, lp["end"])
                        continue
                    if self._session_triaged(pkg, summary):
                        found.append(pkg)
            finally:
                self._sessions_busy = False
            self._announce_sessions(found)
        threading.Thread(target=work, daemon=True).start()

    def _session_triaged(self, pkg: str, summary: dict) -> bool:
        """True when the session has something to try (shown on the game's page; _announce_sessions tells the user)."""
        from ..validate.session import shown_findings

        if not summary or not shown_findings(summary):
            return False
        if self.route[:2] == ("game", pkg):
            self.refresh_view()
        return True

    def _announce_sessions(self, packages: list[str]) -> None:
        """One pop-up for the play sessions that have something to try (not for the game page already shown)."""
        packages = [p for p in packages if self.route[:2] != ("game", p)]
        if len(packages) == 1:
            pkg = packages[0]
            self.toast(tr("FramePort looked at your last session of {title} and has something to try.")
                       .format(title=self._title(pkg)), action=tr("Open game"),
                       on_action=lambda e: self.open_game(pkg))
        elif packages:
            self.toast(tr_n("FramePort looked at your last session of {n} game and has something to try.",
                            "FramePort looked at the last sessions of {n} games and has something to try on their "
                            "pages.", len(packages)), action=tr("Open {title}").format(title=self._title(packages[0])),
                       on_action=lambda e: self.open_game(packages[0]))

    def apply_session_fix(self, pkg: str, suggestions: list[str], finding: str | None = None) -> None:
        """A fix from the game page's "Last session": FrameBridge settings are written on the Frame at once (no
        rebuild); anything else goes into the recipe and the game is rebuilt and reinstalled."""
        g = library.game(pkg) or {}

        def mark():
            def fn(entry):
                ls = entry.get("last_session")
                if isinstance(ls, dict):
                    ls.setdefault("applied", []).extend(x for x in suggestions if x not in ls.get("applied", []))
                    if finding:
                        ls.setdefault("answered", []).append(finding)
            library.update_game(pkg, fn)
        on_frame = self.target is not None and C.install_state(g, self.frame_info) in ("installed", "outdated")
        if pipeline.adapter_only(suggestions) and on_frame:
            target = self.target

            def work():
                pipeline.apply_suggestions_live(pkg, suggestions, target)
                mark()
                self.toast(tr("Done. It's used the next time you start {title}.").format(title=self._title(pkg)))
                self.refresh_view()
            self.run_bg(work)
            return
        pipeline.apply_suggestions(pkg, suggestions)
        mark()
        if self.frame_state == "connected":
            self.install(pkg, "frame")
        else:
            self.toast(tr("Added to the game's patches. Install it on your Frame to use it."))
            self.refresh_view()

    def answer_session_question(self, pkg: str, finding: str) -> None:
        """No to a "Last session" question: don't ask it again for this session."""
        library.update_game(pkg, lambda g: isinstance(g.get("last_session"), dict) and
                            g["last_session"].setdefault("answered", []).append(finding))
        self.refresh_view()

    def dismiss_session(self, pkg: str) -> None:
        library.update_game(pkg, lambda g: isinstance(g.get("last_session"), dict) and
                            g["last_session"].__setitem__("dismissed", True))
        self.refresh_view()

    def _battery_check(self, fetch: bool) -> None:
        """Battery level for the sidebar, and the queue on battery power: warn once, pause before the Frame would
        switch itself off mid-upload, continue when it charges (ui/battery.py)."""
        from . import battery

        target = self.target
        if self.frame_state != "connected" or target is None:
            return
        b = (self.frame_info or {}).get("battery")
        if fetch:
            try:
                b = target.frame.agent("battery", timeout=20, ensure=False).get("battery")
            except Exception:  # noqa: BLE001 - losing the Frame is the job's business; an old agent has no reading
                frame = getattr(target, "frame", None)
                if self.jobs.paused == "battery" and not (frame is not None and frame.alive()):
                    self.jobs.pause("frame")  # it switched off after all: reconnect and continue when it's back
                return
            if self.frame_info is not None:
                self.frame_info["battery"] = b
        act = battery.advice(b, self.jobs.has_frame_work(), self.jobs.paused, getattr(self, "_battery_warned", False))
        if act in ("warn", "pause"):
            self._battery_warned = True
            if act == "pause":
                self.jobs.pause("battery")
            applog.log.info("Frame battery %s: %s", act, b)
            self.toast(battery.message(act, b), error=True)
        elif act == "resume":
            had_work = self.jobs.has_frame_work()
            self.jobs.resume()
            applog.log.info("Frame battery: continuing (%s)", b)
            if had_work:
                self.toast(battery.message("resume", b or {}))
        if not battery.low(b):
            self._battery_warned = False  # warn again the next time it runs low
        self._refresh_sidebar()

    def retry_frame(self, quiet: bool = False) -> bool:
        """The queue waits for the Frame: reconnect, and continue the queue if it answers."""
        target = self.target
        if target is None:
            return False
        try:
            target.connect()
            info = target.describe()
        except Exception as exc:  # noqa: BLE001 - still away
            if not quiet:
                self.toast(explain(exc), error=True)
            return False
        self.frame_info, self.frame_state = info, "connected"
        self._check_frame_restart(info)
        self._sync_save_snapshots()
        self._awake_at = 0.0  # the lock went away with the old connection's Frame session: take it again
        self.jobs.resume()
        self.toast(tr("Your Frame is back — continuing"))
        self.refresh_view()
        return True

    def _backfill_covers(self) -> None:
        """Games without store art (2D Android apps) get a cover with their name and icon (once; cached)."""
        from ..artwork import steam

        made = 0
        for g in library.games():
            if g.get("kind") == "rift":
                continue
            try:
                had = (steam.fetch.artwork_dir(g["package"]) / "cover.jpg").exists()
                made += bool(steam.ensure_cover(g["package"])) and not had
            except Exception:  # noqa: BLE001 - artwork is optional
                applog.log.info("cover for %s failed", g.get("package"), exc_info=True)
        if made:
            self.refresh_view()

    def _keep_frame_awake(self) -> None:
        """Hold a wake lock on the Frame while jobs that use it run or wait (renewed every 30 min; it expires on its
        own after an hour if FramePort goes away), release it when they're done."""
        want = self.jobs.has_frame_work() and self.target is not None and self.frame_state == "connected" \
            and self.jobs.paused != "frame"  # paused for the battery: stay awake to see it charging
        now = time.time()
        held = getattr(self, "_awake_at", 0.0)
        if want == bool(held) and (not want or now - held < 1800) or getattr(self, "_awake_busy", False):
            return
        self._awake_busy = True
        target = self.target

        def work():
            try:
                r = target.frame.agent("keep_awake", on=want, minutes=60)
                self._awake_at = time.time() if want and r.get("awake") else 0.0
                applog.log.info("Frame wake lock: %s", r)
            except Exception as exc:  # noqa: BLE001 - only a convenience
                applog.log.info("Frame wake lock failed: %s", exc)
                self._awake_at = 0.0 if not want else time.time()  # don't retry on every event
            finally:
                self._awake_busy = False
        threading.Thread(target=work, daemon=True).start()

    def connect(self, target, password=None, quiet=False, devkit=False):
        """devkit: the Frame was found in Developer Mode; if FramePort's keys aren't on it yet, pair through Valve's
        devkit service (approve in the headset) instead of failing."""
        from ..frame.connection import save_target
        from ..targets.frame_lepton import FrameLeptonTarget

        self.frame_state = "connecting"
        self._refresh_sidebar()

        def work():
            try:
                try:
                    t = FrameLeptonTarget(target, password).connect()
                except ConnectionError as exc:
                    if not devkit or "authentication failed" not in str(exc).lower():
                        raise
                    from ..frame import devkit as dk

                    self.toast(tr("On the Frame, open Settings → Developer → Pair new host and approve "
                                  "FramePort."))
                    dk.register(target.host)
                    t = FrameLeptonTarget(target, password).connect()
                if password:
                    t.frame.install_key()
                info = t.describe()
                target.name = info.get("hostname") or target.name
                t.label = target.label
                save_target(target)
                old, self.target, self.frame_info, self.frame_state = self.target, t, info, "connected"
                self._sync_save_snapshots()
                self._check_frame_restart(info)
                self._remember_drives(t)
                if old is not None and old is not t and not self.jobs.current():
                    try:  # the connection it replaces (a running job keeps using its own until it ends)
                        old.close()
                    except Exception:  # noqa: BLE001 - it's being dropped anyway
                        pass
                if not quiet:
                    self.toast(tr("Connected to {label}").format(label=target.label))
                self._not_paired = False
                self._host_key_changed = None
            except Exception as exc:  # noqa: BLE001
                from ..frame.connection import FrameNotPaired, HostKeyChanged

                self.frame_state = "offline"
                self.frame_info = self.frame_drives = None
                # reachable, but it doesn't let FramePort in: the Frame page points at the first-time setup
                self._not_paired = isinstance(exc, FrameNotPaired)
                self._host_key_changed = exc if isinstance(exc, HostKeyChanged) else None
                if not isinstance(exc, (FrameNotPaired, OSError)):  # unexpected: keep the traceback for reports
                    applog.log.exception("connect to %s failed", target.label)
                if not quiet:
                    self.toast(tr("Couldn't connect: {exc}").format(exc=explain(exc)), error=True)
            if self.route[0] in ("frame", "library", "game", "welcome"):
                self.refresh_view()
            else:
                self._refresh_sidebar()
        self.page.run_thread(work)

    def trust_new_host_key(self, target) -> None:
        """The Frame's SSH key changed (SteamOS reset): forget the saved one, connect again and keep the new one."""
        from ..frame.connection import forget_host_key

        forget_host_key(target.host, target.port)
        applog.log.info("trusted the new SSH host key of %s", target.host)
        self._host_key_changed = None
        self.connect(target)

    def connect_manual(self, address: str, password: str | None):
        from ..frame.connection import parse_target

        if not (address or "").strip():
            self.toast(tr("Enter the Frame's address (for example steamos@frame.local or its IP)"), error=True)
            return
        try:
            target = parse_target(address)
        except ValueError as exc:
            self.toast(explain(exc), error=True)
            return
        self.connect(target, password or None)

    def refresh_frame(self, quiet: bool = False, rerender: bool = True, background: bool = True,
                      with_drives: bool = False):
        """with_drives: also refresh the drive list (free space changes with installs; the 30 s poll skips it)."""
        def work():
            target = self.target
            if not target:
                return
            try:
                info = target.describe()
                if self.target is not target:
                    return  # reconnected meanwhile: that connection's state wins
                changed = info.get("installed") != (self.frame_info or {}).get("installed") or \
                    self.frame_state != "connected"
                self.frame_info, self.frame_state = info, "connected"
                self._sync_save_snapshots()
                self._check_frame_restart(info)
                self._check_sessions(info)
                if with_drives:
                    self._remember_drives(target)
            except Exception as exc:  # noqa: BLE001
                frame = getattr(target, "frame", None)
                if frame is not None and frame.alive():
                    # the connection works, only this status query failed (e.g. an agent error): stay connected and
                    # keep the connection (a job may be using it)
                    applog.log.warning("Frame status refresh failed: %s", exc)
                    return
                if self.target is not target:
                    return
                changed = self.frame_state == "connected"
                self.frame_state, self.frame_info, self.frame_drives = "offline", None, None
                try:
                    target.close()
                except Exception:  # noqa: BLE001
                    pass
                if not quiet:
                    self.toast(tr("The Frame went offline: {exc}").format(exc=explain(exc)), error=True)
            if changed and rerender and self.route[0] in ("frame", "library", "game"):
                self.refresh_view()
            else:
                self._refresh_sidebar()
        if background:
            self.page.run_thread(work)
        else:
            work()

    def disconnect(self):
        self.stop_live()
        self.stop_keyboard()
        self.stop_monitor()
        self.stop_room()
        if self.target:
            try:
                self.target.close()
            except Exception:  # noqa: BLE001
                pass
        self.target, self.frame_info, self.frame_state = None, None, "none"
        self.go("frame")

    def install_lepton(self):
        def run(job: Job):
            r = self.target.install_lepton()
            return tr("Lepton is installed") if r.get("installed") else \
                r.get("hint") or tr("Asked Steam to install Lepton")
        self.submit(tr("Install Lepton on the Frame"), run, kind="tool-frame")

    def install_proton(self):
        def go():
            from ..install.installer import ensure_proton

            def run(job: Job):
                tool = ensure_proton(self.target.frame, job.reporter)
                return tr("{display_name} is installed on your Frame").format(display_name=tool['display_name'])
            self.submit(tr("Install Proton on the Frame"), run, kind="tool-frame", open_panel=True)
        C.confirm(self.page, tr("Install Proton on the Frame?"),
                  tr("Steam on the Frame downloads Proton (about 1 GiB). Steam restarts once, which closes a "
                  "running game."), tr("Install"), go)

    def test_proton(self):
        def run(job: Job):
            job.reporter.stage(tr("Running a Windows program under Proton"))
            r = self.target.proton_selftest()
            job.reporter.check(tr("Windows program ran"), bool(r.get("ran")), f"{r.get('seconds')} s")
            job.reporter.check(tr("OpenXR bridge registered"), bool(r.get("openxr_runtime")),
                               r.get("openxr_runtime") or "")
            if not r.get("ran"):
                raise RuntimeError(tr("Proton couldn't run a test program (see the log)"))
            return tr("Proton works on your Frame ({tool})").format(tool=r['tool'])
        self.submit(tr("Test Proton on the Frame"), run, kind="tool-frame")

    def cleanup_frame(self):
        def go():
            def run(job: Job):
                r = self.target.frame.agent("cleanup", rollback=True, paths=[])
                return tr("Freed {value:.1f} GiB on the Frame").format(value=r['freed_bytes'] / 2**30)
            self.submit(tr("Free up space on the Frame"), run, kind="tool-frame")
        C.confirm(self.page, tr("Free up space?"), tr("Removes backup copies from reinstalls and leftover uploads. "
                  "Games and saves stay."), tr("Free up space"), go)

    # ================================================================== tools / welcome
    def update_tools(self, update: bool = False, quiet: bool = False) -> Job:
        from ..tools import toolchain

        def run(job: Job):
            rep = job.reporter
            rep.stage(tr("Checking for updates") if update else tr("Downloading tools"))
            statuses = toolchain.status(check_latest=update)
            todo = [s for s in statuses if not s.optional and (not s.installed or (update and s.latest and s.version
                                                                                      and s.latest != s.version))]
            for i, s in enumerate(todo):
                rep.stage(tr("Installing {name}").format(name=s.name))
                installer = {"java": toolchain.install_java, "overport": toolchain.install_overport,
                             "apksigner": toolchain.install_apksigner}[s.name]
                installer(lambda f, i=i, name=s.name: rep.progress((i + f) / len(todo), name))
                rep.check(s.name, True, tr("ready"))
            from ..patches import overport as op
            from ..tools import overport as ov
            from .views.settings import TOOL_TITLES

            try:
                op.refresh(ov.list_patches)
            except Exception:  # noqa: BLE001
                pass
            return tr("Tools are up to date") if not todo else \
                tr("Installed {join}").format(join=", ".join(TOOL_TITLES.get(s.name, s.name) for s in todo))
        return self.submit(tr("Update tools") if update else tr("Get FramePort ready"), run, kind="tools",
                           open_panel=not quiet)

    def uninstall_app(self) -> None:
        from .. import uninstall as un

        connected = self.frame_state == "connected" and self.target is not None
        pl = un.plan(self.frame_info if connected else None)
        from ..core import winhost

        backup_dir = un.default_backup_dir()
        shown_dir = winhost.to_windows(backup_dir) if winhost.is_wsl() else str(backup_dir)
        keys_label = tr("Back up the signing keys ({len}) to {shown_dir} first").format(len=len(pl.keys),
                                                                                         shown_dir=shown_dir)
        cb_keys, keys_row = C.checkbox(keys_label, value=bool(pl.keys), active_color=T.ACCENT)
        cb_frame, frame_row = C.checkbox(tr("Also remove FramePort's games and files from the Frame") +
                                         ("" if connected else tr(" (connect the Frame first)")), value=connected,
                                         disabled=not connected, active_color=T.ACCENT)
        cb_saves, saves_row = C.checkbox(tr("Keep game saves on the Frame"), value=True, active_color=T.ACCENT)
        frame_items = [i for i in pl.items if i.kind == "frame"]
        steam_items = [i for i in pl.items if i.kind == "steam"]
        other = [i for i in pl.items if i.kind == "pc"]
        lines = [C.body(f"• {i.what}" + (tr(" — {value:.1f} GiB").format(value=i.size / 2**30)
                                         if i.size > 2**28 else ""), T.TEXT_2)
                 for i in other]
        if steam_items:
            lines.append(C.body(tr_n("• {n} Steam shortcut on this PC for PC VR games",
                                     "• {n} Steam shortcuts on this PC for PC VR games", len(steam_items)), T.TEXT_2))
        if frame_items:
            size = sum(i.size for i in frame_items) / 2**30
            lines.append(C.body(tr_n("• On the Frame (if selected below): {n} game ({size}), "
                                     "its Steam entry and FramePort's files",
                                     "• On the Frame (if selected below): {n} games ({size}), "
                                     "their Steam entries and FramePort's files",
                                     len(frame_items), size=fmt_size(size * 2**30, 0)), T.TEXT_2))

        def go(e):
            self.page.pop_dialog()
            keys = backup_dir if cb_keys.value else None
            frame = self.target.frame if (cb_frame.value and connected) else None
            keep = cb_saves.value

            for pending in self.jobs.pending():  # nothing else may run after (or during) the uninstall
                self.jobs.cancel(pending)

            def run(job: Job):
                out = un.run(job.reporter, frame, keep, keys, remove_frame=frame is not None)
                self.target, self.frame_info, self.frame_state = None, None, "none"
                self.page.run_thread(lambda: self._uninstalled(out))
                return tr("FramePort was removed")
            self.submit(tr("Uninstall FramePort"), run, kind="uninstall-app", open_panel=True)
        self.page.show_dialog(C.dialog(
            tr("Uninstall FramePort?"),
            ft.Column([C.body(tr("This removes:"), T.TEXT), *lines, ft.Container(height=T.S2),
                       keys_row, frame_row, saves_row,
                       C.meta(tr("Keep the signing keys: without them, updating a game "
                                 "loses its saves."))],
                      spacing=T.S2, tight=True, scroll=ft.ScrollMode.AUTO),
            actions=[C.ghost(tr("Cancel"), on_click=lambda e: self.page.pop_dialog()),
                     C.danger(tr("Uninstall"), ft.Icons.DELETE_FOREVER_OUTLINED, go)]))

    def _bundle_warning(self) -> None:
        """The program files mix two FramePort versions (an update that didn't finish, GitHub #476): say how to
        reinstall instead of failing somewhere later."""
        if not _bundle_check or not _bundle_check[0].broken:
            return
        from .. import REPO_URL, updates

        folder = updates.bundle_root() or tr("FramePort's program folder")
        self.page.show_dialog(C.dialog(
            tr("FramePort's program files are incomplete"),
            ft.Column([
                C.body(tr("An update didn't finish: this folder holds files of two FramePort versions, so parts of "
                          "FramePort may fail.")),
                C.body(tr("Close FramePort, delete the folder {folder} and unpack the FramePort download into it "
                          "again. Your games, settings and keys are stored elsewhere and stay.")
                       .format(folder=folder)),
            ], spacing=T.S2, tight=True),
            actions=[C.ghost(tr("Later"), on_click=lambda e: self.page.pop_dialog()),
                     C.primary(tr("Download page"), ft.Icons.OPEN_IN_NEW_ROUNDED,
                               lambda e: self.open_url(f"{REPO_URL}/releases"))]))

    def _uninstalled(self, out: dict) -> None:
        async def close(e=None):
            try:
                await self.page.window.close()
            except Exception:  # noqa: BLE001
                pass
        self.page.show_dialog(C.dialog(
            tr("FramePort was removed"), modal=True, size="s",
            content=ft.Column([
                C.body(tr("All of FramePort's data on this PC is gone") +
                       (tr(", and your signing keys were saved to {backup}.").format(backup=out['backup'])
                        if out.get("backup") else ".")),
                C.body(tr("To finish, close FramePort and delete its program folder.")),
            ], spacing=T.S2, tight=True),
            actions=[C.primary(tr("Close FramePort"), on_click=close)]))

    def finish_welcome(self):
        library.set_setting("ui.welcome_done", True)
        self.go("library")

    # ================================================================== compatibility (scripts/ui_smoke.py)
    @property
    def job_running(self) -> bool:
        return self.jobs.current() is not None or bool(self.jobs.pending())

    def start_job(self, package: str, build: bool = True, install: bool = False, test: bool | None = None,
                  to: str = "frame"):
        if install:
            return self.install(package, to)
        if test or test is None and not build:
            return self.test_game(package, to)
        return self.build_game(package)


def themes_dir() -> Path:
    """Where installed theme files live (<data>/themes, docs/THEMES.md)."""
    from ..core.paths import user_data_dir

    return user_data_dir() / "themes"


def assets_dir() -> str:
    """The GUI's assets folder is the user data dir, so artwork thumbnails load by URL (/artwork/<pkg>/…)."""
    from ..core.paths import user_data_dir

    return str(user_data_dir())


FLET_LOCK = threading.RLock()  # held while a patch is computed and packed, and while a control property is set


def serialize_flet_updates() -> None:
    """Send page updates one at a time, and keep property writes out of a patch being packed.

    Flet 1.0 diffs and sends a control's patch without a lock, and FramePort updates the page from several threads
    (jobs, connection checks, the library loader, the monitor stream, dialogs):
    - two patches computed at once desynchronised the window ("dropped a patch for unknown control … needs a
      reload"), e.g. a dialog shown while a finished scan redrew the view never closed again;
    - a property set on a background thread while the event loop packed a patch changed the control's `_values`
      dict mid-iteration ("dictionary changed size during iteration"): the handler that was updating (a sidebar
      click while the live Frame card took a sample) died and the page didn't change.
    Both take one re-entrant lock: re-entrant because did_mount() may update again and the loop's own handlers set
    properties during a patch.
    Both hook Flet internals: if a Flet version moves or renames one, that part is skipped (logged) and the rest
    still applies."""
    try:
        from flet.messaging.session import Session

        original_patch = Session.patch_control
        if not getattr(original_patch, "_serialized", False):
            def patch_control(self, *args, **kwargs):
                with FLET_LOCK:
                    return original_patch(self, *args, **kwargs)
            patch_control._serialized = True
            Session.patch_control = patch_control
    except (ImportError, AttributeError) as exc:
        applog.log.warning("Flet's patch sending couldn't be serialized (another Flet version?): %s", exc)
    try:
        from flet.controls.value_types import Prop

        original_set = Prop.__set__
        if not getattr(original_set, "_serialized", False):
            def set_prop(self, obj, value):
                with FLET_LOCK:
                    original_set(self, obj, value)
            set_prop._serialized = True
            Prop.__set__ = set_prop
    except (ImportError, AttributeError) as exc:
        applog.log.warning("Flet's property writes couldn't be serialized (another Flet version?): %s", exc)
    drop_events_for_unmounted_controls()


def drop_events_for_unmounted_controls() -> None:
    """Drop an event for a control that is no longer on the page instead of showing Flet's error page.

    Flutter can still send an event (a hover, a click) for a control Python has already removed, e.g. the card of a
    game just removed from the library: Flet 1.0's `_trigger_event` reads `control.page`, which raises "Control must
    be added to the page first", and the session shows that as "The application encountered an error" (GitHub #484).
    Such an event has nothing left to act on. The check runs before the handler, so an error inside a handler is
    still reported. Hooks Flet internals like serialize_flet_updates: skipped (logged) if a Flet version moves it."""
    try:
        from flet.controls.base_control import BaseControl

        original = BaseControl._trigger_event  # noqa: SLF001
        if getattr(original, "_drops_unmounted", False):
            return

        async def trigger_event(self, event_name, *args, **kwargs):
            try:
                self.page  # noqa: B018  raises for a control without a page
            except RuntimeError:
                applog.log.debug("dropped %s event for %s: no longer on the page", event_name, type(self).__name__)
                return None
            return await original(self, event_name, *args, **kwargs)
        trigger_event._drops_unmounted = True
        BaseControl._trigger_event = trigger_event  # noqa: SLF001
    except (ImportError, AttributeError) as exc:
        applog.log.warning("Flet's event dispatch couldn't be guarded (another Flet version?): %s", exc)


def pop_dialog_skips_toasts() -> None:
    """Make page.pop_dialog() close the topmost open pop-up, never a toast.

    Flet 1.0 keeps toasts (SnackBars) in the same stack as dialogs and pop_dialog() closes the topmost open entry, so
    a toast that appeared while a pop-up was open was closed instead of the pop-up: an install link's question stayed
    on screen after "Download and install" (its job's "waiting for your answer" toast came just after it) while the
    download ran. Toasts close themselves or with their X. Hooks Flet internals like serialize_flet_updates: skipped
    (logged) if a Flet version moves them."""
    try:
        from flet.controls.base_page import BasePage

        original_pop = BasePage.pop_dialog
        if getattr(original_pop, "_skips_toasts", False):
            return

        def pop_dialog(self):
            try:
                shown = self._dialogs.controls  # noqa: SLF001
            except AttributeError:
                return original_pop(self)
            dialog = next((d for d in reversed(shown) if d.open and not isinstance(d, ft.SnackBar)), None)
            if dialog is None:
                return None
            dialog.open = False
            dialog.update()
            return dialog
        pop_dialog._skips_toasts = True
        BasePage.pop_dialog = pop_dialog
    except (ImportError, AttributeError) as exc:
        applog.log.warning("pop_dialog() couldn't be kept off toasts (another Flet version?): %s", exc)


_bundle_check: list = []  # the start's bundle_files.Check (packaged app only)


def check_bundle_files() -> None:
    """Packaged app: remove files an update left from another FramePort version (GitHub #476); a mixed install is
    reported in the window (`FramePortApp._bundle_warning`)."""
    from ..core import bundle_files

    try:
        result = bundle_files.check()
    except Exception:  # noqa: BLE001
        applog.log.exception("checking the program files failed")
        return
    if result is None:
        return
    _bundle_check[:] = [result]
    if result.removed:
        applog.log.warning("removed %d file(s) left from another FramePort version: %s", len(result.removed),
                           ", ".join(result.removed[:20]))
    if result.broken:
        applog.log.error("FramePort's program files mix versions: changed/missing %s; left over %s",
                         ", ".join(result.mismatched[:20]),
                         ", ".join(sorted(set(result.stale) - set(result.removed))[:20]))


def main(argv=None):
    import sys

    from .. import urlhandler

    args = list(sys.argv[1:] if argv is None else argv)
    links = [a for a in args if "://" in a or a.lower().endswith(".json")]
    for link in links:  # `frameport-gui <install link>` (source/wheel installs; bundles go through the handler script)
        urlhandler.drop_link(link)
    if links and urlhandler.app_running():
        return  # the open window takes it
    applog.setup("gui")
    from ..core import instance

    if not instance.claim(urlhandler.app_running):
        applog.log.info("FramePort is already running: brought its window to the front")
        print("FramePort is already running.", file=sys.stderr)
        return
    serialize_flet_updates()
    check_bundle_files()  # before anything imports the patch modules
    from ..core import library
    from .updater import apply_pending_at_start

    if apply_pending_at_start():  # "Install updates automatically": the new version starts instead of this one
        return
    T.set_scale(T.scale_from_setting(library.setting("ui.scale", "auto")))  # before any view is built
    applog.log.info("ui scale %.2f", T.SCALE)
    from .. import updates
    from ..artwork import thumbs

    if updates.install_kind() == "bundle":  # a packaged app finds artwork by file path, not by URL (GitHub #16)
        thumbs.use_file_paths(True)
    ft.run(lambda page: FramePortApp(page), assets_dir=assets_dir())
    # the window is gone: end the process now. Background threads (re-analysis, session triage) would otherwise keep
    # it running without a window, holding the GUI lock; library writes are atomic and installs resume.
    _stop_link_watch()
    import logging
    import os

    logging.shutdown()
    os._exit(0)


if __name__ == "__main__":
    main()

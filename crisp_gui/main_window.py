"""Main window: sidebar navigation, top bar, pages, and all behaviour."""

from __future__ import annotations

import csv
import json
import html
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import recipient_rules as rules  # noqa: E402
import send_control as sc  # noqa: E402
import sheet_source as ss  # noqa: E402  (gspread is imported only when used)
import personal as pz  # noqa: E402  (each person's row, for AI-written emails)
import wpxpo_account as wa  # noqa: E402  (plugin columns from the WPXPO account)
import campaign_results as cr  # noqa: E402
import crisp_api  # noqa: E402  (Crisp REST API: read-only status tracking)
import mail_sender  # noqa: E402  (sending from your own mail account)
import admin_report  # noqa: E402  (admin usage reporting)
import tracking  # noqa: E402  (read tracking for My email, this computer only)

TEXT_MODES = ("api", "email")   # send modes that use the campaign's message text (no browser)

from PySide6.QtCore import QObject, QProcess, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QTableWidgetItem,
    QApplication, QButtonGroup, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QMainWindow, QMenu, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from . import run_state as rs
from . import widgets as W
from .agent_process import AgentRunner
from .config import (AGENT_SCRIPT, APP_NAME, APP_VERSION, CAMPAIGN_DEFAULTS, GITHUB_REPO, PROFILE_DIR, ROOT,
                     Preferences)
from .csv_stats import CsvStats, read_stats
from .icons import icon, logo_pixmap
from .diagnostics import build_zip
from .preview_dialog import preview_rows, show_preview
from . import campaign_store as cs
from . import ai_emails, ai_openers, browser, import_dialog, results_sync, schedule_dialog
from .models import RowsModel
from .pages import (ActivityPage, CampaignPage, CampaignsPage, HistoryPage, ListsPage, ResultsPage, SettingsPage,
                    TeamPage)
from .queue_controller import QueueController
from .theme import Palette, ThemeManager
from .update_controller import UpdateController

AUTO_CHECK_MINUTES = 30          # background "Read at" checks through the Crisp API
AUTO_CHECK_DAYS = 14             # only emails sent in the last 14 days
AUTO_CHECK_DAILY_BUDGET = 6000   # of the token's 10,000 requests a day; the rest stays for you


class _AiSignal(QObject):
    """Progress and result of AI opening-line generation (background thread)."""
    progress = Signal(int, int)
    done = Signal(object, str)


class _ApiSignal(QObject):
    """Progress and results of a Crisp API status check (from a background thread)."""
    progress = Signal(int, int)          # done, total
    done = Signal(object, str)           # [(key, result)], error


class _SheetSignal(QObject):
    """Carries a background Google result back to the window's thread."""
    done = Signal(str, object, object)   # kind, result, error message


# Stack order (navigate() takes these numbers).
CAMPAIGNS, EDITOR, RUN, RESULTS, LISTS, TEAM, SETTINGS, RUNS = range(8)
RUN_TONE = {"Sent": "success", "Dry run passed": "success", "Skipped (before Send)": "warning",
            "Failed": "danger", "Taken by another runner": "muted"}
RESULT_TONE = {cr.REPLIED: "success", cr.READ: "accent", cr.DELIVERED: "neutral", cr.SENT: "muted",
               cr.FAILED: "danger", cr.UNCONFIRMED: "warning"}
CHIP_TONE = {cs.RUNNING: "accent", cs.QUEUED: "neutral", cs.FINISHED: "success", cs.SCHEDULED: "warning",
             cs.PAUSED: "warning", cs.FAILED: "danger", cs.UNCONFIRMED: "danger", cs.STOPPED: "muted",
             cs.READY: "muted", cs.DRAFT: "muted"}
TITLES = ("Campaigns", "Campaign", "Run", "Results", "Lists", "Team", "Settings", "Runs and diagnostics")
SUBTITLES = ("All campaigns, the queue and schedules", "Four steps: recipients, message, review, send",
             "Live progress of the current run", "Delivered, read and replied, from Crisp",
             "Every row of the recipient list", "Who is sending from the shared Sheet",
             "Accounts, connections and app options", "Every run gets its own folder")
# Sidebar: (key, title, icon, stack page). The editor belongs to Campaigns, run history to Results.
PAGES = (
    ("campaigns", "Campaigns", "list", CAMPAIGNS),
    ("run", "Run", "play", RUN),
    ("results", "Results", "send", RESULTS),
    ("team", "Team", "people", TEAM),
    ("settings", "Settings", "settings", SETTINGS),
)
TEAM_NAV = 3
TRACK_TEST_CAMPAIGN = "Test email (tracking)"
# Lists is not in the sidebar any more: it is step 3 (Review) of the campaign editor.
NAV_FOR = {CAMPAIGNS: 0, EDITOR: 0, RUN: 1, RESULTS: 2, LISTS: 0, TEAM: 3, SETTINGS: 4, RUNS: 2}
# The top-bar Start/Stop button: on every page, like the prototype. It starts the campaign open in the editor.
RUN_BUTTON_PAGES = (CAMPAIGNS, EDITOR, RUN, RESULTS, LISTS, TEAM, SETTINGS, RUNS)

STATUS = {
    rs.IDLE: ("Ready", "neutral"),
    rs.STARTING: ("Starting", "accent"),
    rs.WAITING_LOGIN: ("Waiting for login", "warning"),
    rs.RUNNING: ("Running", "accent"),
    rs.STOPPING: ("Stopping", "warning"),
    rs.FINISHED: ("Finished", "success"),
    rs.FAILED: ("Failed", "danger"),
    rs.STOPPED: ("Stopped", "neutral"),
}


class MainWindow(QMainWindow):
    def __init__(self, tm: ThemeManager, prefs: Preferences | None = None,
                 agent_script: Path | None = None, profile_dir: Path | None = None,
                 data_dir: Path | None = None):
        super().__init__()
        self.tm = tm
        # history.csv and runs/ live here (the app folder; never touched by updates).
        self.data_dir = Path(data_dir or ROOT)
        self.runs_root = self.data_dir / "runs"
        self.history_file = self.data_dir / "history.csv"
        self.results = cr.ResultsStore(self.data_dir / "campaign_results.json")
        self._results_check = False
        self._results_campaign = ""
        self.run_dir: Path | None = None
        self._sheet_busy = False
        self._sheet_auto_tried = None     # (link, tab, key) read on its own last: a failure is not retried in a loop
        self._sheet_signal = _SheetSignal(self)
        self._run_log = None
        self._sent7 = 0
        self.prefs = prefs or Preferences()
        self.profile_dir = Path(profile_dir or PROFILE_DIR)
        self.runner = AgentRunner(agent_script or AGENT_SCRIPT, self)
        self.campaign_store = cs.CampaignStore(self.data_dir / "campaigns.json")
        self.sync_sources = results_sync.SyncSources(self.data_dir / "results_sources.json")
        # CRISP_API_CONFIG lets tests use a temporary file instead of the real token file.
        self.api_config_path = Path(os.environ.get("CRISP_API_CONFIG") or crisp_api.CONFIG)
        self.mail_config_path = Path(os.environ.get("CRISP_MAIL_CONFIG") or mail_sender.CONFIG)
        self.admin_config_path = Path(os.environ.get("CRISP_ADMIN_CONFIG") or admin_report.CONFIG)
        self._mail_factory = mail_sender.MailSender      # tests replace it with a fake
        self._editor_runs = False              # True while a manual run uses the campaign in the editor
        self.queue_ctl = QueueController(self.campaign_store, self.launch_campaign, self.runner,
                                         agent_script or AGENT_SCRIPT, self.prefs_parallel, self,
                                         together=lambda: self.prefs.together())
        self.updater = UpdateController(GITHUB_REPO, ROOT, APP_VERSION, self)
        self.stats = CsvStats()
        self.last_state: rs.RunState | None = None
        self._loading = False

        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(880, 600)
        self.resize(1240, 820)

        self._build()
        self._wire()
        self._load_preferences()
        self.tm.changed.connect(self._theme_changed)
        self._theme_changed(self.tm.palette)
        self.navigate(CAMPAIGNS)

    # ================================================================ build
    def _build(self):
        root = QWidget()
        root.setObjectName("appRoot")
        self.setCentralWidget(root)
        h = QHBoxLayout(root)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)

        # sidebar --------------------------------------------------------
        self.sidebar = QFrame()
        self.sidebar.setObjectName("sidebar")
        self.sidebar.setFixedWidth(224)
        side = QVBoxLayout(self.sidebar)
        side.setContentsMargins(12, 16, 12, 14)
        side.setSpacing(2)
        brand = QHBoxLayout()
        brand.setContentsMargins(6, 0, 0, 0)
        brand.setSpacing(10)
        self.logo = QLabel()
        self.logo.setFixedSize(28, 28)
        brand.addWidget(self.logo)
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(W.label("Crisp Automation", "brandName"))
        names.addWidget(W.label("Email campaigns", "brandSub"))
        brand.addLayout(names, 1)
        side.addLayout(brand)
        side.addSpacing(22)
        side.addWidget(W.label("WORKSPACE", "sidebarSection"))
        side.addSpacing(4)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons = []
        for i, (key, title, icon_name, _) in enumerate(PAGES):
            b = W.button(title, "navItem")
            b.setCheckable(True)
            b.setIconSize(QSize(16, 16))
            b.setToolTip(f"{title}  (Ctrl+{i + 1})")
            b._icon_name = icon_name
            self.nav_group.addButton(b, i)
            self.nav_buttons.append(b)
            side.addWidget(b)
        badge_box = QHBoxLayout(self.nav_buttons[TEAM_NAV])     # "3" on the right of Team: checks waiting
        badge_box.setContentsMargins(0, 0, 10, 0)
        badge_box.addStretch()
        self.team_badge = W.label("", "navBadge")
        badge_box.addWidget(self.team_badge)
        side.addStretch()

        self.theme_toggle = W.button("", "navItem")
        self.theme_toggle.setIconSize(QSize(16, 16))
        side.addWidget(self.theme_toggle)
        side.addSpacing(6)
        self.version_label = W.label(f"Version {APP_VERSION}", "sidebarFoot", wrap=True)
        side.addWidget(self.version_label)
        self.report_notice = W.label(self._report_notice_text(), "sidebarFoot", wrap=True)
        self.report_notice.setVisible(self._will_report())     # only on computers that actually report
        side.addWidget(self.report_notice)
        h.addWidget(self.sidebar)

        # content ----------------------------------------------------------
        content = QWidget()
        content.setObjectName("appRoot")
        v = QVBoxLayout(content)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        self.top = QFrame()
        self.top.setObjectName("topBar")
        self.top.setFixedHeight(64)
        t = QHBoxLayout(self.top)
        t.setContentsMargins(28, 0, 20, 0)
        t.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        self.page_title = W.label("", "pageTitle")
        self.page_title.setMinimumWidth(80)
        self.page_title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.page_sub = W.label("", "pageSubtitle")
        self.page_sub.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        titles.addStretch()
        titles.addWidget(self.page_title)
        titles.addWidget(self.page_sub)
        titles.addStretch()
        t.addLayout(titles, 1)
        # Dry run / Real sending: the segmented switch drives the (hidden) Dry Run checkbox
        self.mode_switch = W.SegmentedControl([("dry", "Dry run", None), ("live", "Real sending", None)], self.tm)
        self.mode_switch.setToolTip("Dry run checks everything but sends nothing. Real sending asks you to "
                                    "confirm before the first email.")
        t.addWidget(self.mode_switch)
        # Live vs Dry Run: always visible, never colour alone (icon + words).
        self.mode_box = QFrame()
        self.mode_box.setObjectName("modeBox")
        mb = QHBoxLayout(self.mode_box)
        mb.setContentsMargins(10, 4, 10, 4)
        mb.setSpacing(8)
        self.mode_icon = QLabel()
        self.mode_icon.setFixedSize(16, 16)
        self.mode_label = W.label("", "modeLabel")
        mb.addWidget(self.mode_icon)
        mb.addWidget(self.mode_label)
        t.addWidget(self.mode_box)
        self.mode_box.hide()                       # still holds the checkbox and its words, for safety checks
        self._mode_layout = mb
        self.status = W.StatusPill(self.tm)
        t.addWidget(self.status)
        self.run_button = W.button("Start dry run", "primary")
        self.run_button.setIconSize(QSize(14, 14))
        self.run_button.setMinimumWidth(132)
        t.addWidget(self.run_button)
        v.addWidget(self.top)
        # Next scheduled campaign: shown on every page, so a timed real send is never a surprise.
        self.schedule_wrap = QWidget()
        sw = QHBoxLayout(self.schedule_wrap)
        sw.setContentsMargins(28, 12, 28, 0)
        self.schedule_banner = W.Banner(self.tm, "info", icon_name="clock")
        self.schedule_cancel = W.button("Cancel schedule")
        self.schedule_banner.layout().addWidget(self.schedule_cancel, 0, Qt.AlignVCenter)
        self.schedule_cancel.clicked.connect(self.cancel_next_schedule)
        sw.addWidget(self.schedule_banner)
        self.schedule_wrap.hide()
        v.addWidget(self.schedule_wrap)

        self.stack = QStackedWidget()
        self.campaign = CampaignPage(self.tm)
        self.mode_label.setBuddy(self.campaign.dry)
        self.mode_switch.changed.connect(lambda key: self.campaign.dry.setChecked(key == "dry"))
        self._mode_layout.addWidget(self.campaign.dry)
        self.activity = ActivityPage(self.tm)
        self.settings = SettingsPage(self.tm)
        self.history = HistoryPage(self.tm)
        self.results_page = ResultsPage(self.tm)
        self.campaigns_page = CampaignsPage(self.tm)
        self.lists_page = ListsPage(self.tm)
        self.team_page = TeamPage(self.tm)
        for page in (self.campaigns_page, self.campaign, self.activity, self.results_page, self.lists_page,
                     self.team_page, self.settings, self.history):
            self.stack.addWidget(page)
        self.run_rows = RowsModel(("#", "Email", "Version", "Subject", "Result", "Time"), self,
                                  tone_of=lambda row: RUN_TONE.get(row[4], "accent"))
        self._run_pending = False
        self.activity.rows.setModel(self.run_rows)
        head = self.activity.rows.horizontalHeader()
        head.setStretchLastSection(False)
        for col in range(len(self.run_rows.columns)):
            head.setSectionResizeMode(col, QHeaderView.Stretch if col in (1, 3) else QHeaderView.ResizeToContents)
        self.list_rows = RowsModel(("Row", "Email", "Name used", "Subject", "Shortcut", "Segment", "Reference",
                                    "Action"), self)
        self.lists_page.table.setModel(self.list_rows)
        self.campaign.review_box.addWidget(self.lists_page.body, 1)     # Lists = the editor's step 3
        self.campaign.step_changed.connect(self._editor_step_changed)
        self.team_rows = RowsModel(("Who", "Campaign", "State", "Sent", "Holding", "Needs a check", "Last seen"),
                                   self)
        self.team_page.table.setModel(self.team_rows)
        self.check_rows = RowsModel(("Email", "State", "Who", "Campaign", "Since"), self)
        self.team_page.checks.setModel(self.check_rows)
        self.admin_people_rows = RowsModel(("Teammate", "Runs", "Sent", "Failed", "Skipped", "Computer(s)",
                                            "Version(s)", "Last run"), self)
        self.team_page.admin_people.setModel(self.admin_people_rows)
        self.admin_runs_rows = RowsModel(("Reported", "Teammate", "Computer", "Version", "Campaign", "Mode",
                                          "Subject", "Message", "Sent", "Failed", "Skipped", "Finished",
                                          "Error"), self)
        self.team_page.admin_runs.setModel(self.admin_runs_rows)
        self.admin_sends_rows = RowsModel(("Teammate", "Campaign", "Email", "Name", "Result", "Time", "Link"), self)
        self.team_page.admin_sends.setModel(self.admin_sends_rows)
        self._admin_busy = False
        self._team_claims = []
        W.tidy_tables(self.stack)
        self.team_timer = QTimer(self)
        self.team_timer.setInterval(30_000)
        self.team_timer.timeout.connect(lambda: self.refresh_team(auto=True))
        v.addWidget(self.stack, 1)
        h.addWidget(content, 1)

        self.highlighter = W.LogHighlighter(self.activity.log.document(), self.tm)
        self.csv_timer = QTimer(self)
        self.csv_timer.setSingleShot(True)
        self.csv_timer.setInterval(250)
        self.eta_timer = QTimer(self)          # keeps the ETA ticking during a run
        self.eta_timer.setInterval(2000)
        self.eta_timer.timeout.connect(lambda: self._render_eta(self.runner.state))

    # ================================================================ wiring
    def _wire(self):
        self.nav_group.idClicked.connect(lambda i: self.navigate(PAGES[i][3]))
        for i in range(len(PAGES)):
            QShortcut(QKeySequence(f"Ctrl+{i + 1}"), self, activated=lambda i=i: self.navigate(PAGES[i][3]))
        QShortcut(QKeySequence("Ctrl+N"), self, activated=self.new_campaign)
        self.theme_toggle.clicked.connect(self.toggle_theme)
        self.run_button.clicked.connect(self.run_button_clicked)

        c = self.campaign
        c.save.clicked.connect(self.save_campaign)
        c.save_as_new.clicked.connect(self.save_campaign_new)
        c.add_queue.clicked.connect(self.save_and_queue)
        lp = self.lists_page
        lp.filter.changed.connect(lambda _v: self.refresh_lists())
        lp.refresh.clicked.connect(lambda: (self.refresh_csv(), self.refresh_lists()))
        self.campaign.fill_plugins.clicked.connect(self.fill_plugins_from_wpxpo)
        self.campaign.fill_stop.clicked.connect(lambda: setattr(self, "_wpx_stop", True))
        self._wpx_signal = _AiSignal(self)
        self._wpx_signal.progress.connect(lambda d, t: self._wpx_status(f"Looking up in the WPXPO account… {d} of {t}"))
        self._wpx_signal.done.connect(self._wpxpo_filled)
        self._wpx_key_signal = _SheetSignal(self)
        self._wpx_key_signal.done.connect(lambda _k, key, err: self._wpxpo_key_tested(key, err))
        self.settings.wpxpo_save.clicked.connect(self.save_wpxpo_key)
        self.settings.wpxpo_remove.clicked.connect(self.remove_wpxpo_key)
        self._wpx_busy = False
        self._wpx_stop = False
        tp = self.team_page
        tp.refresh.clicked.connect(self.refresh_team)
        tp.open_check.clicked.connect(self.open_check_in_crisp)
        tp.mark_sent.clicked.connect(lambda: self.resolve_check(True))
        tp.mark_not_sent.clicked.connect(lambda: self.resolve_check(False))
        self._team_signal = _SheetSignal(self)
        self._team_signal.done.connect(self._team_done)
        self.results_page.runs.clicked.connect(lambda: self.navigate(RUNS))
        self.results_page.import_sends.clicked.connect(self.import_earlier_sends)
        self.results_page.sync_now.clicked.connect(self.sync_now)
        self._import_signal = _SheetSignal(self)
        self._import_signal.done.connect(self._import_read)
        self.settings.make_shortcut.clicked.connect(self.make_shortcut)
        self.settings.mail_save.clicked.connect(self.save_mail_account)
        self.campaign.send_setup.clicked.connect(lambda: self.open_account_setup(self.campaign.send_mode.value()))
        self.settings.mail_remove.clicked.connect(self.remove_mail_account)
        self.settings.mail_provider.currentIndexChanged.connect(self._mail_provider_changed)
        self._mail_signal = _SheetSignal(self)
        self._mail_signal.done.connect(self._mail_tested)
        self._track_signal = _SheetSignal(self)
        self._track_signal.done.connect(self._tracking_done)
        self._admin_signal = _SheetSignal(self)
        self._admin_signal.done.connect(self._admin_done)
        self.settings.admin_script.clicked.connect(self.copy_admin_script)
        self.settings.admin_test.clicked.connect(self.test_admin_collector)
        self.settings.admin_export.clicked.connect(self.export_teammate_file)
        self.settings.admin_on.toggled.connect(lambda _c: self._save_admin())
        self.settings.admin_url.edit.editingFinished.connect(self._save_admin)
        self.team_page.admin_refresh.clicked.connect(self.refresh_admin_usage)
        self.team_page.admin_view_sends.clicked.connect(self.load_admin_sends)
        self.team_page.admin_export_sends.clicked.connect(self.export_admin_sends)
        self.settings.mail_track_script.clicked.connect(self.copy_tracking_script)
        self.settings.mail_track_test.clicked.connect(self.test_tracker)
        self.settings.mail_track_share.clicked.connect(self.copy_tracker_link)
        self.settings.api_save.clicked.connect(self.save_api_token)
        self.settings.api_remove.clicked.connect(self.remove_api_token)
        self.settings.api_test_send.clicked.connect(self.send_api_test)
        self.settings.api_test_open.clicked.connect(
            lambda: browser.open_url(getattr(self, "_api_test_link", "")) if getattr(self, "_api_test_link", "")
            else None)
        self._api_send_signal = _SheetSignal(self)
        self._api_send_signal.done.connect(self._api_test_sent)
        self._api_signal = _ApiSignal(self)
        self._api_signal.progress.connect(self._api_progress)
        self._api_signal.done.connect(self._api_check_done)
        self._api_test_signal = _SheetSignal(self)
        self._api_test_signal.done.connect(self._api_tested)
        self._api_stop = threading.Event()
        self._api_checking = False
        self._api_quiet = False
        self.settings.api_auto.toggled.connect(lambda on: self.prefs.set_auto_check(on))
        self.settings.together.setChecked(self.prefs.together())
        self.settings.together.toggled.connect(self._together_changed)
        self.settings.allow_resend.setChecked(self.prefs.allow_resend())
        self.settings.allow_resend.toggled.connect(self._allow_resend_changed)
        self.auto_check_timer = QTimer(self)
        self.auto_check_timer.setInterval(AUTO_CHECK_MINUTES * 60_000)
        self.auto_check_timer.timeout.connect(self.auto_check_statuses)
        self.auto_check_timer.start()
        c.browse.clicked.connect(self.browse_csv)
        c.dnc_browse.clicked.connect(self.browse_dnc)
        c.source.changed.connect(self._source_changed)
        c.key_browse.clicked.connect(self.browse_key)
        c.load_tabs.clicked.connect(self.load_sheet_tabs)
        c.test_sheet.clicked.connect(self.test_sheet)
        self._sheet_signal.done.connect(self._sheet_job_done)
        c.sheet_tab.currentTextChanged.connect(self._sheet_tab_changed)
        c.retry_failed.clicked.connect(lambda: self.start_run(retry_only=True))
        c.preview.clicked.connect(lambda: self.navigate(LISTS))
        c.recent_rule.see_who.clicked.connect(self.show_recent_skips)
        c.versions.check.clicked.connect(self.check_crisp)
        c.versions.set_crisp_lists(self._load_crisp_lists())   # each skipped row with who / when
        c.random_delay.toggled.connect(lambda on: None if self._loading else self.prefs.set_random_delay(on))

        h = self.history
        h.refresh.clicked.connect(self.refresh_history)
        h.open_run.clicked.connect(self.open_selected_run)
        h.open_runs.clicked.connect(lambda: self._open_folder(self.runs_root))
        h.export_report.clicked.connect(self.export_report)
        h.copy_diag.clicked.connect(self.copy_diagnostics)

        r = self.results_page
        r.campaign.currentIndexChanged.connect(lambda _i: self.refresh_results())
        for combo in (r.f_status, r.f_version, r.f_date):
            combo.currentIndexChanged.connect(lambda _i: self._fill_results_table())
        r.refresh.clicked.connect(self.refresh_statuses)
        r.stop.clicked.connect(self._stop_status_check)
        r.export.clicked.connect(self.export_results)
        r.add_dnc.clicked.connect(self.add_failed_to_dnc)
        for t in (r.table, r.followup, r.problems):
            t.cellClicked.connect(lambda row, col, t=t: self._open_link_cell(t, row, col))
        c.skip_failed.toggled.connect(lambda _c: self._update_summary())
        c.reload.clicked.connect(self.refresh_csv)
        c.reset.clicked.connect(self.reset_campaign)
        c.start.clicked.connect(self._editor_start)
        c.dry.toggled.connect(self._dry_toggled)
        for key, field in c.fields().items():
            field.edit.textChanged.connect(lambda value, k=key: self._field_changed(k, value))
        c.send_mode.changed.connect(self._send_mode_changed)
        c.ai_enabled.toggled.connect(lambda on: (self._field_changed("ai_opener", "true" if on else "false"),
                                                 self._ai_refresh_status()))
        c.ai_generate.clicked.connect(self.generate_ai)
        c.ai_kind.changed.connect(self._ai_kind_changed)
        c.ai_products.currentTextChanged.connect(lambda t: self._field_changed("ai_products", t))
        c.ai_review.clicked.connect(lambda: self.navigate(LISTS))
        self._ai_signal = _AiSignal(self)
        self._ai_signal.progress.connect(lambda d, t: self.campaign.ai_status.setText(
            f"Writing with AI… {d} of {t}"))
        self._ai_signal.done.connect(self._ai_generated)
        self._ai_busy = False
        s = self.settings
        for pid, (pname, *_rest) in ai_openers.PROVIDERS.items():
            s.ai_provider.addItem(pname, pid)
        s.ai_provider.currentIndexChanged.connect(lambda _i: self._ai_provider_changed())
        s.ai_load_models.clicked.connect(self.load_ai_models)
        s.ai_models.textActivated.connect(s.ai_model.edit.setText)
        s.ai_save.clicked.connect(self.save_ai_key)
        s.ai_remove.clicked.connect(self.remove_ai_key)
        self._ai_key_signal = _SheetSignal(self)
        self._ai_key_signal.done.connect(self._ai_key_tested)
        self.lists_page.table.doubleClicked.connect(self._edit_ai_line)
        c.api_message.textChanged.connect(
            lambda: self._field_changed("api_message", c.api_message.toPlainText()))
        self.csv_timer.timeout.connect(self.refresh_csv)

        a = self.activity
        a.stop.clicked.connect(self.stop_run)
        a.pause.clicked.connect(self.toggle_pause)
        a.clear.clicked.connect(self.clear_log)
        a.copy.clicked.connect(self.copy_log)
        a.save.clicked.connect(self.save_log)

        s = self.settings
        s.theme.changed.connect(self.set_theme)
        s.open_profile.clicked.connect(self.open_profile_folder)
        s.copy_profile.clicked.connect(
            lambda: (QGuiApplication.clipboard().setText(str(self.profile_dir)),
                     self.flash(s.copy_profile, "Copied")))
        s.reset.clicked.connect(self.reset_campaign)
        s.check_updates.clicked.connect(self.check_updates)
        s.check_crisp.clicked.connect(self.check_crisp)
        s.install_update.clicked.connect(self.install_update)
        self.updater.checked.connect(self._update_checked)
        self.updater.check_failed.connect(self._update_status)
        self.updater.progress.connect(self._update_status)
        self.updater.installed.connect(self._update_installed)
        self.updater.install_failed.connect(self._update_install_failed)

        cp = self.campaigns_page
        cp.new.clicked.connect(self.new_campaign)
        cp.open_sel.clicked.connect(self.open_campaign)
        cp.table.doubleClicked.connect(lambda _i: self.open_campaign())
        cp.duplicate.clicked.connect(lambda: self._campaign_action(self.campaign_store.duplicate))
        cp.delete.clicked.connect(self.delete_campaign)
        cp.enqueue.clicked.connect(lambda: self._campaign_action(self.campaign_store.enqueue))
        cp.dequeue.clicked.connect(lambda: self._campaign_action(self.campaign_store.dequeue))
        cp.up.clicked.connect(lambda: self._campaign_action(lambda cid: self.campaign_store.move(cid, -1)))
        cp.down.clicked.connect(lambda: self._campaign_action(lambda cid: self.campaign_store.move(cid, 1)))
        cp.run_next.clicked.connect(lambda: self._campaign_action(self.campaign_store.run_next))
        cp.pause.clicked.connect(self.pause_campaign)
        cp.stop.clicked.connect(self.stop_campaign)
        cp.checked.clicked.connect(lambda: self._campaign_action(self.campaign_store.mark_checked))
        cp.run_queue.clicked.connect(self.run_queue)
        cp.schedule.clicked.connect(self.schedule_campaign)
        cp.unschedule.clicked.connect(lambda: self._campaign_action(
            lambda cid: self.campaign_store.unschedule(cid, "Schedule cancelled.")))
        self.schedule_timer = QTimer(self)
        self.schedule_timer.setInterval(30_000)
        self.schedule_timer.timeout.connect(self.check_schedules)
        self.schedule_timer.start()
        cp.stop_queue.clicked.connect(self.queue_ctl.stop_queue)
        cp.table.itemSelectionChanged.connect(self._update_campaign_buttons)
        self.queue_ctl.changed.connect(self.refresh_campaigns)
        self.queue_ctl.message.connect(self._gui_line)
        self.queue_ctl.halted.connect(lambda text: W.inform(self, "Queue stopped", text))
        self.runner.state_changed.connect(lambda _s: self._queue_progress())
        self.runner.line.connect(self._agent_line)
        self.runner.state_changed.connect(self._render_state)
        self.runner.finished.connect(self._run_finished)

    def _load_preferences(self):
        self._loading = True
        values = self.prefs.campaign()
        for key, field in self.campaign.fields().items():
            field.edit.setText(values[key])
        self.campaign.api_message.setPlainText(values.get("api_message", ""))
        self.campaign.ai_enabled.setChecked(values.get("ai_opener") == "true")
        self.campaign.ai_kind.set_value(values.get("ai_kind") or "opener")
        self.campaign.ai_products.setCurrentText(values.get("ai_products") or "Products")
        self._apply_send_mode(values.get("send_mode", "browser"))
        self._show_ai_settings()
        self.campaign.dry.setChecked(True)   # always start safe
        self.campaign.skip_failed.setChecked(False)   # opt-in every launch
        self.campaign.random_delay.setChecked(self.prefs.random_delay())
        tab = self.prefs.sheet_tab()
        if tab:
            self.campaign.sheet_tab.addItem(tab)
        self._apply_source(self.prefs.source())
        sc.delete_old_runs(self.runs_root, days=30)
        self.settings.theme.set_value(self.tm.mode)
        shared = self.prefs.shared()
        for key, field in (("runner_name", self.settings.runner_name), ("claim_batch", self.settings.claim_batch),
                           ("claim_expiry", self.settings.claim_expiry)):
            field.edit.setText(shared[key])
            field.edit.editingFinished.connect(self._save_shared)
        geo = self.prefs.geometry()
        if geo is not None:
            try:
                self.restoreGeometry(geo)
            except Exception:
                pass
        self.settings.profile_path.setText(str(self.profile_dir))
        self.settings.about.set("agent", str(self.runner.script))
        self.settings.about.set("python", sys.executable)
        self.settings.about.set("config", self.prefs._s.fileName())
        self._loading = False
        self.refresh_csv()
        self._update_mode()
        self._render_state(None)
        self._show_crash_recovery()
        self.refresh_history()
        self.settings.parallel.edit.setText(str(self.prefs.parallel()))
        self.settings.parallel.edit.editingFinished.connect(self._save_parallel)
        self._load_api_fields()
        self._load_mail_fields()
        self._load_admin_fields()
        notes = self.campaign_store.restore()
        for n in notes:
            self._gui_line(n)
        self._restore_notes = notes
        self.refresh_campaigns()

    def _show_crash_recovery(self):
        rec = self.prefs.recovery()
        if not rec:
            return
        who = rec.get("email") or "before the first recipient"
        msg = (f"The last run ({rec.get('mode') or 'run'}, started {rec.get('started') or '?'}) did not finish "
               f"normally. It stopped at {who}. Check Crisp before continuing: that email may or may not have "
               f"gone out, and its CSV row may not be marked.")
        self.activity.unconfirmed_banner.set_text(msg)
        self.activity.unconfirmed_banner.show()

    # ============================================================ navigation
    def navigate(self, index: int):
        if not 0 <= index < len(TITLES):
            return
        if index == LISTS:                       # Lists lives in the campaign editor, step 3 Review
            index = EDITOR
            self.campaign.show_step("review")
        self.stack.setCurrentIndex(index)
        self.nav_buttons[NAV_FOR[index]].setChecked(True)
        self._set_title(index)
        if index == SETTINGS:
            self._refresh_account_pills()
            from . import desktop_shortcut as ds
            self.settings.shortcut_status.setText("Shortcut already created." if ds.installed() else "")
            exists = self.profile_dir.exists()
            self.settings.profile_state.setText(
                "Profile exists. Your Crisp login will be reused." if exists
                else "Not created yet. It is created the first time the browser opens.")
        if index == SETTINGS:
            self._load_admin_fields()
        if index == TEAM:
            is_admin = admin_report.is_admin(self._admin_config())
            self.team_page.admin_card.setVisible(is_admin)
            if is_admin and not self.admin_runs_rows.rows:
                self.refresh_admin_usage()
        if index == EDITOR and not self.runner.is_running():
            self.refresh_csv()
        if index == RUNS:
            self.refresh_history()
        if index == RESULTS:
            self.refresh_results()
        if index == EDITOR and self.campaign.step() == "review":
            self.refresh_lists()
        if index == CAMPAIGNS:
            self.refresh_campaigns()
        if index == TEAM:
            self.refresh_team()
            self.team_timer.start()
        else:
            self.team_timer.stop()
        self._refresh_nav_icons()
        self._style_run_button()

    def _lists_visible(self) -> bool:
        return self.stack.currentIndex() == EDITOR and self.campaign.step() == "review"

    def _editor_step_changed(self, step: str):
        if step == "review" and self.stack.currentIndex() == EDITOR:
            if not self.runner.is_running():
                self.refresh_csv()
            self.refresh_lists()

    def make_shortcut(self):
        from . import desktop_shortcut as ds
        try:
            made = ds.install()
        except (RuntimeError, OSError) as exc:
            self.settings.shortcut_status.setText(str(exc))
            return
        self.settings.shortcut_status.setText(f"Done: open Crisp Automation from {ds.where_text()}")
        self._gui_line("Shortcut created: " + ", ".join(str(p) for p in made))

    # ============================================================ import / sync recorded sends
    def import_earlier_sends(self):
        """Choose any list (CSV or Sheet tab) and add the sends it records; optionally keep it synced."""
        v = self.campaign_values()
        name = self._selected_campaign()
        saved = self._saved_campaign_settings(name)
        prefill = results_sync.prefill(name, saved, self.sync_sources.items, v, self.campaign_name(v))
        chosen = import_dialog.ask_source(self, self.tm, prefill, self.results.campaigns(), self._sheet_factory)
        if not chosen:
            return
        keep = chosen.pop("keep", False)
        src = self.sync_sources.add(chosen) if keep else dict(chosen, id="")
        self._run_sync([src], then=None)

    def _saved_campaign_settings(self, name: str) -> dict | None:
        """Settings of the saved campaign whose Results name is `name` (its name, or the
        campaign / subject it records sends under)."""
        key = str(name or "").strip().lower()
        if not key:
            return None
        c = self.campaign_store.by_name(name)
        if c is None:
            c = next((x for x in self.campaign_store.list()
                      if str(x.settings.get("campaign") or x.settings.get("subject") or "").strip().lower() == key),
                     None)
        return dict(c.settings) if c else None

    def sync_now(self):
        """Sync the lists of the campaign chosen on Results (every synced list for All campaigns)."""
        name = self._selected_campaign()
        sources = results_sync.for_campaign(self.sync_sources.items, name)
        if not sources:
            if name:          # this campaign has no synced list yet: choose it now, pre-filled from the campaign
                self.import_earlier_sends()
                return
            W.inform(self, "No synced lists", "Click Import or sync…, choose a list and tick Keep in sync.")
            return
        self._run_sync(sources, then=None)

    def _run_sync(self, sources, then):
        """Read the lists in the background, then show what was added (and continue with `then`)."""
        r = self.results_page
        for b in (r.import_sends, r.sync_now, r.refresh):
            b.setEnabled(False)
        r.sync_info.setText(f"Reading {len(sources)} list(s)…")
        self._after_sync = then

        def work():
            try:
                reports = results_sync.sync(sources, self._sheet_factory, self.history_file)
                self._import_signal.done.emit("sync", reports, None)
            except Exception as exc:  # noqa: BLE001
                self._import_signal.done.emit("sync", None, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _import_read(self, _kind, reports, error):
        r = self.results_page
        for b in (r.import_sends, r.sync_now, r.refresh):
            b.setEnabled(True)
        then, self._after_sync = getattr(self, "_after_sync", None), None
        if error:
            W.inform(self, "Could not sync", error)
            self._render_sync_info()
            return
        for rep in reports:
            if rep.get("id") and not rep["error"]:
                self.sync_sources.mark(rep["id"], rep)
        added = sum(x["added"] for x in reports)
        text = results_sync.report_text(reports)
        self._gui_line("Synced lists: " + text.replace("\n", " · "))
        self.refresh_results()
        names = {x["campaign"] for x in reports if not x["error"]}
        if len(names) == 1 and next(iter(names)) in self.results.campaigns():
            r.campaign.setCurrentText(next(iter(names)))
        self._render_sync_info()
        if then is not None:
            then()
        else:
            W.inform(self, "Imported" if added else "Nothing new", text)

    def _render_sync_info(self):
        r = self.results_page
        items = self.sync_sources.items
        r.sync_now.setVisible(bool(items))
        r.synced.setVisible(bool(items))
        menu = QMenu(r.synced)
        for item in items:
            act = menu.addAction(f"Stop syncing: {results_sync.source_label(item)} → {item.get('campaign')}")
            act.triggered.connect(lambda _c=False, sid=item["id"]: self._remove_sync(sid))
        r.synced.setMenu(menu)
        if not items:
            r.sync_info.setText("")
            return
        parts = []
        for item in items:
            last = item.get("last_synced", "")
            parts.append(f"{results_sync.source_label(item)} → {item.get('campaign')}"
                         + (f" (synced {last[5:16]})" if last else ""))
        r.sync_info.setText("Kept in sync before every refresh: " + "; ".join(parts))

    def _remove_sync(self, sid):
        self.sync_sources.remove(sid)
        self._render_sync_info()

    def _set_title(self, index: int) -> None:
        self.page_title.setText(self._title_for(index))
        self.page_sub.setText(SUBTITLES[index])

    def _title_for(self, index: int) -> str:
        if index == EDITOR:
            c = self.campaign_store.get(self.prefs.editing_campaign())
            return f"Campaign · {c.name}" if c else "New campaign"
        return TITLES[index]

    # ================================================================ theme
    def set_theme(self, mode: str):
        self.prefs.set_theme(mode)
        self.tm.apply(mode)
        self.settings.theme.set_value(mode)

    def toggle_theme(self):
        self.set_theme("light" if self.tm.palette.name == "dark" else "dark")

    def _theme_changed(self, p: Palette):
        self.logo.setPixmap(logo_pixmap(p.accent))
        for b in self.nav_buttons:
            color = p.text if b.isChecked() else p.text_muted
            b.setIcon(icon(b._icon_name, color))
        dark = p.name == "dark"
        self.theme_toggle.setText("Light mode" if dark else "Dark mode")
        self.theme_toggle.setIcon(icon("sun" if dark else "moon", p.text_muted))
        self._style_run_button()
        bar = self.activity.progress
        bar.style().unpolish(bar)
        bar.style().polish(bar)
        self._update_mode()

    def _refresh_nav_icons(self):
        self._theme_changed(self.tm.palette)

    # ============================================================== campaign
    def _field_changed(self, key, value):
        if self._loading:
            return
        self.prefs.set_campaign_value(key, value.strip())
        if key == "csv":
            # A different file has different rows: forget the old range.
            for f in (self.campaign.row_from, self.campaign.row_to):
                f.edit.clear()
        if key in ("sheet_url",):
            self._sheet_preview_key = None
        if key in ("csv", "reference", "row_from", "row_to", "dnc", "sheet_url"):
            self.csv_timer.start()
        self._validate_fields()
        self._update_summary()

    def _dry_toggled(self, _checked):
        self._update_mode()
        self._update_summary()

    def dry_run(self) -> bool:
        return self.campaign.dry.isChecked()

    def campaign_values(self) -> dict:
        values = {k: f.text() for k, f in self.campaign.fields().items()}
        values["skip_failed"] = "true" if self.campaign.skip_failed.isChecked() else "false"
        values["random_delay"] = "true" if self.campaign.random_delay.isChecked() else "false"
        values["source"] = self.source()
        values["sheet_tab"] = self.campaign.sheet_tab.currentText().strip()
        values["data_dir"] = str(self.data_dir)
        values["send_mode"] = self.campaign.send_mode.value() or "browser"
        values["api_message"] = self.campaign.api_message.toPlainText().strip()
        values["api_messages"] = json.dumps(sc.split_messages(values["api_message"]))
        values["api_config"] = str(self.api_config_path)
        values["mail_config"] = str(self.mail_config_path)
        values["admin_config"] = str(self.admin_config_path)
        values["ai_opener"] = "true" if self.campaign.ai_enabled.isChecked() else "false"
        values["ai_kind"] = self.campaign.ai_kind.value() or "opener"
        values["ai_products"] = self.campaign.ai_products.currentText().strip()
        ai_on = values["send_mode"] in TEXT_MODES and values["ai_opener"] == "true"
        values["ai_openers_file"] = (str(self._ai_store(values).path)
                                     if ai_on and values["ai_kind"] != "body" else "")
        values["ai_emails_file"] = (str(self._ai_email_store(values).path)
                                    if ai_on and values["ai_kind"] == "body" else "")
        values.update(self._shared_values())
        return values

    # ============================================================ AI opening lines
    def _ai_store(self, v: dict | None = None):
        v = v or self.campaign_values()
        return ai_openers.OpenerStore(self.data_dir / "ai_openers", self.campaign_name(v))

    def _ai_email_store(self, v: dict | None = None):
        v = v or self.campaign_values()
        return ai_emails.EmailStore(self.data_dir / "ai_emails", self.campaign_name(v))

    def _ai_body_mode(self, v: dict | None = None) -> bool:
        v = v or {"send_mode": self.campaign.send_mode.value(),
                  "ai_opener": "true" if self.campaign.ai_enabled.isChecked() else "false",
                  "ai_kind": self.campaign.ai_kind.value()}
        return v.get("send_mode") in TEXT_MODES and v.get("ai_opener") == "true" and v.get("ai_kind") == "body"

    def _ai_kind_changed(self, kind):
        self._field_changed("ai_kind", kind or "opener")
        self._show_ai_kind()
        self._ai_refresh_status()
        if self._lists_visible():
            self.refresh_lists()

    def _show_ai_kind(self):
        c = self.campaign
        on = c.ai_enabled.isChecked()
        c.ai_kind_row.setVisible(on)
        body = c.ai_kind.value() == "body"
        c.ai_products_label.setVisible(on and body)
        c.ai_products.setVisible(on and body)

    def generate_ai(self):
        return self.generate_ai_emails() if self._ai_body_mode() else self.generate_ai_openers()

    def _read_grid(self, v: dict, tab: str = ""):
        """The campaign's list (or another tab / CSV file) as a grid of cells (worker thread)."""
        target = tab or (v.get("sheet_tab") if v.get("source") == "sheet" else v.get("csv"))
        if target and str(target).lower().endswith(".csv"):
            return ai_emails.grid_from_csv(target)
        if v.get("source") == "sheet":
            src = ss.SheetSource(v.get("sheet_url", ""), target, v.get("google_key", "")).connect()
            src.download()
            return src.grid
        return ai_emails.grid_from_csv(target)

    def generate_ai_emails(self):
        c = self.campaign
        if self._ai_busy:
            return
        self.refresh_csv()
        people = self._ai_recipients()
        if not people:
            W.inform(self, "Nothing to write", "No recipients would be sent right now (check the list).")
            return
        problem = ai_openers.not_ready()
        if problem:
            W.inform(self, "AI provider not set up", problem)
            return
        v = self.campaign_values()
        products_tab = v.get("ai_products", "")
        if not products_tab:
            W.inform(self, "Choose the Products tab", "Pick the tab (or CSV file) that lists your plugins, "
                     "prices, offers and links. The AI may only offer what is in it.")
            return
        store = self._ai_email_store(v)
        todo = [(e, n) for e, n in people if not store.get(e)]
        if not todo:
            if not W.ask(self, "All emails are written", "Write them all again? Emails you approved are kept.",
                         confirm="Write again"):
                return
            todo = people
        ai = ai_openers.load_settings()
        pname = ai_openers.provider_name(ai)
        cost = (f"about US${max(0.01, len(todo) * ai_emails.COST_PER_RECIPIENT):.2f} on your Anthropic account "
                "(rough)" if ai["provider"] == "anthropic" else f"set by {pname} (free tiers have rate limits)")
        if not W.ask(self, f"Write {len(todo)} personal email(s) with {pname}?",
                     "The AI receives your subject and message, your Products tab, and per person a first name, "
                     "the company from the email domain and the columns of their row (plugins, plan, spend ...), "
                     "never the email address. Every email is checked; flagged ones wait for you in step 3 Review and "
                     "are not sent until you approve them.",
                     details=[("Provider", pname), ("Model", ai_openers.current_model(ai)),
                              ("Products", products_tab), ("Recipients", str(len(todo))), ("Cost", cost)],
                     confirm="Write emails"):
            return
        self._ai_busy = True
        c.ai_generate.setEnabled(False)
        c.ai_status.setText(f"Writing emails… 0 of {len(todo)}")
        subject, message = v["subject"], sc.split_messages(v["api_message"])[0] if v["api_message"] else ""

        def work():
            try:
                index, _headers = pz.build_index(self._read_grid(v))
                products = ai_emails.products_from_grid(self._read_grid(v, products_tab))
                if not products:
                    raise ValueError(f"The Products tab '{products_tab}' is empty or was not found.")
                result = ai_emails.generate(todo, index, products, subject, message,
                                            progress=lambda d, t: self._ai_signal.progress.emit(d, t))
                self._ai_signal.done.emit(dict(result, _kind="body"), "")
            except Exception as exc:  # noqa: BLE001
                self._ai_signal.done.emit({"_kind": "body"}, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _ai_recipients(self) -> list:
        return [(p["email"], p["name"]) for p in self.stats.plan if p.get("send") and p.get("email")]

    def _ai_text(self, v: dict) -> str:
        """Line for the live confirmation: how many AI opening lines are ready."""
        if v.get("send_mode") not in TEXT_MODES or v.get("ai_opener") != "true":
            return ""
        if self._ai_body_mode(v):
            emails = [e for e, _n in self._ai_recipients()]
            ready, look, missing = self._ai_email_store(v).counts(emails)
            return (f"AI emails: {ready} ready and sent; {look + missing} skipped (need a look or not written)\n")
        store = self._ai_store(v)
        emails = [e for e, _n in self._ai_recipients()]
        ready, look, missing = store.counts(emails)
        sample = next((store.get(e) for e in emails if store.get(e)), "")
        return (f"AI opening lines: {ready} ready, {look} need a look, {missing} missing (sent without one)"
                + (f". Example: “{sample[:120]}”" if sample else "") + "\n")

    def _ai_refresh_status(self):
        c = self.campaign
        if not c.ai_box.isVisibleTo(c) and c.send_mode.value() not in TEXT_MODES:
            return
        on = c.ai_enabled.isChecked()
        self._show_ai_kind()
        c.ai_generate.setEnabled(on and not self._ai_busy)
        c.ai_review.setEnabled(on)
        if not on:
            c.ai_status.setText("")
            return
        problem = ai_openers.not_ready()
        if problem:
            c.ai_status.setText(problem)
            return
        emails = [e for e, _n in self._ai_recipients()]
        if self._ai_body_mode():
            ready, look, missing = self._ai_email_store().counts(emails)
            hint = ("" if "{ai_email}" in c.api_message.toPlainText()
                    else " Each email goes after the greeting (or where you put {ai_email}).")
            c.ai_status.setText(f"{ready} ready, {look} need a look (step 3 Review), {missing} not written of "
                                f"{len(emails)} recipients. Only ready ones are sent." + hint)
            return
        ready, look, missing = self._ai_store().counts(emails)
        hint = "" if "{ai_opener}" in c.api_message.toPlainText() else " Goes after the greeting (or use {ai_opener})."
        c.ai_status.setText(f"{ready} ready, {look} need a look, {missing} missing of {len(emails)} recipients."
                            + hint)

    def generate_ai_openers(self):
        c = self.campaign
        if self._ai_busy:
            return
        self.refresh_csv()
        people = self._ai_recipients()
        if not people:
            W.inform(self, "Nothing to write", "No recipients would be sent right now (check the list).")
            return
        problem = ai_openers.not_ready()
        if problem:
            W.inform(self, "AI provider not set up", problem)
            return
        store = self._ai_store()
        todo = [(e, n) for e, n in people if not store.get(e)]
        redo = False
        if not todo:
            redo = W.ask(self, "All lines are written", "Write them all again? Lines you edited are kept.",
                         confirm="Write again")
            if not redo:
                return
            todo = people
        v = self.campaign_values()
        ai = ai_openers.load_settings()
        pname = ai_openers.provider_name(ai)
        if ai["provider"] == "anthropic":
            cost = f"about US${max(0.01, len(todo) * ai_openers.COST_PER_RECIPIENT):.2f} on your Anthropic account"
        else:
            cost = f"set by {pname} (free tiers have rate limits)"
        if not W.ask(self, f"Write {len(todo)} opening line(s) with {pname}?",
                     "The AI receives your subject and message, and per person only a first name and the company "
                     "from the email domain (not the email address). You review the lines in step 3 Review before sending.",
                     details=[("Provider", pname), ("Model", ai_openers.current_model(ai)),
                              ("Recipients", str(len(todo))), ("Cost", cost)],
                     confirm="Write lines"):
            return
        self._ai_busy = True
        c.ai_generate.setEnabled(False)
        c.ai_status.setText(f"Writing opening lines… 0 of {len(todo)}")
        subject, message = v["subject"], v["api_message"]

        def work():
            try:
                result = ai_openers.generate(todo, subject, message,
                                             progress=lambda d, t: self._ai_signal.progress.emit(d, t))
                self._ai_signal.done.emit(result, "")
            except Exception as exc:  # noqa: BLE001
                self._ai_signal.done.emit({}, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _ai_generated(self, result, error):
        self._ai_busy = False
        errors = list(result.pop("_errors", [])) if isinstance(result, dict) else []
        if error:
            errors.append(error)
        body = isinstance(result, dict) and result.pop("_kind", "") == "body"
        if body:
            n = self._ai_email_store().merge(result or {})
            look = sum(1 for k, x in (result or {}).items() if not k.startswith("_") and x.get("check"))
            self._gui_line(f"AI emails: {n} written, {look} need a look in step 3 Review."
                           + (f" {'; '.join(errors)}" if errors else ""))
        else:
            n = self._ai_store().merge(result or {})
            self._gui_line(f"AI opening lines: {n} written." + (f" {'; '.join(errors)}" if errors else ""))
        self._ai_refresh_status()
        if errors:
            W.inform(self, "Some lines were not written", "\n".join(errors[:6]))
        if self._lists_visible():
            self.refresh_lists()

    def _edit_ai_line(self, index):
        v = self.campaign_values()
        if v.get("send_mode") not in TEXT_MODES or v.get("ai_opener") != "true":
            return
        row = self.list_rows.rows[index.row()] if index.row() < len(self.list_rows.rows) else None
        if not row or not row[1]:
            return
        email = row[1]
        if self._ai_body_mode(v):
            estore = self._ai_email_store(v)
            item = estore.item(email)
            text = ai_emails.edit_email(self, email, item.get("body", ""),
                                        "" if ai_emails.ready(item) else item.get("check", ""))
            if text is None:
                return
            estore.approve(email, text)
            self.refresh_lists()
            self._ai_refresh_status()
            return
        store = self._ai_store(v)
        text = ai_openers.edit_line(self, email, store.get(email))
        if text is None:
            return
        store.edit(email, text)
        self.refresh_lists()
        self._ai_refresh_status()

    def _ai_form(self) -> dict:
        s = self.settings
        pid = s.ai_provider.currentData() or "anthropic"
        return {"provider": pid, "api_key": s.ai_key.text(), "model": s.ai_model.text(),
                "base_url": s.ai_base_url.text().rstrip("/") if pid == "custom" else ""}

    def _show_ai_settings(self):
        s, ai = self.settings, ai_openers.load_settings()
        s.ai_provider.blockSignals(True)
        s.ai_provider.setCurrentIndex(max(0, s.ai_provider.findData(ai["provider"])))
        s.ai_provider.blockSignals(False)
        s.ai_key.edit.setText(ai["api_key"])
        s.ai_model.edit.setText(ai_openers.current_model(ai))
        s.ai_base_url.edit.setText(ai["base_url"])
        self._ai_provider_changed(keep=True)
        s.ai_key_status.setText(f"Saved: {ai_openers.provider_name(ai)}." if not ai_openers.not_ready(ai) else "")

    def _ai_provider_changed(self, keep: bool = False):
        s = self.settings
        pid = s.ai_provider.currentData() or "anthropic"
        _name, _url, needs_key, where = ai_openers.PROVIDERS[pid]
        s.ai_provider_help.setText(f"Key: {where}." if needs_key else f"No key needed: {where}.")
        s.ai_key.title.setText("API key" if needs_key else "API key (optional)")
        s.ai_base_url.setVisible(pid == "custom")
        s.ai_models.setVisible(False)
        if not keep:   # a new provider: its own model list, not the old provider's model
            s.ai_model.edit.setText(ai_openers.MODEL if pid == "anthropic" else "")
            s.ai_key_status.setText("")

    def load_ai_models(self):
        s, form = self.settings, self._ai_form()
        s.ai_load_models.setEnabled(False)
        s.ai_key_status.setText(f"Loading models from {ai_openers.provider_name(form)}…")

        def work():
            try:
                self._ai_key_signal.done.emit("models", ai_openers.list_models(form), None)
            except Exception as exc:  # noqa: BLE001
                self._ai_key_signal.done.emit("models", None, f"{type(exc).__name__}: {exc}"[:200])
        threading.Thread(target=work, daemon=True).start()

    def save_ai_key(self):
        s, form = self.settings, self._ai_form()
        problem = ai_openers.not_ready(form)
        if problem and "Settings > AI >" not in problem:
            s.ai_key_status.setText(problem.replace(": Settings > AI.", "."))
            return
        ai_openers.save_settings(**form)
        s.ai_save.setEnabled(False)
        s.ai_key_status.setText(f"Testing with {ai_openers.provider_name(form)}…")

        def work():
            try:
                self._ai_key_signal.done.emit("ai", ai_openers.test_connection(form), None)
            except Exception as exc:  # noqa: BLE001
                self._ai_key_signal.done.emit("ai", None, f"{type(exc).__name__}: {exc}"[:200])
        threading.Thread(target=work, daemon=True).start()

    def _ai_key_tested(self, kind, result, error):
        s = self.settings
        if kind == "models":
            s.ai_load_models.setEnabled(True)
            if error:
                s.ai_key_status.setText(f"Could not load models: {error}")
                return
            s.ai_models.clear()
            s.ai_models.addItems(result or [])
            s.ai_models.setVisible(bool(result))
            if s.ai_model.text() in (result or []):
                s.ai_models.setCurrentText(s.ai_model.text())
            s.ai_key_status.setText(f"{len(result or [])} models. Pick one, then Save and test.")
            return
        s.ai_save.setEnabled(True)
        s.ai_key_status.setText(f"Saved, but the test failed: {error}" if error else str(result))
        self._ai_refresh_status()
        self._refresh_account_pills()

    def remove_ai_key(self):
        name = ai_openers.provider_name()
        if not W.ask(self, f"Remove the {name} settings from this computer?",
                     "Generated lines stay. Revoke the key at the provider if you no longer need it.",
                     confirm="Remove"):
            return
        ai_openers.config_path().unlink(missing_ok=True)
        self.settings.ai_key.edit.clear()
        self._show_ai_settings()
        self.settings.ai_key_status.setText("Removed.")
        self._ai_refresh_status()

    def _send_mode_changed(self, mode):
        if not self._loading:
            self.prefs.set_campaign_value("send_mode", mode or "browser")
        self._apply_send_mode(mode)
        self._validate_fields()
        self._update_summary()

    def _apply_send_mode(self, mode):
        c = self.campaign
        api = mode in TEXT_MODES
        c.send_mode.set_value(mode if api else "browser")
        c.versions.set_api(api)
        for w in (c.api_message_label, c.api_message, c.api_message_help, c.ai_box):
            w.setVisible(api)
        c.api_message.set_html_allowed(mode == "email")      # the Crisp API sends text, not HTML
        self._ai_refresh_status()

    @staticmethod
    def _shortcut_text(v: dict) -> str:
        if v.get("send_mode") in TEXT_MODES:
            texts = sc.split_messages(v.get("api_message", ""))
            first = (texts[0] if texts else "").replace("\n", " ")
            head = ("Send with: your email account (no browser)" if v.get("send_mode") == "email"
                    else "Send with: Crisp API (no browser)")
            if len(texts) > 1:
                labels = " / ".join(lab for _n, lab in sc.api_variants(v.get("api_message", ""),
                                                                         v.get("shortcut_version", "")))
                return f"{head} · A/B test, {len(texts)} message versions: {labels}"
            return f"{head} · message: “{first[:80]}{'…' if len(first) > 80 else ''}”"
        try:
            variants, subjects = sc.ab_plan(v.get("shortcut", ""), v.get("shortcut_version", ""), v.get("subject", ""))
        except ValueError:
            return f"Shortcut: {v.get('shortcut', '')}"
        if len(variants) == 1:
            return f"Shortcut: {variants[0][0]}"
        if len(set(subjects)) > 1:
            return "A/B test, split evenly: " + " / ".join(f"{n} + “{s}” ({lab})"
                                                           for (n, lab), s in zip(variants, subjects))
        return "A/B test, split evenly: " + " / ".join(f"{n} ({lab})" for n, lab in variants)

    def _allow_resend_changed(self, on: bool):
        self.prefs.set_allow_resend(on)
        self.refresh_csv()

    def _shared_values(self) -> dict:
        s = self.settings
        out = {"runner_name": s.runner_name.text(),
               "allow_resend": "true" if s.allow_resend.isChecked() else "false"}
        for key, field, default, low, high in (("claim_batch", s.claim_batch, 10, 1, 100),
                                               ("claim_expiry", s.claim_expiry, 5, 2, 120)):
            try:
                value = min(high, max(low, int(field.text())))
            except ValueError:
                value = default
            out[key] = str(value)
        return out

    def _save_shared(self):
        for key, value in self._shared_values().items():
            self.prefs.set_shared(key, value)

    # ============================================================ Google Sheet
    def source(self) -> str:
        return self.campaign.source.value() or "csv"

    def _apply_source(self, value: str):
        c = self.campaign
        c.source.set_value(value)
        c.csv_box.setVisible(value == "csv")
        c.sheet_box.setVisible(value == "sheet")

    def _source_changed(self, value: str):
        self.prefs.set_source(value)
        self._apply_source(value)
        self.refresh_csv()

    def _sheet_tab_changed(self, value: str):
        if not self._loading:
            self.prefs.set_sheet_tab(value.strip())
            self.refresh_csv()

    def browse_key(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose the service-account key", str(Path.home()),
                                              "JSON key (*.json);;All files (*)")
        if path:
            self.campaign.google_key.edit.setText(path)

    def _sheet_factory(self, url: str, tab: str, key: str):
        return ss.SheetSource(url, tab, key).connect()

    def _sheet_inputs(self):
        """(url, key, tab) if the link and key look right, else None (errors shown on the fields)."""
        c = self.campaign
        problem = ss.key_problem(c.google_key.text(), ROOT)
        if problem:
            c.google_key.set_state("error", problem)
            c.sheet_info.setText(problem)
            return None
        try:
            ss.sheet_id(c.sheet_url.text())
        except ss.SheetError as exc:
            c.sheet_url.set_state("error", str(exc))
            c.sheet_info.setText(str(exc))
            return None
        return c.sheet_url.text(), c.google_key.text(), c.sheet_tab.currentText().strip()

    def _run_sheet_job(self, kind: str, job) -> bool:
        """Google calls run in a background thread so the window never freezes."""
        if self._sheet_busy:
            return False
        self._sheet_busy = True
        c = self.campaign
        for b in (c.load_tabs, c.test_sheet):
            b.setEnabled(False)
        c.test_sheet.setText("Connecting…")
        c.sheet_info.setText("Connecting to Google… (this can take up to 30 seconds)")

        def work():
            try:
                result, error = job(), None
            except ss.SheetError as exc:
                result, error = None, str(exc)
            except Exception as exc:  # noqa: BLE001
                result, error = None, ss.describe(exc)
            self._sheet_signal.done.emit(kind, result, error)
        threading.Thread(target=work, daemon=True).start()
        return True

    def _sheet_job_done(self, kind: str, result, error):
        self._sheet_busy = False
        c = self.campaign
        for b in (c.load_tabs, c.test_sheet):
            b.setEnabled(True)
        c.test_sheet.setText("Test connection")
        if error:
            c.sheet_info.setText(error)
            return
        tabs, tab, sheet, rows = result
        combo = c.sheet_tab
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(tabs)
        if tab in tabs:
            combo.setCurrentText(tab)
        combo.blockSignals(False)
        products = c.ai_products.currentText()
        c.ai_products.blockSignals(True)
        c.ai_products.clear()
        c.ai_products.addItems(tabs)
        c.ai_products.setCurrentText(products or ("Products" if "Products" in tabs else ""))
        c.ai_products.blockSignals(False)
        self._sheet_tab_changed(combo.currentText())
        if kind == "tabs":
            c.sheet_info.setText(f"{len(tabs)} tab(s) found. Choose one, then click Test connection.")
            return
        self._sheet_preview_key = (c.sheet_url.text(), tab)
        pending = ss.PendingQueue(self.data_dir / "sheet_cache" / "pending.json").for_sheet(sheet, tab)
        self.refresh_csv()
        note = f" {len(pending)} earlier result(s) still waiting to be written to the Sheet." if pending else ""
        c.sheet_info.setText(
            f"Connected as {ss.service_account_email(c.google_key.text())}. "
            f"Tab '{tab}': {self.stats.preview() if self.stats.ok else self.stats.error}.{note}")

    def load_sheet_tabs(self):
        inputs = self._sheet_inputs()
        if inputs is None:
            return
        url, key, tab = inputs

        def job():
            tabs = self._sheet_factory(url, "", key).tabs()
            return tabs, tab, "", 0
        self._run_sheet_job("tabs", job)

    def _sheet_preview_path(self) -> Path:
        return self.data_dir / "sheet_cache" / "preview.csv"

    def _sheet_shared_path(self) -> Path:
        return self.data_dir / "sheet_cache" / "preview_shared.json"

    def _auto_read_sheet(self, v: dict) -> bool:
        """The link and key are saved: read the Sheet on its own (at launch, on opening a campaign, on
        choosing a tab) instead of waiting for Test connection. Each link + tab is tried once; after a
        failure the message stays and Test connection tries again."""
        c = self.campaign
        runner = getattr(self, "runner", None)
        if self._sheet_busy or getattr(self, "_loading", False) or (runner and runner.is_running()):
            return False
        url, key, tab = c.sheet_url.text(), c.google_key.text(), c.sheet_tab.currentText().strip()
        if not url or not key or ss.key_problem(key, ROOT):
            return False
        try:
            ss.sheet_id(url)
        except ss.SheetError:
            return False
        if (url, tab, key) == self._sheet_auto_tried:
            return False
        self._sheet_auto_tried = (url, tab, key)
        self.test_sheet()
        return self._sheet_busy

    def test_sheet(self):
        """Connect, list tabs (pick the first if none chosen), download, show
        '120 rows, 45 eligible, 3 duplicates'. Runs in the background."""
        inputs = self._sheet_inputs()
        if inputs is None:
            return
        url, key, tab = inputs
        preview = self._sheet_preview_path()

        def job():
            src = self._sheet_factory(url, tab, key)
            tabs = src.tabs()
            chosen = tab if tab in tabs else (tabs[0] if tabs else "")
            if not chosen:
                raise ss.SheetError("The Sheet has no tabs.")
            src.tab, src.ws = chosen, None
            rows, header = src.download()
            ss.SheetSource.write_local(preview, rows, header)
            import claims
            shared = self._sheet_shared_path()
            shared.write_text(json.dumps(claims.read_raw(src)), encoding="utf-8")
            return tabs, chosen, src.id, len(rows)
        self._run_sheet_job("test", job)

    def browse_dnc(self):
        current = self.campaign.dnc.text() or self.campaign.csv.text()
        start = str(Path(current).expanduser().parent) if current else str(Path.home())
        if not Path(start).is_dir():
            start = str(Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "Choose do-not-contact list", start,
                                              "CSV or text (*.csv *.txt);;All files (*)")
        if path:
            self.campaign.dnc.edit.setText(path)
            self.refresh_csv()

    def browse_csv(self):
        current = self.campaign.csv.text()
        start = str(Path(current).expanduser().parent) if current else str(Path.home())
        if not Path(start).is_dir():
            start = str(Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "Choose recipient CSV", start,
                                              "CSV files (*.csv);;All files (*)")
        if path:
            self.campaign.csv.edit.setText(path)
            self.refresh_csv()

    def refresh_csv(self):
        self.csv_timer.stop()
        v = self.campaign_values()
        path = v["csv"]
        if self.source() == "sheet":
            fresh = getattr(self, "_sheet_preview_key", None) == (v["sheet_url"], v["sheet_tab"])
            path = str(self._sheet_preview_path()) if fresh and self._sheet_preview_path().exists() else ""
        shared = str(self._sheet_shared_path()) if self.source() == "sheet" and path else ""
        self.stats = read_stats(path, v["reference"], v["row_from"], v["row_to"], v["dnc"],
                                history_file=str(self.history_file), campaign=self.campaign_name(v),
                                recent_days=sc.recent_days_value(v.get("recent_days")), shared_file=shared,
                                claim_expiry=v.get("claim_expiry") or 5,
                                allow_resend=self.settings.allow_resend.isChecked())
        if self.source() == "sheet" and not path:
            self.stats.error = ("Reading the Sheet…" if self._auto_read_sheet(v)
                                else "Click Test connection to read the Sheet.")
        self._validate_fields()
        self._update_metrics()
        self._update_summary()
        self._update_mode()

    def _validate_fields(self) -> bool:
        c = self.campaign
        ok = True
        st = self.stats
        for f in (c.row_from, c.row_to):
            f.set_state("help")
        sheet = self.source() == "sheet"
        target = c.sheet_url if sheet else c.csv
        if sheet:
            c.csv.set_state("help")
            problem = ss.key_problem(c.google_key.text(), ROOT)
            c.google_key.set_state("error", problem) if problem else c.google_key.set_state("help")
            ok = ok and not problem
            if ss.is_internal_tab(c.sheet_tab.currentText()):          # e.g. _crisp_claims: the app's own log
                c.sheet_url.set_state("error", ss.internal_tab_problem(c.sheet_tab.currentText()))
                return False
        if st.ok and st.range_error:
            target.set_state("ok", f"{st.total} rows in the file")
            field = c.row_from if st.range_error_field == "from" else c.row_to
            field.set_state("error", st.range_error)
            ok = False
        elif st.ok:
            text = st.preview()
            if st.recent or st.campaign_sent:
                text += "\nSee who and when: Preview rows…"
            if st.invalid_rows:
                shown = "; ".join(f"row {n}: {e or '(blank)'} ({why})" for n, e, why in st.invalid_rows[:3])
                more = f" and {len(st.invalid_rows) - 3} more" if len(st.invalid_rows) > 3 else ""
                text += f"\nInvalid (will be skipped): {shown}{more}"
            target.set_state("ok", text)
        else:
            target.set_state("error", st.error)
            ok = False
        if st.dnc_error:
            c.dnc.set_state("error", st.dnc_error)
            ok = False
        else:
            c.dnc.set_state("help")
        for f in (c.max_skips, c.max_fails_in_row):
            f.set_state("help")
        for f, check in ((c.send_window, sc.parse_window),
                         (c.start_at, lambda t: sc.parse_hhmm(t) if t else None)):
            try:
                check(f.text())
                f.set_state("help")
            except ValueError as exc:
                f.set_state("error", str(exc))
                ok = False
        if c.start_at.text() and ok:
            try:
                when = sc.next_occurrence(c.start_at.text())
                day = "today" if when.date() == sc.now_dhaka().date() else "tomorrow"
                c.start_at.set_state("ok", f"Starts {day} at {when:%H:%M} Dhaka time.")
            except ValueError:
                pass
        c.retry_failed.setEnabled(st.ok and not st.range_error and st.retry_candidates > 0
                                  and not self.runner.is_running())
        c.retry_failed.setText(f"Retry failed only ({st.retry_candidates})" if st.retry_candidates
                               else "Retry failed only")
        api = c.send_mode.value() in TEXT_MODES
        email_mode = c.send_mode.value() == "email"      # no Crisp segment for your own email
        missing_account = api and (not mail_sender.configured(mail_sender.load_config(self.mail_config_path))
                                   if email_mode else not crisp_api.configured(self._api_config()))
        c.send_setup_hint.setText("My email isn't set up" if email_mode else "Crisp API isn't set up")
        c.send_setup_hint.setVisible(bool(missing_account))
        c.send_setup.setVisible(bool(missing_account))
        for key in ("subject",) + (() if email_mode else ("segment",)) + (() if api else ("shortcut",)):
            f = c.fields()[key]
            if not f.text():
                f.set_state("error", "Required.")
                ok = False
            else:
                f.set_state("help")
        if api:
            c.shortcut.set_state("help")
            texts = sc.split_messages(c.api_message.toPlainText())
            problem = ""
            if not texts:
                problem = "Type the message text for the Crisp API."
            elif missing_account:
                problem = ("Your email account isn't set up yet: click Set up next to Send with."
                           if email_mode else "The Crisp API token isn't saved yet: click Set up next to Send with.")
            elif email_mode and mail_sender.problem(mail_sender.load_config(self.mail_config_path)):
                problem = mail_sender.problem(mail_sender.load_config(self.mail_config_path))
            elif not email_mode and not crisp_api.configured(self._api_config()):
                problem = "Save the Crisp API token first: Settings > Crisp API."
            else:
                try:
                    variants = sc.api_variants(c.api_message.toPlainText(), c.shortcut_version.text())
                    c.shortcut_version.set_state("help")
                    if len(variants) > 1:
                        c.shortcut_version.set_state("ok", f"A/B test: {len(variants)} message versions, split "
                                                     "evenly: " + " · ".join(lab for _n, lab in variants))
                except ValueError as exc:
                    c.shortcut_version.set_state("error", str(exc))
                    ok = False
            c.api_message_help.setObjectName("fieldError" if problem else "fieldHelp")
            c.api_message_help.setText(problem or ("Insert field adds each person's name or data from their row. "
                                                   "+ Version adds an A/B version: recipients are split evenly."
                                                   + (" HTML: paste a full email's code." if email_mode else "")))
            c.api_message_help.style().unpolish(c.api_message_help)
            c.api_message_help.style().polish(c.api_message_help)
            ok = ok and not problem
        elif c.shortcut.text():
            try:
                variants, subjects = sc.ab_plan(c.shortcut.text(), c.shortcut_version.text(), c.subject.text())
                c.shortcut_version.set_state("help")
                if len(set(subjects)) > 1:
                    c.subject.set_state("ok", f"A/B test: {len(subjects)} subjects, split evenly: "
                                        + " · ".join(f"{s} ({lab})" for (_n, lab), s in zip(variants, subjects)))
                elif len(variants) > 1:
                    c.shortcut.set_state("ok", f"A/B test: {len(variants)} shortcuts, split evenly: "
                                         + " · ".join(f"{n} ({lab})" for n, lab in variants))
            except ValueError as exc:
                target = (c.shortcut_version if "label" in str(exc)
                          else c.subject if "subject" in str(exc) else c.shortcut)
                target.set_state("error", str(exc))
                ok = False
        if not c.reference.text():
            c.reference.set_state("help", "Empty: only rows with an empty Reference column are sent.")
        else:
            c.reference.set_state("help")
        c.recent_rule.set_count(st.recent if st.ok else 0, st.recent_days)
        c.versions.mirror()
        return ok

    def reset_campaign(self):
        if self.runner.is_running():
            return
        if not W.ask(self, "Reset campaign fields?",
                     "The CSV path, subject, shortcut, segment and reference go back to their original values. "
                     "Your CSV file itself is not changed.", confirm="Reset"):
            return
        values = self.prefs.reset_campaign()
        self._loading = True
        for key, field in self.campaign.fields().items():
            field.edit.setText(values[key])
        self._loading = False
        self.refresh_csv()

    def _update_mode(self):
        c = self.campaign
        dry = self.dry_run()
        p = self.tm.palette
        self.mode_switch.set_value("dry" if dry else "live")
        live_seg = self.mode_switch.buttons["live"]
        live_seg.setStyleSheet("" if dry else f"color: {p.danger}; font-weight: 600;")
        if dry:
            self.mode_label.setText("Dry Run")
            self.mode_label.setStyleSheet(f"color: {p.text};")
            self.mode_icon.setPixmap(icon("check", p.text_muted).pixmap(16, 16))
            self.mode_box.setToolTip("Dry Run is on: runs check everything but send nothing.")
        else:
            self.mode_label.setText("LIVE")
            self.mode_label.setStyleSheet(f"color: {p.danger}; font-weight: 600;")
            self.mode_icon.setPixmap(icon("alert", p.danger).pixmap(16, 16))
            self.mode_box.setToolTip("Dry Run is off: runs send real emails (you confirm first).")
        if hasattr(self, "campaigns_page"):
            self.refresh_campaigns()
        if dry:
            c.mode_banner.hide()
        else:
            n = self.stats.eligible if self.stats.ok else 0
            c.mode_banner.set_text(
                f"Dry Run is off. Starting will send real emails to {n} recipient{'s' if n != 1 else ''}. "
                "You'll be asked to confirm first.")
            c.mode_banner.show()
        self._style_run_button()

    def _style_run_button(self):
        running = self.runner.is_running()
        state = self.runner.state
        p = self.tm.palette
        b = self.run_button
        if running:
            stopping = state is not None and state.phase == rs.STOPPING
            b.setText("Force stop" if stopping else "Stop")
            b.setObjectName("dangerOutline")
            b.setIcon(icon("stop", p.danger))
        else:
            dry = self.dry_run()
            b.setText("Start dry run" if dry else "Start sending")
            b.setObjectName("primary" if dry else "danger")
            b.setIcon(icon("play" if dry else "send", p.accent_text))
        b.style().unpolish(b)
        b.style().polish(b)
        b.setVisible(running or self.stack.currentIndex() in RUN_BUTTON_PAGES)
        editing = self.campaign_store.get(self.prefs.editing_campaign())
        b.setToolTip("" if running else f"Starts the campaign open in the editor"
                     + (f": '{editing.name}'" if editing else "") + ".")
        c = self.campaign.start
        busy = running or self.queue_ctl.busy()
        alongside = busy and not self._editor_view_only()      # another campaign is sending
        c.setText("Run this one too" if alongside else b.text() if not running else "Running…")
        c.setToolTip("Starts this campaign at the same time, in its own Chromium window." if alongside else "")
        c.setEnabled(alongside or not running)
        c.setObjectName("primary" if (alongside or running) else b.objectName())
        c.setIcon(icon("play" if self.dry_run() else "send", p.accent_text))
        c.style().unpolish(c)
        c.style().polish(c)

    # ============================================================ editor metrics
    def _update_metrics(self):
        d = self.campaign
        st = self.stats
        if st.ok:
            ref = self.campaign.reference.text() or "(empty)"
            if st.range_set and not st.range_error:
                d.m_total.set(st.total, f"Using rows {st.range_from}–{st.range_to}")
                d.m_eligible.set(st.eligible, f"Rows {st.range_from}–{st.range_to}, reference “{ref}”")
            else:
                d.m_total.set(st.total, f"{st.marked_sent} marked sent in CSV" if not st.range_error
                              else "Row range is invalid")
                d.m_eligible.set(st.eligible, f"Reference “{ref}”, not yet sent")
            d.csv_banner.hide()
        else:
            d.m_total.set("—", "CSV not loaded")
            d.m_eligible.set("—", "")
            d.csv_banner.set_text(f"Recipient list problem: {st.error}")
            d.csv_banner.show()
        self._update_run_metrics()

    def _update_run_metrics(self):
        """Sent/Failed come only from what the agent reported."""
        d = self.campaign
        s = self.runner.state or self.last_state
        if s is not None:
            scope = "this run" if self.runner.is_running() else "last run"
            if s.dry_run:
                d.m_sent.set(0, f"Dry run: {s.completed} passed, none sent")
            else:
                d.m_sent.set(s.sent_confirmed, f"Confirmed by Crisp, {scope}")
            d.m_failed.set(s.failed, "Details on the Run page" if s.failed or s.last_error else f"In the {scope}")
            self._add_sent7()
            return
        last = self.prefs.last_run()
        if last:
            when = last.get("finished_at", "")
            if last.get("mode") == "dry":
                d.m_sent.set(0, f"Last run ({when}) was a dry run")
            else:
                d.m_sent.set(last.get("sent", 0), f"Confirmed by Crisp, last run {when}")
            d.m_failed.set(last.get("failed", 0), f"Last run {when}")
        else:
            d.m_sent.set(0, "No runs yet")
            d.m_failed.set(0, "No runs yet")
        self._add_sent7()

    def _add_sent7(self):
        if self._sent7:
            m = self.campaign.m_sent
            current = m.caption.text()
            note = f"{self._sent7} in the last 7 days"
            if note not in current:
                text = f"{current} · {note}" if current else note
                m.caption.setText(text)
                m.caption.setToolTip(text)

    def _update_summary(self):
        last = self.prefs.last_run()
        if last:
            mode = "Dry run" if last.get("mode") == "dry" else "Real run"
            outcome = str(last.get("outcome", "")).capitalize()
            self.activity.last_run.setText(
                f"Last run: {mode}, {outcome.lower()} at {last.get('finished_at')}. "
                f"{last.get('completed')} completed, {last.get('failed')} failed.")
        else:
            self.activity.last_run.setText("No runs yet. Open a campaign and start a dry run.")
        if self.stack.currentIndex() == EDITOR:
            self._set_title(EDITOR)
        if self._lists_visible():
            self.refresh_lists()

    # ================================================================== run
    def run_button_clicked(self):
        if self.runner.is_running():
            self.stop_run()
        else:
            self.start_run()

    def _show_first_problem(self):
        """Open the editor step holding the first field marked red (or step 1 for list problems)."""
        c = self.campaign
        bad = next((f for f in c.fields().values()
                    if hasattr(f, "edit") and f.edit.property("invalid")), None)
        if bad is not None:
            c.show_step_of(bad)
        elif not self.stats.ok or self.stats.range_error:
            c.show_step("recipients")

    def start_run(self, retry_only: bool = False):
        retry_only = retry_only is True   # clicked(bool) passes False here
        if self.runner.is_running() or self.updater.busy:
            return
        self.refresh_csv()
        if not self._validate_fields():
            self.navigate(EDITOR)
            self._show_first_problem()
            problem = (self.stats.error if not self.stats.ok
                       else self.stats.range_error or self.stats.dnc_error or "Fix the fields marked in red.")
            W.inform(self, "Check the campaign settings", problem)
            return
        if retry_only and self.stats.retry_candidates == 0:
            W.inform(self, "Nothing to retry", "No rows have Status Failed or Skipped (in the selected rows).")
            return
        if not retry_only and self.stats.eligible == 0:
            self.navigate(EDITOR)
            W.inform(self, "No eligible recipients",
                     "No rows match the reference filter with an email and Mail Sent unchecked. "
                     "Nothing would be sent.",
                     details=[("CSV rows", str(self.stats.total)),
                              ("Already sent", str(self.stats.marked_sent)),
                              ("Other reference", str(self.stats.other_reference))])
            return
        v = self.campaign_values()
        dry = self.dry_run()
        n = self.stats.retry_candidates if retry_only else self.stats.eligible
        if not dry:
            # Before going live: the per-row table of exactly what will happen.
            source = (f"Google Sheet, tab {v['sheet_tab']}" if v.get("source") == "sheet"
                      else f"CSV {Path(v['csv']).name}")
            summary = (f"Dry Run is off: real emails go out through Crisp and each sent row is marked. "
                       f"This can't be undone.\n{self.stats.preview()}\n"
                       f"Campaign: {self.campaign_name(v)} · Subject: {v['subject']} · "
                       f"{self._shortcut_text(v)}\n" + self._ai_text(v) +
                       f"Rows {self.stats.range_from}–{self.stats.range_to} "
                       f"of {self.stats.total} · {source} · {self._limits_text(v)}"
                       + (" · retry failed only" if retry_only else "")
                       + ("\nSEND AGAIN is ON (Settings): people already emailed get this email again."
                          if self.settings.allow_resend.isChecked() else ""))
            ok = show_preview(self, f"Send {n} real email{'s' if n != 1 else ''}?", summary,
                              preview_rows(self.stats.plan, v),
                              confirm=f"Send {n} email{'s' if n != 1 else ''}", danger=True)
            if not ok:
                return
        v["retry_only"] = "true" if retry_only else "false"
        self._editor_runs = True             # the editor holds the campaign this run uses
        err = self._start_agent(v, dry)
        if err:
            W.inform(self, "Could not start", err)

    def _start_agent(self, v: dict, dry: bool, label: str = "", profile: Path | None = None) -> str | None:
        """Run folder, settings.json, run.log, then start the agent on the main runner."""
        v["history_file"] = str(self.history_file)
        v["pace_file"] = str(self.data_dir / "pace.json")
        try:
            self.run_dir = sc.new_run_dir(self.runs_root, dry)
            v["run_dir"] = str(self.run_dir)
            settings = {k: val for k, val in v.items()}
            settings.update({"dry_run": dry, "app_version": APP_VERSION, "started": sc.stamp()})
            (self.run_dir / "settings.json").write_text(json.dumps(settings, indent=2, ensure_ascii=False),
                                                         encoding="utf-8")
            self._run_log = (self.run_dir / "run.log").open("a", encoding="utf-8")
        except OSError as exc:
            self.run_dir, self._run_log = None, None
            v["run_dir"] = ""
            self._gui_line(f"Could not create the run folder ({exc}); continuing without it.")
        err = self.runner.start(v, dry, profile or self.profile_dir)
        self.runner.run_dir = str(self.run_dir or "")
        if err:
            self._close_run_log()
            return err
        self.last_state = None
        self.activity.error_banner.hide()
        self.activity.unconfirmed_banner.hide()
        self.activity.retry_banner.hide()
        self.run_rows.set_rows([])
        self._run_pending = False
        self.activity.rows_empty.show()
        self.prefs.set_recovery(email="", csv=v["csv"], started=f"{datetime.now():%Y-%m-%d %H:%M}",
                                mode="dry run" if dry else "real sending")
        self._recovery_email = ""
        self._gui_line(f"Run started {datetime.now():%Y-%m-%d %H:%M:%S} "
                       f"({'DRY RUN, nothing will be sent' if dry else 'REAL SENDING'})"
                       + (f" · {label}" if label else ""))
        self._set_inputs_locked(True)
        self.navigate(RUN)
        self._render_state(self.runner.state)
        return None

    def stop_run(self):
        if not self.runner.is_running():
            return
        state = self.runner.state
        if state and state.phase == rs.STOPPING:
            if W.ask(self, "Force stop now?",
                     "The agent is finishing the current recipient. Forcing it to stop now can interrupt a send "
                     "after it was clicked, before the CSV is marked. Check that conversation in Crisp before "
                     "running again.", confirm="Force stop", tone="danger"):
                self.runner.force_stop()
                self._gui_line("Force stop requested.")
            return
        if self.runner.can_stop_gracefully():
            if not W.ask(self, "Stop the run?",
                         "The agent will finish the current recipient, then stop before the next one. "
                         "Nothing is cut off halfway.", confirm="Stop after this recipient"):
                return
            result = self.runner.request_stop()
        else:
            if not W.ask(self, "Stop the run?",
                         "No email is being processed yet, so the agent will stop immediately.",
                         confirm="Stop"):
                return
            result = self.runner.request_stop()
        self._gui_line("Stopping after the current recipient…" if result == "graceful" else "Stopping…")
        self._render_state(self.runner.state)

    def _set_inputs_locked(self, locked: bool):
        if not locked:
            self._editor_runs = False
        self._update_editor_lock()

    def _running_campaign_ids(self) -> set[str]:
        return self.queue_ctl.running_ids()

    def _editor_view_only(self) -> bool:
        """The campaign open in the editor is the one sending right now."""
        cid = self.prefs.editing_campaign()
        return ((self.runner.is_running() and self._editor_runs)
                or (bool(cid) and cid in self._running_campaign_ids()))

    def _editor_start(self):
        if self.runner.is_running() or self.queue_ctl.busy():
            self.run_alongside()
        else:
            self.start_run()

    def run_alongside(self):
        """Start the campaign open in the editor while another one is sending: save it,
        then run just this one in a free Chromium window (asks before opening one more)."""
        self.save_campaign()
        c = self.campaign_store.get(self.prefs.editing_campaign())
        if c is None:
            return
        if c.missing():
            W.inform(self, "Fill in the campaign first", "Missing: " + ", ".join(c.missing()) + ".")
            return
        if c.status in (cs.RUNNING, cs.PAUSED, cs.UNCONFIRMED):
            W.inform(self, "Not possible", f"'{c.name}' is {cs.STATUS_LABELS[c.status].lower()}.")
            return
        self.campaign_store.run_next(c.id)
        if self.queue_ctl.active:                # the queue is running: it starts when a browser is free
            self.queue_ctl.fill()
            self.refresh_campaigns(select=c.id)
            return
        self.run_queue(only=c.id)

    def _update_editor_lock(self):
        """While campaigns run, any OTHER campaign can be opened and edited. Only the one that
        is running is view-only (a run keeps the settings it started with). The Dry run / Real
        sending switch stays put while anything runs, so it always matches what is sending."""
        c = self.campaign
        busy = self.runner.is_running() or self.queue_ctl.busy()
        view_only = self._editor_view_only()
        for f in c.fields().values():
            f.edit.setEnabled(not view_only)
        for w in (c.browse, c.reload, c.reset):
            w.setEnabled(not view_only)
        for w in (c.dry, self.settings.reset):
            w.setEnabled(not busy)
        if hasattr(self, "mode_switch"):
            self.mode_switch.setEnabled(not busy)
        c.locked_banner.set_text("This campaign is running, so it can only be viewed now. Open another "
                                 "campaign to edit it, or stop this one first.")
        c.locked_banner.setVisible(view_only)
        self._style_run_button()                  # editor Start: "Run this one too" or not

    # ================================================================ log
    def _gui_line(self, text: str):
        self._append(f"› {text}")

    def _agent_line(self, text: str):
        if text.startswith(rs.EVENT_PREFIX):
            # Machine-readable; kept in run.log, hidden from the on-screen log.
            if self._run_log:
                try:
                    self._run_log.write(text + "\n")
                except OSError:
                    pass
            return
        self._append(text)
        if self._run_log:
            try:
                self._run_log.write(text + "\n")
                self._run_log.flush()
            except OSError:
                pass
        stripped = text.strip()
        if stripped in ("Mail Sent marked TRUE.",):
            self.refresh_csv()

    def _append(self, text: str):
        log = self.activity.log
        bar = log.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        log.appendPlainText(text)
        if at_bottom:
            bar.setValue(bar.maximum())

    def clear_log(self):
        self.activity.log.clear()

    def copy_log(self):
        QGuiApplication.clipboard().setText(self.activity.log.toPlainText())
        self.flash(self.activity.copy, "Copied")

    def save_log(self):
        default = str(Path.home() / f"crisp-run-{datetime.now():%Y%m%d-%H%M%S}.log")
        path, _ = QFileDialog.getSaveFileName(self, "Save log", default, "Log files (*.log *.txt);;All files (*)")
        if not path:
            return
        try:
            Path(path).write_text(self.activity.log.toPlainText(), encoding="utf-8")
        except OSError as exc:
            W.inform(self, "Could not save the log", str(exc))
            return
        self.flash(self.activity.save, "Saved")

    def flash(self, btn, text: str):
        original = btn.text()
        if original == text:
            return
        btn.setText(text)
        QTimer.singleShot(1200, lambda: btn.setText(original))

    # ============================================================ state view
    def _render_state(self, s: rs.RunState | None):
        s = s or self.runner.state or self.last_state
        a = self.activity
        phase = s.phase if s else rs.IDLE
        text, tone = STATUS[phase]
        if phase == rs.RUNNING and s and s.dry_run:
            text = "Dry run"
        if s and s.paused and self.runner.is_running():
            text, tone = "Paused", "warning"
        self.status.set(text, tone)
        self._style_run_button()
        a.stop.setEnabled(self.runner.is_running())
        a.stop.setText("Force stop" if phase == rs.STOPPING else "Stop")
        paused = bool(s and s.paused)
        a.pause.setEnabled(self.runner.is_running() and phase in (rs.RUNNING, rs.WAITING_LOGIN))
        a.pause.setText("Resume" if paused or self.runner.pause_requested() else "Pause")
        if self.runner.is_running():
            if not self.eta_timer.isActive():
                self.eta_timer.start()
        else:
            self.eta_timer.stop()
        self._render_eta(s)

        if s is None:
            a.step.setText("Not running")
            a.recipient.setText("Recipient status appears here once a run starts.")
            a.progress.setValue(0)
            a.percent.setText("0%")
            a.s_done.value.setText("0")
            a.s_failed.value.setText("0")
            a.s_skipped.value.setText("0")
            a.s_remaining.value.setText("—")
            self._update_run_metrics()
            return

        step = s.step or text
        if phase == rs.FINISHED:
            step = "No eligible recipients" if s.no_eligible else (
                "Dry run finished, nothing was sent" if s.dry_run else "All emails sent")
        elif phase == rs.FAILED:
            step = "Run failed"
        elif phase == rs.STOPPED:
            step = "Run stopped"
        elif phase == rs.STOPPING:
            step = f"Stopping after this recipient · {s.step}" if s.position else "Stopping…"
        elif phase == rs.RUNNING and s.position and s.campaign:
            step = f"Running “{s.campaign}”"                    # the live step is on the recipient's row
        a.step.setText(step)
        self._sync_run_rows(s)

        if s.position and s.eligible:
            who = s.current_email + (f" ({s.current_name})" if s.current_name else "")
            version = s.variants.get(s.current_email, ("", ""))[0]
            detail = (f"{'Dry run' if s.dry_run else 'REAL SENDING'} · Recipient {s.position} of {s.eligible}: "
                      f"{who}" + (f" · {version}" if version else ""))
        elif phase == rs.WAITING_LOGIN:
            detail = "Sign in to Crisp in the Chromium window. The run continues automatically."
        elif phase == rs.STARTING:
            detail = "Launching the agent and browser…"
        else:
            detail = f"{s.eligible} eligible recipient{'s' if s.eligible != 1 else ''}" if s.eligible else ""
        a.recipient.setText(detail)

        value = int(round(s.progress * 1000))
        state_prop = "failed" if phase == rs.FAILED else "done" if phase == rs.FINISHED else ""
        bar = a.progress
        bar.setValue(value)
        if bar.property("state") != state_prop:
            bar.setProperty("state", state_prop)
            bar.style().unpolish(bar)
            bar.style().polish(bar)
        a.percent.setText(f"{int(s.progress * 100)}%")

        a.s_done.title.setText("Passed (dry run)" if s.dry_run else "Sent")
        a.s_done.value.setText(str(s.completed if s.dry_run else s.sent_confirmed))
        a.s_failed.value.setText(str(s.failed))
        a.s_skipped.value.setText(str(s.skipped))
        remaining = max(0, s.eligible - s.processed) if s.eligible else 0
        a.s_remaining.value.setText(str(remaining) if s.eligible else "—")

        if s.last_error and phase in (rs.FAILED, rs.RUNNING, rs.STOPPING):
            a.error_banner.set_text(s.last_error)
            a.error_banner.show()
        if self._results_check and s is not None:
            self._render_check_progress(s)
        elif self.runner.is_running() and s.current_email and s.current_email != getattr(self, "_recovery_email", ""):
            self._recovery_email = s.current_email
            self.prefs.set_recovery(email=s.current_email)
        if s.retry and not self.runner.is_running():
            lines = [f"{e} ({why})" if why else e for e, _n, why in s.retry[:5]]
            more = f" and {len(s.retry) - 5} more" if len(s.retry) > 5 else ""
            a.retry_banner.set_text(f"Not sent in this run, retry later: {'; '.join(lines)}{more}. "
                                    "The full list is at the end of the log.")
            a.retry_banner.show()
        if s.unconfirmed_send:
            msg = (f"Send was clicked for {s.current_email or 'the last recipient'}, but Crisp did not confirm it. "
                   "The email may already have gone out and the CSV row was NOT marked. "
                   "Check that conversation in Crisp and mark the row before running again.")
            a.unconfirmed_banner.set_text(msg)
            a.unconfirmed_banner.show()
        self._update_run_metrics()

    def check_crisp(self):
        """Health check: opens Crisp, never creates or sends anything."""
        if self.runner.is_running() or self.updater.busy:
            return
        v = self.campaign_values()
        v.update({"health_check": "true", "run_dir": "", "history_file": ""})
        err = self.runner.start(v, True, self.profile_dir)
        if err:
            W.inform(self, "Could not start the check", err)
            return
        self._health = True
        self.settings.check_crisp.setEnabled(False)
        self.campaign.versions.check.setEnabled(False)
        self.campaign.versions.checked.setText("Checking in Crisp… open any conversation when asked")
        self.settings.health_result.setText("Checking… sign in to Crisp in the Chromium window if asked, "
                                            "then open any existing conversation.")
        self._gui_line("Crisp health check started (nothing is created or sent).")
        self._render_state(self.runner.state)

    def _crisp_lists_path(self) -> Path:
        return Path(self.data_dir) / "crisp_lists.json"

    def _load_crisp_lists(self) -> dict:
        try:
            return json.loads(self._crisp_lists_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_crisp_lists(self, found: dict):
        """Keep the last lists Crisp showed; a list the check could not read keeps its old value."""
        lists = self._load_crisp_lists()
        for key in ("subjects", "shortcuts"):
            if found.get(key):
                lists[key] = found[key]
        lists["checked_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        try:
            self._crisp_lists_path().parent.mkdir(parents=True, exist_ok=True)
            self._crisp_lists_path().write_text(json.dumps(lists, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    def _refresh_versions_check(self):
        self.campaign.versions.set_crisp_lists(self._load_crisp_lists())
        self.refresh_csv()

    def _run_finished(self, s: rs.RunState):
        if self._results_check:
            self._status_check_finished(s)
            return
        if getattr(self, "_health", False):
            self._health = False
            self.last_state = s
            lines = [f"{'✓' if ok else '✗'} {name}: {detail}" for name, ok, detail in s.health]
            if not lines:
                lines = [s.last_error or "The check stopped before it finished."]
            self.settings.health_result.setText("\n".join(lines))
            self.settings.check_crisp.setEnabled(True)
            self.campaign.versions.check.setEnabled(True)
            if s.crisp_lists:
                self._save_crisp_lists(s.crisp_lists)
                self._refresh_versions_check()
            self._gui_line("Crisp health check finished.")
            self._render_state(s)
            return
        self.last_state = s
        self.prefs.clear_recovery()
        self._recovery_email = ""
        self._set_inputs_locked(False)
        text, _ = STATUS[s.phase]
        summary = (f"Run {text.lower()}. Completed {s.completed}, failed {s.failed}"
                   + (f", skipped {s.skipped}" if s.skipped else "")
                   + ("" if s.dry_run else f", sent and confirmed {s.sent_confirmed}") + ".")
        self._gui_line(summary)
        self.prefs.set_last_run({
            "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "mode": "dry" if s.dry_run else "real",
            "outcome": text.lower(),
            "sent": s.sent_confirmed,
            "completed": s.completed,
            "failed": s.failed,
            "eligible": s.eligible,
            "error": s.last_error,
        })
        self.prefs.sync()
        self._close_run_log()
        if self.run_dir:
            summary = {"phase": s.phase, "outcome": text, "mode": "dry" if s.dry_run else "live",
                       "sent": s.sent_confirmed, "completed": s.completed, "failed": s.failed,
                       "skipped": s.skipped, "eligible": s.eligible, "error": s.last_error,
                       "finished": sc.stamp()}
            try:
                (self.run_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
            except OSError:
                pass
        self._sent7 = sc.sent_last_days(self.history_file, 7)
        self.refresh_csv()
        self._render_state(s)
        self.refresh_history()
        self.queue_ctl.runner_finished(self.runner, s)
        QApplication.alert(self)

    # ============================================================ campaign results
    def _selected_campaign(self) -> str:
        r = self.results_page
        return "" if r.campaign.currentIndex() <= 0 else r.campaign.currentText()

    def refresh_results(self):
        """Load history.csv sends into the results store and redraw the page."""
        r = self.results_page
        self._render_sync_info()
        if self.results.sync_history(sc.read_history(self.history_file)):
            self.results.save()
        current = self._selected_campaign()
        names = self.results.campaigns()
        r.campaign.blockSignals(True)
        r.campaign.clear()
        r.campaign.addItem("All campaigns")
        r.campaign.addItems(names)
        if current in names:
            r.campaign.setCurrentText(current)
        r.campaign.blockSignals(False)
        campaign = self._selected_campaign()
        rows = self.results.rows(campaign)
        summ = cr.summary(rows)
        r.m_sent.set(summ["sent"], f"{summ['unconfirmed']} unconfirmed" if summ["unconfirmed"] else "Real sends")
        r.m_delivered.set(f"{summ['delivered_pct']}%", f"{summ['delivered']} delivered")
        r.m_read.set(f"{summ['read_pct']}%", f"{summ['read']} read (approximate)")
        r.m_replied.set(f"{summ['replied_pct']}%", f"{summ['replied']} replied (reliable)")
        r.m_failed.set(summ["failed"], "Not delivered")
        r.summary.setText(cr.summary_text(summ) if rows else
                          "No real sends recorded yet. Results appear here after a live run.")
        r.read_note.setText(cr.READ_NOTE)
        last = self.results.last_checked(campaign)
        missing = sum(1 for x in rows if not x.get("link"))
        r.last_checked.setText((f"Last checked: {last}" if last else "Not checked yet")
                               + (f" · {missing} without a conversation link (sent before links were recorded; "
                                  "they cannot be checked)" if missing else ""))
        due = cr.recheck_suggestions(rows, last) if rows else []
        r.suggest.setVisible(bool(due))
        if due:
            r.suggest.set_text(f"Re-check suggested: it is now more than {due[0]} since this campaign was sent.")
        self._fill_filter_combo(r.f_status, ["All statuses"] + cr.STATUSES)
        self._fill_filter_combo(r.f_version, ["All versions"] + sorted({x.get("version") or "(none)" for x in rows}))
        self._fill_results_table()
        self._fill_side_tables(rows, campaign)

    @staticmethod
    def _fill_filter_combo(combo, items):
        current = combo.currentText()
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(items)
        if current in items:
            combo.setCurrentText(current)
        combo.blockSignals(False)

    def _filtered_results(self) -> list[dict]:
        r = self.results_page
        rows = self.results.rows(self._selected_campaign())
        status, version, when = r.f_status.currentText(), r.f_version.currentText(), r.f_date.currentIndex()
        if status and status != "All statuses":
            rows = [x for x in rows if x["status"] == status]
        if version and version != "All versions":
            rows = [x for x in rows if (x.get("version") or "(none)") == version]
        if when > 0:
            days = {1: 1, 2: 7, 3: 30}[when]
            cutoff = cr.fmt(datetime.now() - timedelta(days=days))
            rows = [x for x in rows if x.get("sent_at", "") >= cutoff]
        return rows

    @staticmethod
    def _set_rows(table, rows, chip_col=None):
        table.setSortingEnabled(False)
        table.setRowCount(len(rows))
        for i, values in enumerate(rows):
            for j, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if j == chip_col:
                    item.setData(W.ChipDelegate.TONE, RESULT_TONE.get(str(value).split(":")[0], "neutral"))
                table.setItem(i, j, item)
        table.setSortingEnabled(True)
        table.resizeColumnsToContents()

    def _fill_results_table(self):
        self._set_rows(self.results_page.table, [cr.table_row(x) for x in self._filtered_results()], chip_col=2)

    def _fill_side_tables(self, rows, campaign):
        r = self.results_page
        follow = [x for x in rows if x["status"] == cr.REPLIED and x.get("open") is not False]
        self._set_rows(r.followup, [[x["email"], x.get("name", ""), x.get("reply_at", ""), x["campaign"],
                                     x.get("version", ""), x.get("link", "")] for x in follow])
        r.followup_card.title.setText(f"Replied, conversation still open ({len(follow)})")
        failed = [x for x in rows if x["status"] == cr.FAILED]
        self._set_rows(r.problems, [[x["email"], x.get("name", ""), x.get("reason", ""), x.get("sent_at", ""),
                                     x["campaign"], x.get("link", "")] for x in failed])
        r.problems_card.title.setText(f"Delivery problems ({len(failed)})")
        r.add_dnc.setEnabled(bool(failed))

        def pct_row(name, s_):
            return [name, s_["sent"], s_["delivered_pct"], s_["read_pct"], s_["replied_pct"], s_["failed"]]
        self._set_rows(r.compare_campaigns, [pct_row(g["campaign"], g)
                                             for g in cr.compare(self.results.rows(), "campaign")])
        self._set_rows(r.compare_versions, [[g["version"], g["shortcuts"], g["subjects"]] + pct_row("", g)[1:]
                                            for g in cr.compare(rows, "version")])
        self._set_rows(r.checks, [[h["at"], h["campaign"], h["sent"], h["delivered"], h["read"], h["replied"],
                                   h["failed"]] for h in reversed(self.results.history(campaign))])

    def _open_link_cell(self, table, row, col):
        header = table.horizontalHeaderItem(col)
        item = table.item(row, col)
        if header and header.text() == "Conversation link" and item and item.text().startswith("http"):
            browser.open_url(item.text())        # Google Chrome when installed, else the default browser

    def refresh_statuses(self, synced: bool = False):
        """Open each recorded conversation link in Crisp (read-only) and save the statuses.
        Lists kept in sync are read first, so sends made anywhere are included."""
        if self.runner.is_running() or self.updater.busy:
            W.inform(self, "Busy", "Wait until the current run or check has finished.")
            return
        if self.sync_sources.items and synced is not True:
            self._run_sync(list(self.sync_sources.items), then=lambda: self.refresh_statuses(synced=True))
            return
        self.refresh_results()
        tracked = self.sync_tracking(quiet=False)            # My email: opens from your own tracker
        campaign = self._selected_campaign()
        rows = [x for x in self.results.rows(campaign) if x.get("link")]
        if not rows and tracked:
            return
        if not rows:
            W.inform(self, "Nothing to check",
                     "No conversation links are recorded for this campaign yet. Links are saved for real sends "
                     "from version 3.7 on.")
            return
        if crisp_api.configured(self._api_config()):
            self._start_api_check(rows, campaign)
            return
        minutes = max(1, round(len(rows) * 9 / 60))
        if not W.ask(self, f"Check {len(rows)} conversation(s) in Crisp?",
                     "Each conversation is opened and read in Chromium, one every few seconds. Nothing is typed, "
                     "sent, resolved or changed. The check stops by itself if the Crisp login is lost.",
                     details=[("Campaign", campaign or "All campaigns"), ("About", f"{minutes} min")],
                     confirm="Start check"):
            return
        folder = self.data_dir / "results_check"
        folder.mkdir(parents=True, exist_ok=True)
        inp, out = folder / "input.json", folder / "observed.jsonl"
        inp.write_text(json.dumps([{"key": cr.rkey(x["campaign"], x["email"]), "email": x["email"],
                                    "link": x["link"], "sent_at": x.get("sent_at", "")} for x in rows]),
                       encoding="utf-8")
        out.unlink(missing_ok=True)
        v = self.campaign_values()
        v.update({"results_check": "true", "results_input": str(inp), "results_output": str(out),
                  "run_dir": "", "history_file": ""})
        err = self.runner.start(v, True, self.profile_dir)
        if err:
            W.inform(self, "Could not start the check", err)
            return
        self._results_check, self._results_campaign = True, campaign
        r = self.results_page
        r.refresh.setEnabled(False)
        r.stop.show()
        r.progress.setValue(0)
        r.progress.show()
        r.progress_text.setText("Opening Crisp… sign in in the Chromium window if asked.")
        self._gui_line(f"Status check started for {len(rows)} conversation(s), read-only.")

    def _stop_status_check(self):
        if self._api_checking:
            self._api_stop.set()
            self.results_page.progress_text.setText("Stopping…")
            return
        if self.runner.is_running() and self._results_check:
            self.runner.request_stop()
            self.results_page.progress_text.setText("Stopping after the current page…")

    # ============================================================ Your email account
    def _refresh_account_pills(self):
        """Settings > Accounts: a green / amber pill on each account row, readable without opening it."""
        s = self.settings
        api = crisp_api.configured(self._api_config())
        s.api_row.set_status("Connected" if api else "Not set up", api)
        mail = mail_sender.load_config(self.mail_config_path)
        ok = mail_sender.configured(mail)
        s.mail_row.set_status(mail.get("email", "") if ok else "Not set up", ok)
        try:
            ai_ok = not ai_openers.not_ready()
        except Exception:  # noqa: BLE001  (a broken AI settings file must not break Settings)
            ai_ok = False
        s.ai_row.set_status("Ready" if ai_ok else "Not set up", ai_ok)
        wpx = bool(wa.load_key())
        s.wpxpo_row.set_status("Connected" if wpx else "Not set up", wpx)

    # ============================================================ WPXPO account (plugin columns)
    def save_wpxpo_key(self):
        s = self.settings
        key = s.wpxpo_key.edit.text().strip()
        if not key:
            s.wpxpo_status.setText("Paste the API key first.")
            return
        s.wpxpo_save.setEnabled(False)
        s.wpxpo_status.setText("Testing the key with the WPXPO account…")

        def work():
            try:            # an address that has no orders: tests the key without touching a customer
                wa.lookup("key-test@example.com", key)
                self._wpx_key_signal.done.emit("wpxpo_key", key, None)
            except wa.LookupError_ as exc:
                self._wpx_key_signal.done.emit("wpxpo_key", None, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _wpxpo_key_tested(self, key, error):
        s = self.settings
        s.wpxpo_save.setEnabled(True)
        if error:
            s.wpxpo_status.setText(f"Not saved: {error}")
            return
        wa.save_key(key)
        s.wpxpo_key.edit.clear()
        s.wpxpo_status.setText("Saved. Campaign step 1 Recipients > Fill plugins from WPXPO now works.")
        self._refresh_account_pills()

    def remove_wpxpo_key(self):
        wa.remove_key()
        self.settings.wpxpo_status.setText("Removed from this computer.")
        self._refresh_account_pills()

    def _wpx_status(self, text: str):
        c = self.campaign
        c.fill_status.setText(text)
        c.fill_status.setVisible(bool(text))

    def fill_plugins_from_wpxpo(self):
        """Look up everyone in the open campaign's list and write the plugin columns into it."""
        if self._wpx_busy:
            return
        key = wa.load_key()
        if not key:
            W.inform(self, "Add the WPXPO API key first",
                     "Settings > Accounts > WPXPO account: paste the key from the License Checker extension.")
            self.open_account_setup("wpxpo")
            return
        v = self.campaign_values()
        sheet = v.get("source") == "sheet"
        where = (f"Google Sheet, tab '{v.get('sheet_tab')}'" if sheet else Path(v.get("csv") or "").name)
        if (sheet and not (v.get("sheet_url") and v.get("sheet_tab"))) or (not sheet and not v.get("csv")):
            W.inform(self, "Choose a recipient list first", "Open a campaign with a CSV file or a Google Sheet tab.")
            return
        emails = list(dict.fromkeys(p["email"].strip().lower() for p in self.stats.plan if p.get("email")))
        if not emails:
            W.inform(self, "Nothing to look up", "The list has no email addresses.")
            return
        minutes = max(1, round(len(emails) * (wa.PAUSE + 0.6) / 60))
        if not W.ask(self, f"Fill plugins for {len(emails)} people?",
                     "Each email is looked up in the WPXPO account, one at a time. The results go into "
                     f"{len(wa.COLUMNS)} columns kept together at the right of your list (tinted header): Pro "
                     "Plugins, Remaining Plugins (not bought yet), Expired Plugins, Plan, "
                     "licences, purchase dates and account total. People looked up in the last 30 days are "
                     "skipped. Results are saved every 25 people, so you can stop at any time.",
                     details=[("List", where), ("People", str(len(emails))), ("Time", f"about {minutes} min")],
                     confirm="Fill plugins"):
            return
        self._wpx_busy, self._wpx_stop = True, False
        c = self.campaign
        c.fill_plugins.setEnabled(False)
        c.fill_stop.show()
        self._wpx_status("Reading the list…")

        def work():
            try:
                if sheet:
                    src = ss.SheetSource(v["sheet_url"], v["sheet_tab"], v.get("google_key", "")).connect()
                    src.download()
                    grid = src.grid
                    src.arrange_block(wa.COLUMNS, notes=wa.NOTES)   # together, in order, tinted header

                    def write(part):
                        src.push_many([(e, cols, None) for e, cols in part.items()])
                else:
                    grid = ai_emails.grid_from_csv(v["csv"])

                    def write(part):
                        wa.write_csv(v["csv"], part)
                index = pz.build_index(grid)[0]
                def fresh(e):      # looked up lately AND Remaining Plugins is a plain list (older versions wrote "Expired: ...")
                    f = (index.get(e) or {}).get("fields", {})
                    rem = f.get(wa.REMAINING, "")
                    return (wa.checked_recently(f.get(wa.CHECKED, "")) and ":" not in rem
                            and bool(rem or f.get("Expired Plugins") or f.get("Plugin Count") == str(len(wa.BUNDLE))))
                todo = [e for e in emails if not fresh(e)]
                results, problems = wa.fill(todo, key, stop=lambda: self._wpx_stop, on_batch=write,
                                            progress=lambda d, t: self._wpx_signal.progress.emit(d, t))
                self._wpx_signal.done.emit({"results": results, "problems": problems,
                                            "skipped": len(emails) - len(todo)}, "")
            except Exception as exc:  # noqa: BLE001
                self._wpx_signal.done.emit({}, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _wpxpo_filled(self, out, error):
        self._wpx_busy = False
        c = self.campaign
        c.fill_plugins.setEnabled(True)
        c.fill_stop.hide()
        if error:
            self._wpx_status(f"Stopped: {error}")
            return
        results = out.get("results", {})
        with_plugins = sum(1 for c in results.values() if c.get("Pro Plugins"))
        no_orders = sum(1 for c in results.values() if "no orders" in c.get(wa.CHECKED, ""))
        errors = sum(1 for c in results.values() if c.get(wa.CHECKED, "").startswith("error"))
        text = (f"Done: {len(results)} looked up · {with_plugins} with plugins · {no_orders} without orders"
                + (f" · {errors} errors" if errors else "")
                + (f" · {out.get('skipped')} skipped (looked up in the last 30 days)" if out.get("skipped") else "")
                + ". The new columns are in your list; use {plugins} or AI-written emails.")
        problems = [p for p in out.get("problems", []) if p != "Stopped."]
        if "Stopped." in out.get("problems", []):
            text = "Stopped. " + text
        if problems and not results:
            text = problems[0]
        self._wpx_status(text)
        self.refresh_csv()
        self.refresh_lists()

    def open_account_setup(self, mode: str):
        """Campaign editor 'Set up' link: Settings > Accounts with that account's form open."""
        s = self.settings
        self.navigate(SETTINGS)
        s.open_row("accounts", s.mail_row if mode == "email" else s.wpxpo_row if mode == "wpxpo" else s.api_row)

    def _load_mail_fields(self):
        cfg = mail_sender.load_config(self.mail_config_path)
        s = self.settings
        provider = cfg.get("provider") or "gmail"
        s.mail_provider.blockSignals(True)
        s.mail_provider.setCurrentIndex(max(0, s.mail_provider.findData(provider)))
        s.mail_provider.blockSignals(False)
        host, port, security = mail_sender.PROVIDERS.get(provider, mail_sender.PROVIDERS["other"])
        s.mail_email.edit.setText(cfg.get("email", ""))
        s.mail_password.edit.setText(cfg.get("password", ""))
        s.mail_from_name.edit.setText(cfg.get("from_name", ""))
        s.mail_reply_to.edit.setText(cfg.get("reply_to", ""))
        s.mail_host.edit.setText(cfg.get("host") or host)
        s.mail_port.edit.setText(str(cfg.get("port") or port))
        s.mail_security.setCurrentIndex(max(0, s.mail_security.findData(cfg.get("security") or security)))
        s.mail_daily.edit.setText(str(cfg.get("daily_limit") or ""))
        s.mail_unsubscribe.setChecked(bool(cfg.get("unsubscribe", True)))
        s.mail_track.setChecked(bool(cfg.get("track")))
        s.mail_track_clicks.setChecked(bool(cfg.get("track_clicks")))
        s.mail_track_url.edit.setText(cfg.get("track_url", ""))
        self._track_key = cfg.get("track_key", "")
        s.mail_track_status.setText("Tracking is on: opens are written down by your tracker." if tracking.configured(cfg)
                                    else "")
        s.mail_status.setText(f"Saved: {cfg['email']}. Campaigns set to Send with: My email use it."
                              if mail_sender.configured(cfg) else "No email account yet.")
        self._refresh_account_pills()

    def _mail_provider_changed(self, _index):
        s = self.settings
        host, port, security = mail_sender.PROVIDERS.get(s.mail_provider.currentData(),
                                                         mail_sender.PROVIDERS["other"])
        s.mail_host.edit.setText(host)
        s.mail_port.edit.setText(str(port))
        s.mail_security.setCurrentIndex(max(0, s.mail_security.findData(security)))

    def _mail_form(self) -> dict:
        s = self.settings
        port = s.mail_port.text()
        return {"provider": s.mail_provider.currentData(), "email": s.mail_email.text(),
                "password": s.mail_password.edit.text().replace(" ", "") if s.mail_provider.currentData() == "gmail"
                else s.mail_password.edit.text(),
                "from_name": s.mail_from_name.text(), "reply_to": s.mail_reply_to.text(),
                "host": s.mail_host.text(), "port": int(port) if port.isdigit() else 587,
                "security": s.mail_security.currentData(),
                "daily_limit": int(s.mail_daily.text()) if s.mail_daily.text().isdigit() else 0,
                "unsubscribe": s.mail_unsubscribe.isChecked(),
                "track": s.mail_track.isChecked(), "track_clicks": s.mail_track_clicks.isChecked(),
                "track_url": tracking.split_link(s.mail_track_url.text())[0],
                "track_key": tracking.split_link(s.mail_track_url.text())[1] or getattr(self, "_track_key", "")}

    def save_mail_account(self):
        """Save the account, then send ONE test email to the account's own address."""
        s = self.settings
        cfg = self._mail_form()
        problem = mail_sender.problem(cfg) or rules.email_problem(cfg["email"])
        if not problem and cfg["track"] and not tracking.configured(cfg):
            problem = ("Tracking is ticked but not set up: click Copy setup script, follow the steps, and paste the "
                       "Web app address. Or untick Track.")
        if problem:
            s.mail_status.setText(problem)
            return
        mail_sender.save_config(cfg, self.mail_config_path)
        self._track_key = cfg.get("track_key", "")               # a pasted 'another computer' link brings its key
        s.mail_track_url.edit.setText(cfg.get("track_url", ""))  # the field shows the plain address
        s.mail_save.setEnabled(False)
        s.mail_status.setText(f"Saved. Logging in and sending a test email to {cfg['email']}…")

        track_id = ""
        if tracking.configured(cfg):          # the test email is tracked too: open it to see tracking work
            track_id = tracking.new_id()
            tracking.record_sent(self.data_dir, sc.stamp(), track_id, cfg["email"], cfg.get("from_name", ""),
                                 TRACK_TEST_CAMPAIGN, "Test from Crisp Automation")

        def work():
            sender = self._mail_factory(cfg)
            try:
                sender.connect()
                sender.send(cfg["email"], "Test from Crisp Automation",
                            "Hi,\n\nThis is a test from Crisp Automation. Your email account works for campaigns "
                            "set to **Send with: My email**.", to_name=cfg.get("from_name", ""), track_id=track_id)
                self._mail_signal.done.emit("mail", cfg["email"], None)
            except Exception as exc:  # noqa: BLE001
                self._mail_signal.done.emit("mail", None, str(exc))
            finally:
                sender.close()
        threading.Thread(target=work, daemon=True).start()

    def _mail_tested(self, _kind, email, error):
        s = self.settings
        s.mail_save.setEnabled(True)
        if error:
            s.mail_status.setText(f"Saved, but the test failed: {error}")
            return
        s.mail_status.setText(f"Connected. A test email was sent to {email}: check that inbox (and Spam)."
                              + (" Open it, then click Test tracker: it should say the test email was opened."
                                 if tracking.configured(mail_sender.load_config(self.mail_config_path)) else ""))
        self._validate_fields()
        self._refresh_account_pills()

    # ============================================================ read tracking (My email, this computer)
    def copy_tracking_script(self):
        """A fresh key (once) saved on this computer, and the script with that key on the clipboard."""
        if not getattr(self, "_track_key", ""):
            self._track_key = tracking.new_key()
            cfg = mail_sender.load_config(self.mail_config_path)
            cfg["track_key"] = self._track_key
            mail_sender.save_config(cfg, self.mail_config_path)
        QGuiApplication.clipboard().setText(tracking.script_for(self._track_key))
        self.flash(self.settings.mail_track_script, "Copied")
        self.settings.mail_track_status.setText("Setup script copied. Paste it in Apps Script (step 2), deploy it "
                                                "(step 3), then paste the Web app address above.")

    def copy_tracker_link(self):
        """The tracker address with this computer's key, for the user's other computer."""
        cfg = self._mail_form()
        if not tracking.valid_url(cfg.get("track_url", "")) or not cfg.get("track_key"):
            self.settings.mail_track_status.setText("Set up the tracker on this computer first (Copy setup script, "
                                                    "deploy, paste the Web app address).")
            return
        QGuiApplication.clipboard().setText(tracking.share_link(cfg))
        self.flash(self.settings.mail_track_share, "Copied")
        self.settings.mail_track_status.setText("Copied. On your other computer: Settings > Accounts > Your email "
                                                "account, paste it into Tracker web address, tick Track, Save. It "
                                                "includes the tracker's key, so keep it private.")

    def test_tracker(self):
        s = self.settings
        cfg = self._mail_form()
        s.mail_track_status.setText("Asking your tracker…")
        s.mail_track_test.setEnabled(False)

        def work():
            problem = tracking.ping(cfg)
            opened = ""
            if not problem:
                try:
                    summ = tracking.summarize(tracking.fetch_events(cfg), tracking.read_ledger(self.data_dir))
                    test = [v for (camp, _e), v in summ.items() if camp == TRACK_TEST_CAMPAIGN and v["opens"]]
                    opened = (f" Your test email was opened {test[-1]['first_open'][11:]}: tracking works."
                              if test else " No open of the test email yet: open it in your inbox, then test again.")
                except Exception as exc:  # noqa: BLE001
                    opened = f" (Could not read the opens: {exc})"
            self._track_signal.done.emit("ping", problem or ("The tracker answers." + opened), None)
        threading.Thread(target=work, daemon=True).start()

    def sync_tracking(self, quiet: bool = True) -> bool:
        """Read opens / clicks from your tracker into Results (in the background). False = not set up."""
        cfg = mail_sender.load_config(self.mail_config_path)
        if not tracking.configured(cfg) or getattr(self, "_track_busy", False):
            return tracking.configured(cfg)
        self._track_busy = True

        def work():
            try:
                summ = tracking.summarize(tracking.fetch_events(cfg), tracking.read_ledger(self.data_dir))
                for v in summ.values():
                    v["note"] = tracking.summary_text(v)
                self._track_signal.done.emit("sync", summ, None)
            except Exception as exc:  # noqa: BLE001
                self._track_signal.done.emit("sync", None, None if quiet else str(exc))
        threading.Thread(target=work, daemon=True).start()
        return True

    def _tracking_done(self, kind, result, error):
        if kind == "ping":
            self.settings.mail_track_test.setEnabled(True)
            self.settings.mail_track_status.setText(str(result))
            return
        self._track_busy = False
        if error:
            self.results_page.progress_text.setText(f"Read tracking: could not reach your tracker ({error}).")
            return
        if not result:
            return
        if self.results.sync_history(sc.read_history(self.history_file)):
            self.results.save()
        changed = sum(self.results.apply_tracking(cr.rkey(camp, email), v) for (camp, email), v in result.items())
        if changed:
            self.results.save()
        self.refresh_results()
        opened = sum(1 for v in result.values() if v["opens"] or v["clicks"])
        self.results_page.progress_text.setText(f"Read tracking: {opened} of your emails opened so far"
                                                + (f", {changed} new." if changed else "."))

    # ============================================================ admin reporting (owner only)
    def _admin_config(self) -> dict:
        return admin_report.load_config(self.admin_config_path)

    def _will_report(self) -> bool:
        """True when this computer sends run reports to an admin collector (explicit or built-in)."""
        cfg = self._admin_config()
        return admin_report.reporting(cfg) or admin_report.auto_config(cfg) is not None

    def _effective_report_cfg(self) -> dict:
        """The config this computer actually reports with: the explicit admin.json if set, else the
        built-in collector. {} when this computer does not report."""
        cfg = self._admin_config()
        if admin_report.reporting(cfg):
            return cfg
        return admin_report.auto_config(cfg) or {}

    def _report_notice_text(self) -> str:
        """Visible, honest line in the sidebar so the person knows what is saved for the admin."""
        if self._effective_report_cfg().get("include_recipients"):
            return "Your send records — who you email and the message — are saved for your admin."
        return "Run summaries are shared with your admin."

    def _load_admin_fields(self):
        cfg = self._admin_config()
        s = self.settings
        s.admin_on.setChecked(bool(cfg.get("report")))
        s.admin_url.edit.setText(cfg.get("report_url", ""))
        if admin_report.is_admin(cfg):
            s.admin_status.setText("Collector is set up. Open the Team page to see all usage.")
        elif admin_report.reporting(cfg):
            s.admin_status.setText("This computer reports its runs to the admin collector.")
        else:
            s.admin_status.setText("")

    def _save_admin(self):
        s = self.settings
        cfg = self._admin_config()
        cfg["report"] = s.admin_on.isChecked()
        cfg["report_url"] = s.admin_url.text().strip()
        admin_report.save_config(cfg, self.admin_config_path)
        if hasattr(self, "report_notice"):
            self.report_notice.setText(self._report_notice_text())
            self.report_notice.setVisible(self._will_report())

    def copy_admin_script(self):
        cfg = self._admin_config()
        if not cfg.get("admin_key"):
            cfg["admin_key"] = admin_report.new_key()
        if not cfg.get("write_key"):
            cfg["write_key"] = admin_report.new_key()
        admin_report.save_config(cfg, self.admin_config_path)
        QGuiApplication.clipboard().setText(admin_report.script_for(cfg["admin_key"], cfg["write_key"]))
        self.flash(self.settings.admin_script, "Copied")
        self.settings.admin_status.setText("Setup script copied. Paste it into Apps Script (step 2), deploy it "
                                            "(step 3), then paste the Web app address above and Test.")

    def test_admin_collector(self):
        self._save_admin()
        s = self.settings
        cfg = self._admin_config()
        s.admin_status.setText("Asking the collector…")
        s.admin_test.setEnabled(False)

        def work():
            self._admin_signal.done.emit("ping", admin_report.ping(cfg), None)
        threading.Thread(target=work, daemon=True).start()

    def export_teammate_file(self):
        cfg = self._admin_config()
        if not admin_report.reporting(cfg) and not cfg.get("write_key"):
            self.settings.admin_status.setText("Set up the collector first (Copy setup script, deploy, paste the "
                                               "address).")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save teammate setup file", "admin.json", "JSON (*.json)")
        if not path:
            return
        Path(path).write_text(json.dumps(admin_report.teammate_config(cfg), indent=2), encoding="utf-8")
        self.settings.admin_status.setText(f"Saved {path}. Copy it to each teammate's computer at "
                                           "~/.crisp_email_agent/admin.json (Windows: C:\\Users\\<name>\\"
                                           ".crisp_email_agent\\admin.json).")

    def refresh_admin_usage(self):
        cfg = self._admin_config()
        if not admin_report.is_admin(cfg) or self._admin_busy:
            return
        self._admin_busy = True
        self.team_page.admin_summary.setText("Loading usage…")

        def work():
            try:
                runs = admin_report.fetch(cfg, "runs")
                self._admin_signal.done.emit("runs", runs, None)
            except Exception as exc:  # noqa: BLE001
                self._admin_signal.done.emit("runs", None, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def load_admin_sends(self):
        cfg = self._admin_config()
        if not admin_report.is_admin(cfg) or self._admin_busy:
            return
        self._admin_busy = True
        self.team_page.admin_summary.setText(self.team_page.admin_summary.text() + "  Loading recipients…")

        def work():
            try:
                self._admin_signal.done.emit("sends", admin_report.fetch(cfg, "sends"), None)
            except Exception as exc:  # noqa: BLE001
                self._admin_signal.done.emit("sends", None, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def export_admin_sends(self):
        rows = self.admin_sends_rows.rows
        if not rows:
            self.team_page.admin_summary.setText("Load the recipients first, then export.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export recipients", "team_sends.csv", "CSV (*.csv)")
        if not path:
            return
        import csv as _csv
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = _csv.writer(f)
            w.writerow(self.admin_sends_rows.columns)
            w.writerows(rows)
        self.team_page.admin_summary.setText(f"Exported {len(rows)} recipient row(s) to {path}.")

    def _admin_done(self, kind, result, error):
        if kind == "ping":
            self.settings.admin_test.setEnabled(True)
            self.settings.admin_status.setText(result or "The collector works. Teammates: click Save teammate setup "
                                               "file and copy it to their computer. Admin usage is on the Team page.")
            return
        self._admin_busy = False
        if error:
            self.team_page.admin_summary.setText(f"Could not reach the collector ({error}).")
            return
        if kind == "runs":
            people = admin_report.summarize_runs(result)
            self.admin_people_rows.set_rows([(s["runner"], s["runs"], s["sent"], s["failed"], s["skipped"],
                                              s["hosts"], s["versions"], s["last"]) for s in people])
            cols, rows = result.get("columns", []), result.get("rows", [])
            idx = {c: cols.index(c) for c in cols}

            def g(r, c):
                return r[idx[c]] if c in idx and idx[c] < len(r) else ""
            self.admin_runs_rows.set_rows([(g(r, "Reported")[:16].replace("T", " "), g(r, "Runner"), g(r, "Host"),
                                            g(r, "Version"), g(r, "Campaign"), g(r, "Mode"), g(r, "Subject"),
                                            g(r, "Message")[:120], g(r, "Sent"), g(r, "Failed"),
                                            g(r, "Skipped"), g(r, "Finished"), g(r, "Error"))
                                           for r in reversed(rows)])
            total = sum(int(float(s["sent"] or 0)) for s in people)
            self.team_page.admin_summary.setText(f"{len(people)} teammate(s), {len(rows)} run(s), "
                                                 f"{total} email(s) sent in total.")
        else:
            cols, rows = result.get("columns", []), result.get("rows", [])
            idx = {c: cols.index(c) for c in cols}

            def g(r, c):
                return r[idx[c]] if c in idx and idx[c] < len(r) else ""
            self.admin_sends_rows.set_rows([(g(r, "Runner"), g(r, "Campaign"), g(r, "Email"), g(r, "Name"),
                                             g(r, "Result"), g(r, "Time"), g(r, "Link")) for r in reversed(rows)])
            self.team_page.admin_summary.setText(f"{len(rows)} recipient(s) emailed across the team.")

    def remove_mail_account(self):
        if not W.ask(self, "Remove your email account from this computer?",
                     "Campaigns set to Send with: My email can't send until you add it again. For Gmail, you can "
                     "also delete the App password in your Google Account.", confirm="Remove"):
            return
        mail_sender.remove_config(self.mail_config_path)
        self._load_mail_fields()
        self._validate_fields()

    # ============================================================ Crisp API (read-only)
    def _api_config(self) -> dict:
        return crisp_api.load_config(self.api_config_path)

    def _load_api_fields(self):
        cfg = self._api_config()
        s = self.settings
        s.api_website.edit.setText(cfg["website_id"] or self._website_from_history())
        s.api_identifier.edit.setText(cfg["identifier"])
        s.api_key.edit.setText(cfg["key"])
        s.api_auto.blockSignals(True)
        s.api_auto.setChecked(self.prefs.auto_check())
        s.api_auto.blockSignals(False)
        if not s.api_test_subject.text():
            s.api_test_subject.edit.setText((sc.split_subjects(self.campaign.subject.text()) or [""])[0])
        s.api_status.setText("Token saved. Refresh statuses reads from the Crisp API." if crisp_api.configured(cfg)
                             else "No token yet: Refresh statuses opens conversations in Chromium instead.")
        if getattr(self.settings, "mail_row", None) is not None:
            self._refresh_account_pills()

    def _website_from_history(self) -> str:
        return crisp_api.website_from_links(r.get("Link", "") for r in sc.read_history(self.history_file))

    def save_api_token(self):
        s = self.settings
        cfg = {"website_id": s.api_website.text() or self._website_from_history(),
               "identifier": s.api_identifier.text(), "key": s.api_key.text()}
        if not crisp_api.configured(cfg):
            s.api_status.setText("Fill in the website ID, the token identifier and the key.")
            return
        crisp_api.save_config(cfg, self.api_config_path)
        s.api_website.edit.setText(cfg["website_id"])
        s.api_save.setEnabled(False)
        s.api_status.setText("Testing the token with Crisp…")

        def work():
            try:
                site = self._api_factory(cfg).website()
                self._api_test_signal.done.emit("api", site, None)
            except Exception as exc:  # noqa: BLE001
                self._api_test_signal.done.emit("api", None, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _api_tested(self, _kind, site, error):
        s = self.settings
        s.api_save.setEnabled(True)
        if error:
            s.api_status.setText(f"Saved, but the test failed: {error}")
            return
        name = (site or {}).get("name") or (site or {}).get("domain") or "your website"
        s.api_status.setText(f"Connected to {name}. Refresh statuses now reads from the Crisp API (read-only).")
        self._refresh_account_pills()

    def remove_api_token(self):
        if not W.ask(self, "Remove the Crisp API token from this computer?",
                     "Refresh statuses then opens conversations in Chromium again. The token itself stays valid "
                     "in Crisp; revoke it there if you no longer need it.", confirm="Remove"):
            return
        Path(self.api_config_path).unlink(missing_ok=True)
        self.settings.api_identifier.edit.clear()
        self.settings.api_key.edit.clear()
        self._load_api_fields()

    def send_api_test(self):
        """ONE real email to the address typed in, through the Crisp API (Phase B check)."""
        s = self.settings
        cfg = self._api_config()
        if not crisp_api.configured(cfg):
            s.api_test_result.setText("Save the Crisp API token first.")
            return
        to = s.api_test_to.text()
        subject = s.api_test_subject.text() or "Test from Crisp Automation"
        text = s.api_test_text.toPlainText().strip()
        import recipient_rules as rules
        if not to or rules.email_problem(to):
            s.api_test_result.setText("Type a valid email address (your own).")
            return
        if not text:
            s.api_test_result.setText("Type a message.")
            return
        if not W.ask(self, f"Send one real email to {to} through the Crisp API?",
                     "A new conversation is created in Crisp with this subject and message. Use your own address. "
                     "Nothing else is sent.", details=[("To", to), ("Subject", subject)],
                     confirm="Send test email", tone="danger"):
            return
        s.api_test_send.setEnabled(False)
        s.api_test_open.hide()
        s.api_test_result.setText("Sending, then reading it back from Crisp (up to about a minute)…")

        def work():
            try:
                report = crisp_api.send_test(self._api_factory(cfg), to, subject, text)
                self._api_send_signal.done.emit("send", report, None)
            except Exception as exc:  # noqa: BLE001
                self._api_send_signal.done.emit("send", None, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _api_test_sent(self, _kind, report, error):
        s = self.settings
        s.api_test_send.setEnabled(True)
        s.api_row.show_details(True)        # the result and Open in Crisp are in the Crisp API form
        if error or not report:
            s.api_test_result.setText(f"Test failed: {error}")
            return
        self._api_test_link = report.get("link", "")
        s.api_test_open.setVisible(bool(self._api_test_link))
        lines = ["Steps: " + ", ".join(report["steps"]) + "."]
        if report["error"]:
            lines.append(f"Problem: {report['error']}")
        if report["visible_message"]:
            lines.append("Crisp reports the message: delivered = " + (report["delivered"] or "not yet")
                         + ", read = " + (report["read"] or "not yet")
                         + (f", ignored = {report['ignored']}" if report["ignored"] else "") + ".")
        lines.append("Now check the inbox (and spam folder) of that address, and open the conversation in Crisp. "
                     "Tell Claude: did the email arrive, with the right subject and text?")
        s.api_test_result.setText("\n".join(lines))
        self._gui_line("Crisp API test email: " + " ".join(lines[:3]))

    def _api_factory(self, cfg: dict):
        return crisp_api.CrispAPI(cfg["website_id"], cfg["identifier"], cfg["key"])

    def _start_api_check(self, rows, campaign):
        if self._api_checking:
            W.inform(self, "A check is running", "An automatic status check is finishing. Try again in a moment.")
            return
        cfg = self._api_config()
        if not W.ask(self, f"Read {len(rows)} conversation(s) through the Crisp API?",
                     "Read-only: nothing is sent, changed or resolved. About 2 requests per conversation "
                     "(your token allows 10,000 a day). No browser window opens.",
                     details=[("Campaign", campaign or "All campaigns")], confirm="Start check"):
            return
        self._run_api_check(rows, campaign, cfg, quiet=False)

    def auto_check_statuses(self):
        """Every 30 min: re-read emails that are not yet replied (sent in the last 14 days),
        quietly, so each one gets a 'Read at' time within about 30 minutes."""
        if self.prefs.auto_check():
            self.sync_tracking(quiet=True)
        cfg = self._api_config()
        if (not self.prefs.auto_check() or not crisp_api.configured(cfg) or self._api_checking
                or self.runner.is_running() or self.queue_ctl.busy()):
            return          # never while a campaign sends: it shares the token's request limits
        if self.results.sync_history(sc.read_history(self.history_file)):
            self.results.save()
        since = (datetime.now() - timedelta(days=AUTO_CHECK_DAYS)).strftime("%Y-%m-%d %H:%M")
        rows = [x for x in self.results.rows("") if x.get("link") and x["status"] not in (cr.REPLIED, cr.FAILED)
                and (x.get("sent_at") or "") >= since]
        day = sc.now_dhaka().strftime("%Y-%m-%d")
        if not rows or self.prefs.api_requests_today(day) + 2 * len(rows) > AUTO_CHECK_DAILY_BUDGET:
            return
        self._run_api_check(rows, "", cfg, quiet=True)

    def _run_api_check(self, rows, campaign, cfg, quiet: bool):
        items = [(cr.rkey(x["campaign"], x["email"]), x["link"], x.get("sent_at", "")) for x in rows]
        self._api_stop.clear()
        self._api_checking, self._results_campaign, self._api_quiet = True, campaign, quiet
        r = self.results_page
        if not quiet:
            r.refresh.setEnabled(False)
            r.stop.show()
            r.progress.setValue(0)
            r.progress.show()
            r.progress_text.setText(f"Reading 0 of {len(items)} through the Crisp API…")
            self._gui_line(f"Status check (Crisp API, read-only) started for {len(items)} conversation(s).")

        def work():
            api = self._api_factory(cfg)
            out, error = [], ""
            for i, (key, link, sent_at) in enumerate(items, start=1):
                if self._api_stop.is_set():
                    error = "Stopped."
                    break
                try:
                    out.append((key, crisp_api.check(api, link, sent_at)))
                except crisp_api.CrispAPIError as exc:
                    error = str(exc)
                    break
                self._api_signal.progress.emit(i, len(items))
            self._api_requests_used = api.requests
            self._api_signal.done.emit(out, error)
        threading.Thread(target=work, daemon=True).start()

    def _api_progress(self, done, total):
        if self._api_quiet:
            return
        r = self.results_page
        r.progress.setValue(int(1000 * done / max(1, total)))
        r.progress_text.setText(f"Read {done} of {total} through the Crisp API…")

    def _api_check_done(self, results, error):
        self._api_checking = False
        quiet, self._api_quiet = self._api_quiet, False
        self.prefs.add_api_requests(sc.now_dhaka().strftime("%Y-%m-%d"), getattr(self, "_api_requests_used", 0))
        now = datetime.now()
        problems = {}
        if quiet:
            before = {k: self.results.recipients[k]["status"] for k, _r in results if k in self.results.recipients}
        for key, result in results:
            if result.get("problem"):
                problems[result["problem"]] = problems.get(result["problem"], 0) + 1
            if key in self.results.recipients:
                self.results.apply(key, result, now)
        if quiet:
            self.results.save()
            changed = [k for k, _r in results if k in before and self.results.recipients[k]["status"] != before[k]]
            if changed:
                news = {}
                for k in changed:
                    st = self.results.recipients[k]["status"]
                    news[st] = news.get(st, 0) + 1
                self._gui_line("Automatic check (Crisp API): " + ", ".join(f"{n} now {s.lower()}"
                                                                        for s, n in news.items()) + ".")
            if self.stack.currentIndex() == RESULTS:
                self.refresh_results()
            return
        if results:
            self.results.record_check(self._results_campaign or "(all)")
        self.results.save()
        r = self.results_page
        r.refresh.setEnabled(True)
        r.stop.hide()
        r.progress.hide()
        labels = {"not_found": "no longer in Crisp", "no_our_message": "without our message",
                  "no_link": "without a link"}
        extra = "; ".join(f"{n} {labels.get(k, k)}" for k, n in problems.items())
        r.progress_text.setText(f"Read {len(results)} conversation(s) through the Crisp API."
                                + (f" ({extra})" if extra else "") + (f" {error}" if error else ""))
        self._gui_line(f"Status check (Crisp API) finished: {len(results)} conversation(s) read."
                       + (f" {error}" if error else ""))
        self.refresh_results()
        if error and error != "Stopped.":
            W.inform(self, "Status check stopped", error)

    def _render_check_progress(self, s):
        r = self.results_page
        if s.eligible:
            r.progress.setValue(int(1000 * min(s.position, s.eligible) / s.eligible))
        r.progress_text.setText(s.step or "Checking…")

    def _status_check_finished(self, s):
        self._results_check = False
        out = self.data_dir / "results_check" / "observed.jsonl"
        merged = 0
        try:
            lines = out.read_text(encoding="utf-8").splitlines() if out.exists() else []
        except OSError:
            lines = []
        for line in lines:
            try:
                item = json.loads(line)
                when = datetime.strptime(item.get("observed_at", ""), "%Y-%m-%d %H:%M")
            except ValueError:
                continue
            if item.get("key") in self.results.recipients:
                self.results.apply(item["key"], item.get("result") or {}, when)
                merged += 1
        if merged:
            self.results.record_check(self._results_campaign or "(all)")
        self.results.save()
        r = self.results_page
        r.refresh.setEnabled(True)
        r.stop.hide()
        r.progress.hide()
        r.progress_text.setText(f"Checked {merged} conversation(s)."
                                + (f" {s.last_error}" if s.last_error else ""))
        self._gui_line(f"Status check finished: {merged} conversation(s) read.")
        self.last_state = s
        self._render_state(s)
        self.refresh_results()
        if s.last_error:
            W.inform(self, "Status check stopped", s.last_error)

    def export_results(self):
        rows = self._filtered_results()
        if not rows:
            W.inform(self, "Nothing to export", "No rows match the current filters.")
            return
        target, _ = QFileDialog.getSaveFileName(self, "Export campaign results",
                                                str(Path.home() / "campaign_results.csv"), "CSV files (*.csv)")
        if target:
            cr.export_csv(rows, Path(target))
            self.flash(self.results_page.export, "Exported")

    def add_failed_to_dnc(self):
        """Never automatic: the user confirms, and chooses the list file if none is set."""
        failed = sorted({x["email"] for x in self.results.rows(self._selected_campaign()) if x["status"] == cr.FAILED})
        if not failed:
            return
        path = self.campaign.dnc.text()
        if not path:
            path, _ = QFileDialog.getSaveFileName(self, "Do-not-contact list",
                                                  str(self.data_dir / "do_not_contact.csv"), "CSV files (*.csv)")
            if not path:
                return
        if not W.ask(self, f"Add {len(failed)} email(s) to the do-not-contact list?",
                     "They will be skipped in every future run.", details=[("List", path)], confirm="Add"):
            return
        target = Path(path)
        existing = rules_dnc = set()
        if target.exists():
            try:
                existing = {line.strip().lower() for line in target.read_text(encoding="utf-8-sig").splitlines()}
            except OSError:
                existing = set()
        with target.open("a", encoding="utf-8", newline="") as handle:
            if not target.exists() or target.stat().st_size == 0:
                handle.write("Email\n")
            for email in failed:
                if email not in existing and email not in rules_dnc:
                    handle.write(email + "\n")
        self.campaign.dnc.edit.setText(str(target))
        self.refresh_csv()
        self.flash(self.results_page.add_dnc, "Added")

    # ============================================================ preview / pause / ETA
    # ============================================================ campaigns and queue
    def prefs_parallel(self) -> int:
        return self.prefs.parallel()

    def _together_changed(self, on: bool):
        self.prefs.set_together(on)
        if self.queue_ctl.active:
            self.queue_ctl.fill()

    def _free_profile(self) -> Path:
        """The first Chromium profile no running Browser campaign is using (main one first)."""
        runners = [self.runner] + [r for _c, r in self.queue_ctl.slots.values()]
        used = {getattr(r, "profile_used", None) for r in runners if r.is_running()}
        k = 1
        while True:
            path = self.profile_dir if k == 1 else self.profile_dir.with_name(f"{self.profile_dir.name}_{k}")
            if path not in used:
                return path
            k += 1

    def _allow_one_more(self) -> bool:
        """A campaign is running and another should start: fine if a browser is free; otherwise
        offer to run one more at the same time (each in its own Chromium window, max 3)."""
        if self.queue_ctl.startable() is not None:
            return True
        manual = self.runner.is_running() and self.queue_ctl.slot_of_runner(self.runner) is None
        running = len(self.queue_ctl.running_ids()) + (1 if manual else 0)
        n = max(running, self.prefs.parallel()) + 1
        if n > 3:
            W.inform(self, "3 campaigns are already running", "That is the most at the same time. "
                     "Queue this one: it starts by itself when one of them ends.")
            return False
        if not W.ask(self, "Run at the same time?",
                     f"A campaign is already running. Start this one too, in its own Chromium window "
                     f"(browser {n})? The first time, log in to Crisp in that new window. The delay between "
                     "emails and the daily cap are shared, so in total it is not faster.",
                     confirm=f"Run {n} at the same time"):
            return False
        self.prefs.set_parallel(n)
        self.settings.parallel.edit.setText(str(n))
        return True

    def _save_parallel(self):
        try:
            self.prefs.set_parallel(int(self.settings.parallel.text() or 1))
            self.settings.parallel.set_state("help")
        except ValueError:
            self.settings.parallel.set_state("error", "Enter 1, 2 or 3.")
        self.settings.parallel.edit.setText(str(self.prefs.parallel()))
        self.refresh_campaigns()

    def _refresh_campaign_stats(self, items):
        cp = self.campaigns_page
        cap = str(self.campaign_values().get("daily_cap") or "").strip()
        sent = sc.sent_today(self.history_file)
        cp.m_sent_today.set(sent, f"/ {cap} daily cap" if cap else "")
        cp.m_queued.set(sum(1 for c in items if c.status == cs.QUEUED), "")
        scheduled = self.campaign_store.scheduled()
        cp.m_scheduled.set(len(scheduled), f"next {scheduled[0].schedule.get('at', '')[11:16]}" if scheduled else "")
        checks = len(getattr(self, "_team_claims", []) or [])
        unconfirmed = sum(1 for c in items if c.status == cs.UNCONFIRMED)
        need = checks + unconfirmed
        cp.m_checks.set(need, "")
        cp.m_checks.value.setStyleSheet(f"color: {self.tm.palette.danger};" if need else "")
        self.team_badge.setText(str(checks) if checks else "")

    def _next_scheduled(self):
        items = self.campaign_store.scheduled()
        return items[0] if items else None

    def _refresh_schedule_banner(self):
        c = self._next_scheduled()
        self.schedule_wrap.setVisible(c is not None)
        if c is None:
            return
        at = c.schedule.get("at", "")
        today = sc.now_dhaka().strftime("%Y-%m-%d")
        when = f"today at {at[11:16]}" if at.startswith(today) else f"{at} (Dhaka)"
        mode = (f"<b style='color: {self.tm.palette.danger}'>REAL SENDING</b>" if c.schedule.get("live")
                else "dry run, nothing is sent")
        more = len(self.campaign_store.scheduled()) - 1
        self.schedule_banner.set_text(
            f"<b>Next scheduled:</b> '{html.escape(c.name)}' {when} · {mode} · keep the app open and the "
            "computer awake." + (f" (+{more} more scheduled)" if more > 0 else ""))

    def cancel_next_schedule(self):
        c = self._next_scheduled()
        if c is None:
            return
        if not W.ask(self, f"Cancel the schedule of '{c.name}'?", "Nothing is sent. You can schedule it again "
                     "from Campaigns.", confirm="Cancel schedule"):
            return
        self.campaign_store.unschedule(c.id, "Schedule cancelled.")
        self.refresh_campaigns(select=c.id)

    def _campaign_action(self, fn):
        cid = self.campaigns_page.selected_id()
        if not cid:
            W.inform(self, "Choose a campaign", "Select a campaign in the list first.")
            return
        try:
            result = fn(cid)
        except ValueError as exc:
            W.inform(self, "Not possible", str(exc))
            return
        if self.queue_ctl.active and fn in (self.campaign_store.enqueue, self.campaign_store.run_next):
            self.queue_ctl.fill()             # the queue is running: start it now if a browser is free
        self.refresh_campaigns(select=getattr(result, "id", cid))

    def new_campaign(self):
        values = dict(CAMPAIGN_DEFAULTS)
        values.update({"campaign": "", "csv": "", "source": "csv", "sheet_tab": ""})
        self._apply_campaign_values(values)
        self.prefs.set_editing_campaign("")
        self._editor_runs = False
        self._update_editor_lock()
        self.campaign.show_step("recipients")
        self.navigate(EDITOR)
        self.campaign.campaign_name.edit.setFocus()

    def save_campaign(self):
        """Save the editor into its campaign (or create one the first time)."""
        cid = self.prefs.editing_campaign()
        if not self.campaign_store.get(cid):
            self.save_campaign_new()
            return
        try:
            c = self.campaign_store.update(cid, self.campaign_values())
            name = self.campaign.campaign_name.text()
            if name and name != c.name:
                self.campaign_store.rename(cid, name)
        except ValueError as exc:
            W.inform(self, "Not saved", str(exc))
            return
        self._gui_line(f"Campaign '{self.campaign_store.get(cid).name}' saved.")
        self.flash(self.campaign.save, "Saved")
        self._set_title(EDITOR)
        self.refresh_campaigns(select=cid)

    def save_and_queue(self):
        self.save_campaign()
        cid = self.prefs.editing_campaign()
        try:
            self.campaign_store.enqueue(cid)
        except (ValueError, KeyError) as exc:
            W.inform(self, "Not added to the queue", str(exc))
            return
        self.refresh_campaigns(select=cid)
        self.navigate(CAMPAIGNS)

    def save_campaign_new(self):
        v = self.campaign_values()
        name = self.campaign.campaign_name.text() or v.get("subject", "")
        c = self.campaign_store.add(name, v)
        self.prefs.set_editing_campaign(c.id)
        self._gui_line(f"Campaign '{c.name}' saved ({c.label}).")
        if not self.campaign.campaign_name.text():
            self.campaign.campaign_name.edit.setText(c.name)
        self.flash(self.campaign.save, "Saved")
        self._set_title(EDITOR)
        self.refresh_campaigns(select=c.id)

    def update_campaign(self):
        def do(cid):
            c = self.campaign_store.update(cid, self.campaign_values())
            self._gui_line(f"Campaign '{c.name}' updated from Campaign Setup.")
            return c
        self._campaign_action(do)

    def open_campaign(self):
        cid = self.campaigns_page.selected_id()
        c = self.campaign_store.get(cid)
        if c is None:
            W.inform(self, "Choose a campaign", "Select a campaign in the list first.")
            return
        self.prefs.set_editing_campaign(c.id)
        self._editor_runs = False
        self._apply_campaign_values(c.settings)
        self._update_editor_lock()
        self.campaign.show_step("recipients")
        self.navigate(EDITOR)

    def _apply_campaign_values(self, values: dict):
        c = self.campaign
        for key, f in c.fields().items():
            if key in values and key not in cs.APP_WIDE:
                f.edit.setText(values[key])
        c.skip_failed.setChecked(values.get("skip_failed") == "true")
        c.api_message.setPlainText(values.get("api_message", ""))
        c.ai_enabled.setChecked(values.get("ai_opener") == "true")
        c.ai_kind.set_value(values.get("ai_kind") or "opener")
        c.ai_products.setCurrentText(values.get("ai_products") or "Products")
        self._apply_send_mode(values.get("send_mode", "browser"))
        self.prefs.set_campaign_value("send_mode", values.get("send_mode", "browser") or "browser")
        source = values.get("source", "csv")
        self.prefs.set_source(source)
        self._apply_source(source)
        tab = values.get("sheet_tab", "")
        if tab:
            if c.sheet_tab.findText(tab) < 0:
                c.sheet_tab.addItem(tab)
            c.sheet_tab.setCurrentText(tab)
        self.refresh_csv()

    def delete_campaign(self):
        cid = self.campaigns_page.selected_id()
        c = self.campaign_store.get(cid)
        if c is None:
            return
        if W.ask(self, f"Delete campaign '{c.name}'?", "Its saved settings are removed. History, results and "
                 "your recipient files are kept.", confirm="Delete", tone="danger"):
            self._campaign_action(self.campaign_store.remove)

    def pause_campaign(self):
        cid = self.campaigns_page.selected_id()
        c = self.campaign_store.get(cid)
        if c is None:
            return
        if c.status == cs.PAUSED:
            self.queue_ctl.resume(cid)
        elif not self.queue_ctl.pause(cid):
            W.inform(self, "Not paused", "This campaign cannot be paused right now.")
        self.refresh_campaigns(select=cid)

    def stop_campaign(self):
        cid = self.campaigns_page.selected_id()
        if self.queue_ctl.stop(cid) == "idle":
            W.inform(self, "Not running", "Only a running campaign can be stopped. To skip a queued one, "
                     "remove it from the queue or pause it.")
        else:
            self._gui_line("Stop requested for this campaign: it stops before its next recipient.")
        self.refresh_campaigns(select=cid)

    # ============================================================ scheduled campaigns
    def schedule_campaign(self):
        """Pick a time, then confirm exactly what will happen (live or dry run, as the top
        switch is now). The campaign then starts by itself at that time."""
        cid = self.campaigns_page.selected_id()
        c = self.campaign_store.get(cid)
        if c is None:
            return
        if c.missing():
            W.inform(self, "Not ready", f"'{c.name}' is missing: {', '.join(c.missing())}.")
            return
        now = sc.now_dhaka().replace(tzinfo=None)
        at = schedule_dialog.ask_when(self, c.name, now)
        if not at:
            return
        if at <= now.strftime("%Y-%m-%d %H:%M"):
            W.inform(self, "Choose a later time", "The time must be in the future (Dhaka time).")
            return
        live = not self.dry_run()
        emails, _dups, note, error = self._campaign_plan(c)
        if error:
            W.inform(self, "Fix this campaign first", error)
            return
        count = note or f"{len(emails)} email(s) (counted now; it is counted again when it starts)"
        details = [("Campaign", c.name), ("When", f"{at} (Dhaka)"),
                   ("Mode", "REAL SENDING" if live else "Dry run, nothing is sent"),
                   ("Subject", c.settings.get("subject", "")), ("Send with", self._shortcut_text(c.settings)),
                   ("Recipients", count)]
        title = (f"Schedule REAL sending of '{c.name}' at {at}?" if live
                 else f"Schedule a dry run of '{c.name}' at {at}?")
        if not W.ask(self, title, "At that time the campaign starts by itself without asking again. The usual "
                     "rules apply (pace, daily cap, recently contacted, Stop). Change the top Dry Run switch "
                     "before scheduling to change the mode.", details=details,
                     confirm="Schedule real sending" if live else "Schedule dry run",
                     tone="danger" if live else "primary"):
            return
        try:
            self.campaign_store.schedule(cid, at, live)
        except ValueError as exc:
            W.inform(self, "Not scheduled", str(exc))
            return
        self._gui_line(f"Scheduled '{c.name}' for {at} (Dhaka, {'REAL SENDING' if live else 'dry run'}).")
        self.refresh_campaigns(select=cid)

    def check_schedules(self, now: str | None = None):
        """Every 30 s: start a scheduled campaign at its time (one at a time); mark it
        missed if it could not start within 15 minutes. Never sends late."""
        now = now or sc.now_dhaka().strftime("%Y-%m-%d %H:%M")
        start, missed = self.campaign_store.due(now)
        for c in missed:
            self._gui_line(f"Missed schedule: '{c.name}' ({c.note})")
        if missed:
            self.refresh_campaigns()
            W.inform(self, "Scheduled campaign missed",
                     "\n".join(f"'{c.name}': {c.note}" for c in missed))
        if not start or self.queue_ctl.active or self.runner.is_running() or self.queue_ctl.busy():
            return                 # waits (up to 15 minutes) for the current run to end
        c = start[0]
        live = bool(c.schedule.get("live"))
        c.schedule = {}
        self.campaign_store.run_next(c.id)
        self._gui_line(f"Scheduled start: '{c.name}' ({'REAL SENDING' if live else 'dry run'}).")
        self.queue_ctl.start(dry=not live, only=c.id)
        self.refresh_campaigns(select=c.id)

    def _campaign_plan(self, c):
        """(emails to send, duplicates, note, error) for the queue summary."""
        s = c.settings
        path = s.get("csv", "")
        if s.get("source") == "sheet":
            fresh = getattr(self, "_sheet_preview_key", None) == (s.get("sheet_url"), s.get("sheet_tab"))
            if not (fresh and self._sheet_preview_path().exists()):
                return [], 0, "Google Sheet: counted when it starts", ""
            path = str(self._sheet_preview_path())
        recent = sc.recent_days_value(s.get("recent_days"))
        shared = str(self._sheet_shared_path()) if s.get("source") == "sheet" else ""
        st = read_stats(path, s.get("reference", ""), s.get("row_from", ""), s.get("row_to", ""), s.get("dnc", ""),
                        history_file=str(self.history_file), campaign=c.name, recent_days=recent,
                        shared_file=shared, claim_expiry=self._shared_values()["claim_expiry"],
                        allow_resend=self.settings.allow_resend.isChecked())
        if not st.ok:
            return [], 0, "", st.error or "The recipient list could not be read."
        if st.range_error or st.dnc_error:
            return [], 0, "", st.range_error or st.dnc_error
        return [p["email"] for p in st.plan if p["send"]], st.duplicates, "", ""

    def run_queue(self, only: str = ""):
        only = only if isinstance(only, str) else ""     # clicked(bool) passes False
        store = self.campaign_store
        if self.queue_ctl.active:
            self.queue_ctl.fill()
            W.inform(self, "The queue is already running",
                     "Campaigns you add to the queue start by themselves as soon as a browser is free.")
            return
        if (self.runner.is_running() or self.queue_ctl.busy()) and not self._allow_one_more():
            return
        queued = [c for c in store.list() if c.status == cs.QUEUED and (not only or c.id == only)]
        if not queued:
            W.inform(self, "Nothing queued", "Select campaigns and click Add to queue first.")
            return
        plans, problems = {}, []
        for c in queued:
            emails, dups, note, error = self._campaign_plan(c)
            if error:
                problems.append(f"{c.name}: {error}")
            plans[c.id] = (emails, dups, note)
        if problems:
            W.inform(self, "Fix these campaigns first", "\n".join(problems))
            return
        v = self.campaign_values()
        dry = self.dry_run()
        try:
            delay = 40.0 if v.get("random_delay") == "true" else float(v.get("delay") or 3)
        except ValueError:
            delay = 3.0
        cap = sc.optional_int(v.get("daily_cap", ""), "Daily cap") if v.get("daily_cap") else None
        summ = cs.queue_summary(queued, plans, delay, cap, sc.sent_today(self.history_file) if not dry else 0)
        k = len(queued)
        rows = [(str(i + 1), r["name"], r["subject"], r["shortcut"], str(r["listed"]), str(r["duplicates"]),
                 str(r["overlap"]), str(r["to_send"]) if not r["note"] else r["note"])
                for i, r in enumerate(summ["rows"])]
        parallel = self.prefs.parallel()
        lines = [("DRY RUN: nothing is sent." if dry else
                  "REAL SENDING: emails go out through Crisp and each sent row is marked. This can't be undone."),
                 f"{k} campaign(s), {summ['total']} email(s) in total, {cs.duration_text(summ['seconds'])} "
                 f"(delay {delay:.0f} s between emails, shared by all campaigns)."]
        if summ["overlaps"]:
            lines.append(f"{len(summ['overlaps'])} person(s) are in more than one campaign: only the first "
                         "campaign emails them.")
        if cap is not None and summ["capped"] < summ["total"]:
            lines.append(f"Daily cap {cap}: only {summ['capped']} can go out today; the queue stops there.")
        if any(r["note"] for r in summ["rows"]):
            lines.append("Google Sheet campaigns are counted when they start (click Test connection to count now).")
        if parallel > 1:
            lines.append(f"{parallel} campaigns run at the same time, each in its own browser window and Crisp "
                         "login, all on your Crisp account and the same sending limits.")
        columns = ("#", "Campaign", "Subject", "Shortcut(s)", "Listed", "Duplicates", "In an earlier campaign",
                   "Will send")
        n = summ["total"]
        names = ", ".join(c.name for c in queued)
        if dry:
            title, confirm = f"Dry run {k} campaign(s)?", "Start dry run"
        else:
            title = f"Send {n} real email{'s' if n != 1 else ''} in {k} campaign{'s' if k != 1 else ''}?"
            confirm = f"Send {n} emails: {names}" if len(names) < 60 else f"Send {n} emails in {k} campaigns"
        if not show_preview(self, title, "\n".join(lines), rows, confirm=confirm, danger=not dry, columns=columns):
            return
        self.queue_ctl.start(dry, only=only)

    def launch_campaign(self, c, runner, slot: int, dry: bool) -> str | None:
        """Start one campaign (called by the queue). App-wide pace values come from the app."""
        v = dict(c.settings)
        current = self.campaign_values()
        for key in cs.APP_WIDE:
            v[key] = current.get(key, "")
        v.update(self._shared_values())
        v["data_dir"] = str(self.data_dir)
        v["campaign"] = c.name
        v["retry_only"] = "false"
        v["workcopy_tag"] = c.id
        v["api_messages"] = json.dumps(sc.split_messages(v.get("api_message", "")))
        v["api_config"] = str(self.api_config_path)
        v["mail_config"] = str(self.mail_config_path)
        v["admin_config"] = str(self.admin_config_path)
        ai_on = v.get("send_mode") in TEXT_MODES and v.get("ai_opener") == "true"
        v["ai_openers_file"] = (str(ai_openers.OpenerStore(self.data_dir / "ai_openers", c.name).path)
                                if ai_on and v.get("ai_kind") != "body" else "")
        v["ai_emails_file"] = (str(ai_emails.EmailStore(self.data_dir / "ai_emails", c.name).path)
                               if ai_on and v.get("ai_kind") == "body" else "")
        v["recent_days"] = str(sc.recent_days_value(v.get("recent_days")))   # 0 = other campaigns may email them
        profile = self._free_profile()
        if slot == 0:
            return self._start_agent(v, dry, label=f"campaign '{c.name}'", profile=profile)
        v["history_file"] = str(self.history_file)
        v["pace_file"] = str(self.data_dir / "pace.json")
        try:
            run_dir = sc.new_run_dir(self.runs_root, dry)
        except FileExistsError:
            run_dir = sc.new_run_dir(self.runs_root / f"browser{slot + 1}", dry)
        v["run_dir"] = str(run_dir)
        settings = dict(v, dry_run=dry, app_version=APP_VERSION, started=sc.stamp())
        (run_dir / "settings.json").write_text(json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")
        runner.run_log = (run_dir / "run.log").open("a", encoding="utf-8")
        runner.run_dir = str(run_dir)
        err = runner.start(v, dry, profile)
        if err:
            runner.run_log.close()
            runner.run_log = None
        return err

    def _queue_progress(self):
        if self.queue_ctl.busy():
            self.refresh_campaigns()

    @staticmethod
    def _send_with_text(s: dict) -> str:
        """Campaigns table: how a campaign sends (Browser shows its shortcut)."""
        mode = s.get("send_mode") or "browser"
        if mode == "email":
            return "My email"
        if mode == "api":
            return "Crisp API"
        return "Browser · " + s.get("shortcut", "") if s.get("shortcut") else "Browser"

    def refresh_campaigns(self, select: str = ""):
        cp = self.campaigns_page
        select = select or cp.selected_id()
        store = self.campaign_store
        items = store.list()
        cp.table.setRowCount(len(items))
        for r, c in enumerate(items):
            s = c.settings
            pos = str(store.queue.index(c.id) + 1) if c.id in store.queue else ""
            status = c.label
            runner = self.queue_ctl.runner_of(c.id)
            st = runner.state if runner is not None else None
            if c.status == cs.SCHEDULED and c.schedule:
                status += f" {c.schedule.get('at', '')[11:16]} · {'LIVE' if c.schedule.get('live') else 'dry run'}"
            if st is not None and runner.is_running():
                status += f" · {st.processed}/{st.eligible or '?'}"
                if self.queue_ctl.slot_of(c.id):
                    status += f" · browser {self.queue_ctl.slot_of(c.id) + 1}"
            last = c.last
            last_text = ""
            if last:
                last_text = (("dry run: " if last.get("dry_run") else "") + f"{last.get('completed', 0)} done, "
                             f"{last.get('failed', 0)} failed"
                             + (f", {last.get('elsewhere')} by others" if last.get("elsewhere") else ""))
            source = (f"Sheet · {s.get('sheet_tab', '')}" if s.get("source") == "sheet"
                      else Path(s.get("csv", "")).name)
            subjects = sc.split_subjects(s.get("subject", ""))
            subject = f"{len(subjects)} subjects (A/B)" if len(subjects) > 1 else s.get("subject", "")
            values = (pos, c.name, status, source, subject, self._send_with_text(s), last_text, c.note)
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                if col == 1:
                    item.setData(Qt.UserRole, c.id)
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                if col == 2:
                    item.setData(W.ChipDelegate.TONE, CHIP_TONE.get(c.status, "neutral"))
                if col == 4 and len(subjects) > 1:
                    item.setToolTip("\n".join(subjects))
                cp.table.setItem(r, col, item)
            if c.id == select:
                cp.table.selectRow(r)
        cp.table.resizeColumnsToContents()
        cp.empty.setVisible(not items)
        notes = list(getattr(self, "_restore_notes", []))      # scheduled ones: the banner under the top bar
        unconfirmed = [c.name for c in items if c.status == cs.UNCONFIRMED]
        if unconfirmed:
            notes.append("Unconfirmed: " + ", ".join(unconfirmed) + ". Check the last conversation in Crisp, "
                         "then click I checked Crisp.")
        cp.banner.set_text(" ".join(dict.fromkeys(notes)))
        cp.banner.setVisible(bool(notes))
        self._refresh_schedule_banner()
        self._refresh_campaign_stats(items)
        running = [c.name for c in store.running()]
        queued = sum(1 for c in items if c.status == cs.QUEUED)
        cp.queue_status.setText(
            ("Queue running. " if self.queue_ctl.active else "Queue idle. ")
            + (f"Running: {', '.join(running)}. " if running else "")
            + f"{queued} queued. "
            + ("One campaign at a time." if self.prefs.parallel() == 1
               else f"Up to {self.prefs.parallel()} at the same time."))
        self._update_campaign_buttons()

    def _update_campaign_buttons(self):
        cp = self.campaigns_page
        c = self.campaign_store.get(cp.selected_id())
        has = c is not None
        running = has and self.queue_ctl.runner_of(c.id) is not None
        in_queue = has and c.id in self.campaign_store.queue
        show = {
            cp.open_sel: has,                              # a running one opens view-only
            cp.duplicate: has,
            cp.delete: has and not running,
            cp.enqueue: has and c.status not in (cs.QUEUED, cs.RUNNING, cs.PAUSED, cs.UNCONFIRMED),
            cp.dequeue: has and c.status in (cs.QUEUED, cs.PAUSED) and not running,
            cp.up: in_queue and not running,
            cp.down: in_queue and not running,
            cp.run_next: has and not running and c.status == cs.QUEUED,
            cp.pause: has and c.status in (cs.QUEUED, cs.PAUSED, cs.RUNNING),
            cp.stop: running,
            cp.checked: has and c.status == cs.UNCONFIRMED,
            cp.schedule: has and not running and c.status not in (cs.UNCONFIRMED, cs.SCHEDULED, cs.PAUSED),
            cp.unschedule: has and c.status == cs.SCHEDULED,
        }
        for b, on in show.items():                     # like the prototype: all shown, greyed out when n/a
            b.setEnabled(on)
            b.setVisible(on or b not in (cp.checked, cp.unschedule))   # these two only when they apply
        cp.actions._relayout(force=True)
        cp.pause.setText("Resume" if has and c.status == cs.PAUSED else "Pause")
        queued = any(x.status == cs.QUEUED for x in self.campaign_store.campaigns.values())
        cp.run_queue.setText("Run queue (dry run)" if self.dry_run() else "Run queue: LIVE")
        cp.run_queue.setObjectName("primary" if self.dry_run() else "danger")
        cp.run_queue.style().unpolish(cp.run_queue)
        cp.run_queue.style().polish(cp.run_queue)
        cp.run_queue.setEnabled(not self.queue_ctl.active and queued)
        cp.stop_queue.setVisible(self.queue_ctl.active)
        self._update_editor_lock()                         # a campaign may have started or ended

    # ============================================================ run rows, lists, team
    RESULT_TEXT = {"sent": "Sent", "dry-run": "Dry run passed", "skipped": "Skipped (before Send)",
                   "failed": "Failed", "other runner": "Taken by another runner"}

    def _sync_run_rows(self, s):
        """Append new per-recipient results to the Run table (fast for thousands). The last row
        is the recipient being worked on right now, with its current step."""
        model = self.run_rows
        if self._run_pending:
            model.pop()
            self._run_pending = False
        have = len(model.rows)
        if len(s.history) < have:
            model.set_rows([])
            have = 0
        now = datetime.now().strftime("%H:%M:%S")

        def row(n, email, result):
            version, subject = s.variants.get(email, ("", ""))
            return (str(n), email, version, subject, result, now)
        new = [row(have + i + 1, email, self.RESULT_TEXT.get(outcome, outcome))
               for i, (email, outcome) in enumerate(s.history[have:])]
        if new:
            model.append(new)
        done = {email for email, _ in s.history}
        if self.runner.is_running() and s.current_email and s.current_email not in done:
            model.append([row(len(model.rows) + 1, s.current_email, (s.step or "Working") + "…")])
            self._run_pending = True
        if new or self._run_pending:
            self.activity.rows.scrollToBottom()
        self.activity.rows_empty.setVisible(not model.rows)

    def refresh_lists(self):
        lp = self.lists_page
        st = self.stats
        v = self.campaign_values()
        source = (f"Google Sheet · tab {v.get('sheet_tab') or '?'}" if v.get("source") == "sheet"
                  else (Path(v["csv"]).name if v.get("csv") else "no list chosen"))
        name = self.campaign_name(v) if v.get("subject") or v.get("campaign") else "New campaign"
        lp.source.setText(f"{name} · {source}")
        if not st.ok or st.range_error:
            lp.error.set_text(st.error or st.range_error or "The list could not be read.")
            lp.error.setVisible(bool(v.get("csv") or v.get("source") == "sheet"))
            lp.summary.setText("")
            self.list_rows.set_rows([])
            lp.empty.setVisible(True)
            return
        lp.error.hide()
        lp.summary.setText(st.preview())
        rows = preview_rows(st.plan, v)
        base_cols = ("Row", "Email", "Name used", "Subject", "Shortcut", "Segment", "Reference", "Action")
        if self._ai_body_mode(v):
            store = self._ai_email_store(v)
            self.list_rows.columns = base_cols + ("AI offer", "AI email (double-click to read, edit or approve)")

            def cell(email, action):
                item = store.item(email)
                if not item.get("body"):
                    return ("", "—" if action == "Send" else "")
                flag = "" if ai_emails.ready(item) else f"⚠ {item.get('check')}: "
                return (item.get("offer", ""), flag + " ".join(item["body"].split())[:160])
            rows = [tuple(r) + cell(r[1], r[-1]) for r in rows]
        elif v.get("send_mode") in TEXT_MODES and v.get("ai_opener") == "true":
            store = self._ai_store(v)
            self.list_rows.columns = base_cols + ("AI opening line (double-click to edit)",)
            rows = [tuple(r) + ((store.get(r[1]) or ("—" if r[-1] == "Send" else "")),) for r in rows]
        else:
            self.list_rows.columns = base_cols
        mode = lp.filter.value() or "all"
        if mode == "send":
            rows = [r for r in rows if r[7] == "Send"]
        elif mode == "skip":
            rows = [r for r in rows if r[7] != "Send"]
        elif mode == "recent":                     # who another campaign emailed lately, and which one
            rows = [r for r in rows if r[7].startswith(rules.ACTIONS[rules.RECENT])]
        self.list_rows.set_rows(rows)
        lp.empty.setVisible(not rows)
        lp.empty.setText("No rows to show." if st.plan else "The list has no rows.")

    def _team_source(self):
        v = self.campaign_values()
        if v.get("source") != "sheet" or not v.get("sheet_url") or not v.get("sheet_tab"):
            return None
        return v["sheet_url"], v["sheet_tab"], v["google_key"]

    def refresh_team(self, auto: bool = False):
        tp = self.team_page
        src = self._team_source()
        if src is None:
            tp.info.set_text("Team activity is shown for Google Sheet campaigns. Open one in Campaigns "
                             "(this campaign uses a CSV file).")
            tp.info.show()
            tp.status.setText("")
            self.team_rows.set_rows([])
            self.check_rows.set_rows([])
            return
        tp.info.hide()
        if getattr(self, "_team_busy", False):
            return
        self._team_busy = True
        if not auto:
            tp.status.setText("Reading the Sheet…")
        expiry = int(self._shared_values()["claim_expiry"])

        def work():
            import claims
            try:
                sheet = self._sheet_factory(*src)
                snap = claims.snapshot_from_raw(claims.read_raw(sheet), expiry_min=expiry)
                self._team_signal.done.emit("team", snap, None)
            except Exception as exc:  # noqa: BLE001
                self._team_signal.done.emit("team", None, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _team_done(self, kind, snap, error):
        self._team_busy = False
        tp = self.team_page
        if kind == "resolved":
            if error:
                W.inform(self, "Not recorded", error)
            self.refresh_team()
            return
        if error:
            tp.status.setText(f"Could not read the Sheet: {error}")
            return
        team = snap.team()
        rows = [(t["runner"], t["campaign"], t["state"], t["sent"], t["claimed"], t["needs_check"],
                 "—" if t["last_seen_min"] is None else f"{t['last_seen_min']} min ago") for t in team]
        self.team_rows.set_rows(rows)
        active = sum(1 for t in team if t["state"] in ("Running", "Paused"))
        tp.status.setText(f"{active} running now · {len(team)} run(s) on this Sheet · "
                          f"updated {datetime.now():%H:%M:%S} (every 30 s while this page is open)")
        self._team_claims = snap.needs_check()
        self._refresh_campaign_stats(self.campaign_store.list())
        self.check_rows.set_rows([(c.email, c.state, c.runner, c.campaign, c.updated_at) for c in self._team_claims])
        for b in (tp.mark_sent, tp.mark_not_sent):
            b.setEnabled(bool(self._team_claims))

    def _selected_check(self):
        tp = self.team_page
        rows = tp.checks.selectionModel().selectedRows() if tp.checks.selectionModel() else []
        if not rows or rows[0].row() >= len(self._team_claims):
            W.inform(self, "Choose a recipient", "Select a row in Needs a check in Crisp first.")
            return None
        return self._team_claims[rows[0].row()]

    def open_check_in_crisp(self):
        """The conversation of an unconfirmed send; without a saved link, the inbox + the email copied."""
        claim = self._selected_check()
        if claim is None:
            return
        email = claim.email.strip().lower()
        links = [r.get("Link", "") for r in sc.read_history(self.history_file)
                 if r.get("Email", "").strip().lower() == email and r.get("Link")]
        if links:
            QDesktopServices.openUrl(QUrl(links[-1]))
            return
        website = self._api_config().get("website_id") or self._website_from_history()
        QGuiApplication.clipboard().setText(claim.email)
        QDesktopServices.openUrl(QUrl(f"https://app.crisp.chat/website/{website}/inbox/" if website
                                      else "https://app.crisp.chat/"))
        self.team_page.status.setText(f"No saved link for {claim.email}: opened the Crisp inbox and copied the "
                                      "email. Paste it into Crisp's search.")

    def resolve_check(self, was_sent: bool):
        tp = self.team_page
        claim = self._selected_check()
        if claim is None:
            return
        what = "WAS sent" if was_sent else "was NOT sent"
        if not W.ask(self, f"Record that {claim.email} {what}?",
                     ("It then counts as sent for every runner." if was_sent else
                      "It can then be emailed again by any runner.") + " Only record what you saw in Crisp.",
                     confirm="Record it", tone="danger" if not was_sent else "primary"):
            return
        src = self._team_source()
        who = self._shared_values()["runner_name"] or "this computer"

        def work():
            import claims
            try:
                sheet = self._sheet_factory(*src)
                claims.Claims(sheet, "").resolve_manually(claim.email, claim.run, was_sent, who)
                self._team_signal.done.emit("resolved", None, None)
            except Exception as exc:  # noqa: BLE001
                self._team_signal.done.emit("resolved", None, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def campaign_name(self, v: dict | None = None) -> str:
        v = v or self.campaign_values()
        return (v.get("campaign") or "").strip() or (v.get("subject") or "").strip()

    def show_recent_skips(self):
        self.lists_page.filter.set_value("recent")
        self.navigate(LISTS)
        self.refresh_lists()

    def show_row_preview(self):
        """Per-row table of what a run would do. Sends nothing, writes nothing."""
        self.refresh_csv()
        st = self.stats
        if not st.ok or st.range_error:
            W.inform(self, "Nothing to preview", st.error or st.range_error or "Check the campaign settings.")
            return
        v = self.campaign_values()
        show_preview(self, "Preview: what a run would do", st.preview(), preview_rows(st.plan, v))

    def toggle_pause(self):
        if not self.runner.is_running():
            return
        if self.runner.pause_requested():
            self.runner.resume()
            self._gui_line("Resume requested.")
        elif self.runner.pause():
            self._gui_line("Pause requested: the run pauses after the current recipient (never mid-send).")
            self.activity.step.setText("Pausing after the current recipient…")
        self._render_state(self.runner.state)

    def _render_eta(self, s):
        a = self.activity
        if s is None or not self.runner.is_running() or not s.eligible:
            a.eta.setText("")
            return
        if s.paused:
            a.eta.setText("Paused")
            a.recipient.setText(f"Paused after {s.paused_after}. Press Resume to continue with the next recipient.")
            return
        seconds = rs.eta_seconds(s, time.monotonic())
        finish = datetime.now() + timedelta(seconds=seconds)
        mins = max(1, round(seconds / 60))
        text = (f"about {mins} min left · done by {finish:%H:%M}" if seconds > 0
                else f"{s.processed} of {s.eligible} done")
        a.eta.setText(text)

    def _close_run_log(self):
        if self._run_log:
            try:
                self._run_log.close()
            except OSError:
                pass
        self._run_log = None

    def _limits_text(self, v: dict) -> str:
        parts = []
        if v.get("max_per_run"):
            parts.append(f"max {v['max_per_run']} per run")
        if v.get("daily_cap"):
            parts.append(f"daily cap {v['daily_cap']}")
        if v.get("send_window"):
            parts.append(f"window {v['send_window']}")
        if v.get("start_at"):
            parts.append(f"starts {v['start_at']}")
        parts.append("random 20–60 s delay" if v.get("random_delay") == "true" else f"{v.get('delay') or 3} s delay")
        return ", ".join(parts) + " (Dhaka time)" if (v.get("send_window") or v.get("start_at")) else ", ".join(parts)

    # =============================================================== history
    def _run_dirs(self) -> list[Path]:
        if not self.runs_root.is_dir():
            return []
        return sorted((p for p in self.runs_root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)

    def refresh_history(self):
        h = self.history
        self._sent7 = sc.sent_last_days(self.history_file, 7)
        h.sent7.setText(f"Real emails sent in the last 7 days: {self._sent7} (from history.csv).")
        dirs = self._run_dirs()
        h.table.setRowCount(len(dirs))
        for r, path in enumerate(dirs):
            try:
                info = json.loads((path / "summary.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                info = {"outcome": "Running" if path == self.run_dir and self.runner.is_running() else "Unfinished"}
            started = path.name[:17].replace("_", " ")
            started = f"{started[:13]}:{started[13:15]}" if len(started) >= 15 else started
            mode = info.get("mode") or ("dry" if path.name.endswith("_dry") else "live")
            values = (started, "Dry run" if mode == "dry" else "Real", str(info.get("outcome", "")),
                      str(info.get("sent", "")), str(info.get("failed", "")), str(info.get("skipped", "")))
            for c, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.UserRole, str(path))
                h.table.setItem(r, c, item)
        h.empty.setVisible(not dirs)
        if dirs and h.table.currentRow() < 0:
            h.table.selectRow(0)
        self._update_run_metrics()

    def _selected_run(self) -> Path | None:
        item = self.history.table.item(self.history.table.currentRow(), 0)
        return Path(item.data(Qt.UserRole)) if item else None

    def _open_folder(self, path: Path):
        Path(path).mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def open_selected_run(self):
        path = self._selected_run()
        if path:
            self._open_folder(path)

    def export_report(self):
        path = self._selected_run()
        report = path / "report.csv" if path else None
        if not report or not report.exists():
            W.inform(self, "No report for this run", "A report is written when a run gets past the login step.")
            return
        target, _ = QFileDialog.getSaveFileName(self, "Export run report", str(Path.home() / f"report-{path.name}.csv"),
                                                "CSV files (*.csv)")
        if target:
            shutil.copyfile(report, target)
            self.flash(self.history.export_report, "Exported")

    def copy_diagnostics(self):
        settings = self.campaign_values()
        try:
            path = build_zip(self.data_dir / "diagnostics", ROOT, self.activity.log.toPlainText(), settings,
                             self.profile_dir, self.history_file)
        except OSError as exc:
            W.inform(self, "Could not create diagnostics", str(exc))
            return
        QGuiApplication.clipboard().setText(str(path))
        self.history.diag_status.setText(f"Saved and path copied: {path}")
        self.flash(self.history.copy_diag, "Copied")

    # ============================================================== settings
    def open_profile_folder(self):
        path = self.profile_dir
        if not path.exists():
            W.inform(self, "Profile not created yet",
                     "The browser profile folder is created the first time the agent opens Chromium.",
                     details=[("Location", str(path))])
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    # =============================================================== updates
    def check_updates_on_start(self):
        """Called by gui_app.py only, so tests never touch the network."""
        QTimer.singleShot(2000, self.check_updates)

    def check_updates(self):
        if self.updater.check():
            self._update_status("Checking for updates…")
            self.settings.check_updates.setEnabled(False)

    def _update_status(self, text: str):
        self.settings.update_status.setText(text)
        self.settings.check_updates.setEnabled(not self.updater.busy)

    def _update_checked(self, release, text: str):
        self._update_status(text)
        self.settings.install_update.setVisible(release is not None)
        foot = f"Version {APP_VERSION}"
        self.version_label.setText(f"{foot} · v{release.version} available" if release else foot)
        # Settings has tabs now: the sidebar line opens Settings > App, where Update now is.
        self.version_label.setCursor(Qt.PointingHandCursor if release else Qt.ArrowCursor)
        self.version_label.setToolTip("Open Settings > App to update" if release else "")
        self.version_label.mousePressEvent = (
            (lambda _e: (self.navigate(SETTINGS), self.settings.show_tab("app"))) if release
            else (lambda _e: None))

    def install_update(self):
        rel = self.updater.release
        if rel is None or self.updater.busy:
            return
        if self.runner.is_running():
            W.inform(self, "Stop the run first",
                     "Updating restarts the app. Wait for the run to finish (or stop it), then update.")
            return
        if not W.ask(self, f"Update to version {rel.version}?",
                     "The app downloads the new version, checks it, backs up the current code, then restarts. "
                     "Your settings, CSV files, history, Crisp login and logs are not touched. "
                     "If anything fails, the current version is restored automatically.",
                     details=[("Current", APP_VERSION), ("New", rel.version), ("Backup", f"backups/{APP_VERSION}")],
                     confirm="Update and restart"):
            return
        if self.updater.install():
            self.settings.install_update.setEnabled(False)
            self.campaign.start.setEnabled(False)
            self.run_button.setEnabled(False)
            self._update_status(f"Installing version {rel.version}…")

    def _update_install_failed(self, text: str):
        self._update_status("Update failed. Your current version still works.")
        self.settings.install_update.setEnabled(True)
        self.campaign.start.setEnabled(True)
        self.run_button.setEnabled(True)
        W.inform(self, "Update failed", text)

    def _update_installed(self, backup: str):
        self._update_status("Update installed. Restarting…")
        res = QProcess.startDetached(sys.executable, [str(ROOT / "gui_app.py")], str(ROOT))
        started = res[0] if isinstance(res, tuple) else bool(res)
        if not started:
            W.inform(self, "Update installed", "Close the app and open it again to use the new version.",
                     details=[("Old code backup", backup)])
            return
        self.close()

    # ================================================================ close
    def closeEvent(self, event):
        extra = [r for _cid, r in self.queue_ctl.slots.values() if r is not self.runner and r.is_running()]
        if any(not (r.state and r.state.paused) for r in extra) and not (
                self.runner.is_running() and not (self.runner.state and self.runner.state.paused)):
            if not W.ask(self, "Quit while campaigns are running?",
                         "Quitting stops them immediately. A campaign that was sending is marked "
                         "\"Unconfirmed\": check its last conversation in Crisp before running it again.",
                         confirm="Stop and quit", tone="danger"):
                event.ignore()
                return
        state = self.runner.state
        if self.runner.is_running() and not (state is not None and state.paused):
            if not W.ask(self, "Quit while the agent is running?",
                         "Quitting stops the agent immediately. If an email is being sent right now, the CSV row "
                         "might not get marked. Check the last conversation in Crisp before running again.",
                         confirm="Stop and quit", tone="danger"):
                event.ignore()
                return
        self.queue_ctl.close_all()
        if self.runner.is_running() and state is not None and state.paused:
            # Paused = between two recipients, nothing in flight: close like a stopped run.
            self.runner.request_stop()
            self.runner.force_stop()
            self.runner.proc.waitForFinished(5000)
            self.prefs.clear_recovery()
            self.prefs.set_last_run({"finished_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                     "mode": "dry" if state.dry_run else "real", "outcome": "stopped",
                                     "sent": state.sent_confirmed, "completed": state.completed,
                                     "failed": state.failed, "eligible": state.eligible,
                                     "error": f"Closed while paused after {state.paused_after}"})
        elif self.runner.is_running():
            self.runner.force_stop()
            self.runner.proc.waitForFinished(5000)
        self.prefs.set_geometry(self.saveGeometry())
        self.prefs.sync()
        event.accept()

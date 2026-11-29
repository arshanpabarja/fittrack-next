from PyQt6.QtCore import Qt, QThreadPool, QTimer
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QMainWindow, QStackedWidget, QVBoxLayout, QWidget

from app.domain.models import AppSession
from app.integrations.pos import FakePosTerminal
from app.ui.pages.dashboard import DashboardPage
from app.ui.pages.login import ManagerLoginPage
from app.ui.pages.members import MembersPage
from app.ui.pages.pending import PendingApplicationsPage
from app.ui.pages.attendance import AttendancePage
from app.ui.pages.reports import ReportsPage
from app.ui.pages.settings import SettingsPage
from app.ui.pages.coaches import CoachesPage
from app.ui.pages.walk_in import WalkInSignupPage
from app.ui.pages.admin import AdminPanelPage
from app.ui.pages.audit import ManagerAuditPage
from app.ui.pages.updates import DesktopUpdatesPage
from app.ui.pages.recovery import RenewalRecoveryPage
from app.ui.widgets import Sidebar, TopBar
from app.ui.workers import TaskWorker


class MainWindow(QMainWindow):
    PROTECTED_PAGES = {"members", "coaches", "reports", "settings", "admin", "audit", "recovery", "updates"}
    PUBLIC_PAGES = {"dashboard", "attendance", "walk_in", "pending", "manager_login"}

    def __init__(self, settings, services):
        super().__init__()
        self.settings = settings
        self.services = services
        self.session = AppSession()
        self.pool = QThreadPool.globalInstance()
        self.pool.setMaxThreadCount(4)
        self.pending_page = "dashboard"
        self.current_page = "dashboard"
        self.back_page = "dashboard"
        self.pages = {}

        self.setWindowTitle("Life Box | باشگاه ورزشی لایف‌باکس")
        self.resize(1280, 820)
        self.setMinimumSize(900, 650)
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)

        root = QWidget()
        root.setObjectName("appRoot")
        layout = QHBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        logo = settings.assets_dir / "icons" / "gym-logo-transparent.png"
        self.sidebar = Sidebar(logo)
        self.sidebar.navigation_requested.connect(self.navigate)
        self.sidebar.logout_requested.connect(self._manager_logout)
        content = QWidget()
        content.setObjectName("contentArea")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        self.top_bar = TopBar()
        self.top_bar.back_requested.connect(self._go_back)
        self.stack = QStackedWidget()
        self.stack.setObjectName("pageStack")
        content_layout.addWidget(self.top_bar)
        if isinstance(self.services.enrollment.pos, FakePosTerminal):
            warning = QLabel("حالت آزمایشی کارتخوان فعال است؛ هیچ وجهی از کارت برداشت نمی‌شود.")
            warning.setWordWrap(True)
            warning.setStyleSheet("background: #fff3cd; color: #664d03; padding: 12px;")
            content_layout.addWidget(warning)
        content_layout.addWidget(self.stack, 1)
        layout.addWidget(self.sidebar)
        layout.addWidget(content, 1)
        self.setCentralWidget(root)

        self._register_pages()
        self.cloud_busy = False
        if self.services.cloud_sync:
            self.cloud_timer = QTimer(self)
            self.cloud_timer.timeout.connect(self._run_cloud_sync)
            self.cloud_timer.start(30_000)
            QTimer.singleShot(4_000, self._run_cloud_sync)
            self.statusBar().showMessage('اتصال سایت: در انتظار همگام‌سازی')
        self.auto_checkout_timer = QTimer(self)
        self.auto_checkout_timer.timeout.connect(self._run_auto_checkout)
        self.auto_checkout_timer.start(60_000)
        QTimer.singleShot(2_000, self._run_auto_checkout)
        self.navigate("dashboard")

    def _register(self, key, widget):
        self.pages[key] = widget
        self.stack.addWidget(widget)

    def _register_pages(self):
        dashboard = DashboardPage(
            self.services.dashboard,
            self.pool,
            self.settings.assets_dir / "icons" / "site-signup-qr.png",
            "lifeboxgym.com/signup"
        )
        dashboard.action_requested.connect(self.navigate)
        self._register("dashboard", dashboard)
        walk_in = WalkInSignupPage(
            self.services.walk_in,
            self.pool,
            self.settings.project_root / "models",
            self.services.camera_indices,
        )
        walk_in.member_created.connect(self._refresh_face_index)
        self._register("walk_in", walk_in)
        members = MembersPage(
            self.services.members,
            self.pool,
            self.services.walk_in,
            self.settings.project_root / "models",
            self.services.camera_indices,
            attendance_service=self.services.attendance,
        )
        members.face_index_refresh_requested.connect(self._refresh_face_index)
        self._register("members", members)
        pending = PendingApplicationsPage(
            self.services.pending,
            self.services.enrollment,
            self.pool,
            self.settings.project_root / "models",
            self.services.camera_indices,
        )
        pending.membership_activated.connect(self._refresh_face_index)
        self._register("pending", pending)
        attendance = AttendancePage(
            self.services.attendance,
            self.pool,
            self.settings.project_root / "models",
            self.services.camera_indices,
            self.services.members,
            self.services.walk_in,
        )
        attendance.completed.connect(self._attendance_completed)
        members.attendance_recorded.connect(self._attendance_state_changed)
        self._register("attendance", attendance)
        self._register("reports", ReportsPage(self.services.reports, self.pool))
        self._register("audit", ManagerAuditPage(self.services.audit, self.pool))
        self._register(
            "recovery",
            RenewalRecoveryPage(self.services.payment_recovery, self.pool),
        )
        self._register(
            "updates",
            DesktopUpdatesPage(
                self.services.telemetry,
                self.services.updater,
                self.services.audit,
                self.pool,
            ),
        )
        self._register("coaches", CoachesPage(self.services.coaches, self.pool))
        admin = AdminPanelPage(self.services.reports, self.services.plans, self.pool)
        admin.navigation_requested.connect(self.navigate)
        admin.plans_changed.connect(self._plans_changed)
        self._register("admin", admin)
        self._register("settings", SettingsPage(self.services.preferences, self.pool))
        login = ManagerLoginPage(self.services.auth)
        login.authenticated.connect(self._manager_authenticated)
        login.cancelled.connect(lambda: self.navigate("dashboard"))
        self._register("manager_login", login)

    def navigate(self, key):
        if key not in self.pages:
            return
        start_public_check_in = (
            key == "attendance"
            and self.current_page == "dashboard"
            and not self.session.manager_authenticated
        )
        if key == "dashboard" and self.session.manager_authenticated:
            self._clear_manager_session()
        if key in self.PROTECTED_PAGES and not self.session.manager_authenticated:
            self.pending_page = key
            login = self.pages["manager_login"]
            login.prepare()
            self.stack.setCurrentWidget(login)
            self.sidebar.select("")
            self._update_chrome("manager_login")
            self.top_bar.set_dashboard(False)
            return
        if key == "coaches" and self.current_page == "admin":
            self.back_page = "admin"
        elif key != self.current_page:
            self.back_page = "dashboard"
        self.stack.setCurrentWidget(self.pages[key])
        self.current_page = key
        self.sidebar.select(key)
        self._update_chrome(key)
        self.top_bar.set_dashboard(key == "dashboard")
        if start_public_check_in:
            QTimer.singleShot(0, self.pages["attendance"].capture)

    def _update_chrome(self, key):
        public_mode = key in self.PUBLIC_PAGES and not self.session.manager_authenticated
        self.sidebar.setVisible(not public_mode)
        self.top_bar.setVisible(key != "dashboard")

    def _go_back(self):
        destination = self.back_page
        self.back_page = "dashboard"
        self.navigate(destination)

    def _run_auto_checkout(self):
        worker = TaskWorker(self.services.attendance.auto_checkout)
        worker.signals.succeeded.connect(self._after_auto_checkout)
        self.pool.start(worker)

    def _run_cloud_sync(self):
        if self.cloud_busy:
            return
        self.cloud_busy = True
        worker = TaskWorker(self._sync_and_report)
        worker.signals.succeeded.connect(lambda _: self.statusBar().showMessage('اتصال سایت: آخرین بررسی موفق بود'))
        worker.signals.succeeded.connect(lambda _: self.pages["updates"].render_release())
        worker.signals.failed.connect(lambda _: self.statusBar().showMessage('اتصال سایت: ارسال انجام نشد؛ تلاش مجدد خودکار انجام می‌شود'))
        worker.signals.finished.connect(self._cloud_finished)
        self.pool.start(worker)

    def _sync_and_report(self):
        sync_error = None
        result = None
        try:
            result = self.services.cloud_sync.run()
        except Exception as exc:
            sync_error = exc
        if self.services.telemetry:
            self.services.telemetry.run()
        if sync_error:
            raise sync_error
        return result

    def _cloud_finished(self):
        self.cloud_busy = False

    def _after_auto_checkout(self, count):
        if count:
            self.pages["dashboard"].loaded = False
            self.pages["attendance"].refresh_summary()

    def _attendance_state_changed(self):
        self.pages["dashboard"].loaded = False
        self.pages["attendance"].refresh_summary()

    def _refresh_face_index(self):
        self.pool.start(TaskWorker(self.services.attendance.refresh_faces))

    def _plans_changed(self):
        self.pages["walk_in"].plans = []

    def _manager_authenticated(self, username):
        self.session.manager_authenticated = True
        self.session.manager_username = username
        self.services.audit.set_actor(username)
        self.sidebar.set_manager(username)
        destination = self.pending_page
        self.pending_page = "dashboard"
        self.navigate(destination)

    def _clear_manager_session(self):
        if self.session.manager_authenticated:
            self.services.audit.record(
                "manager_logout",
                summary="خروج از بخش مدیریت",
            )
        self.services.audit.set_actor()
        self.session.manager_authenticated = False
        self.session.manager_username = ""
        self.sidebar.set_manager()

    def _manager_logout(self):
        self._clear_manager_session()
        self.navigate("dashboard")

    def _attendance_completed(self):
        if not self.session.manager_authenticated:
            self.navigate("dashboard")

    def closeEvent(self, event: QCloseEvent):
        self.pool.clear()
        super().closeEvent(event)


class Services:
    def __init__(self, *, dashboard, members, auth, pending, enrollment, attendance, reports, preferences, coaches, walk_in, payment_recovery, plans, audit, camera_indices, cloud_sync=None, telemetry=None, updater=None):
        self.cloud_sync = cloud_sync
        self.telemetry = telemetry
        self.updater = updater
        self.dashboard = dashboard
        self.members = members
        self.auth = auth
        self.pending = pending
        self.enrollment = enrollment
        self.attendance = attendance
        self.reports = reports
        self.preferences = preferences
        self.coaches = coaches
        self.walk_in = walk_in
        self.payment_recovery = payment_recovery
        self.plans = plans
        self.audit = audit
        self.camera_indices = camera_indices

from PyQt6.QtCore import Qt, QThreadPool, QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.ui.workers import TaskWorker


STATUS_LABELS = {
    "payment_pending": "وضعیت POS نامشخص؛ نیازمند بررسی رسید",
    "payment_approved": "پرداخت تأییدشده؛ آماده بازیابی",
    "member_updated": "عضویت تمدیدشده؛ تاریخچه در انتظار",
}

KIND_LABELS = {
    "renewal": "تمدید",
    "walk_in": "ثبت‌نام حضوری",
    "enrollment": "پذیرش آنلاین",
}


class RenewalRecoveryPage(QWidget):
    def __init__(self, recovery_service, pool: QThreadPool):
        super().__init__()
        self.recovery_service = recovery_service
        self.pool = pool
        self.busy = False
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 32)
        layout.setSpacing(16)
        title = QLabel("پرداخت‌ها و تمدیدهای ناقص")
        title.setObjectName("pageTitle")
        subtitle = QLabel(
            "بازیابی امن هیچ‌وقت کارتخوان را دوباره فراخوانی نمی‌کند. موارد با وضعیت نامشخص POS باید ابتدا با رسید دستگاه تطبیق داده شوند."
        )
        subtitle.setObjectName("pageSubtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(subtitle)
        self.notice = QLabel()
        self.notice.setObjectName("pageNotice")
        layout.addWidget(self.notice)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ["زمان", "نوع", "عضو/درخواست", "شرح", "مبلغ", "مرجع", "وضعیت", "آخرین خطا"]
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._update_actions)
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        self.confirm_paid = QPushButton("رسید تأیید شد؛ پرداخت انجام شده")
        self.confirm_paid.clicked.connect(self._confirm_paid)
        self.confirm_unpaid = QPushButton("پرداخت انجام نشده")
        self.confirm_unpaid.setObjectName("secondaryButton")
        self.confirm_unpaid.clicked.connect(self._confirm_unpaid)
        self.recover = QPushButton("تلاش برای بازیابی امن")
        self.recover.clicked.connect(self._recover)
        actions.addWidget(self.confirm_paid)
        actions.addWidget(self.confirm_unpaid)
        actions.addStretch()
        actions.addWidget(self.recover)
        layout.addLayout(actions)
        self._update_actions()

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self.refresh)

    def refresh(self):
        if self.busy:
            return
        self.busy = True
        worker = TaskWorker(self.recovery_service.list_incomplete)
        worker.signals.succeeded.connect(self._render)
        worker.signals.failed.connect(self.notice.setText)
        worker.signals.finished.connect(self._refresh_finished)
        self.pool.start(worker)

    def _refresh_finished(self):
        self.busy = False
        self._update_actions()

    def _render(self, rows):
        rows = list(rows)
        self.table.setRowCount(len(rows))
        for row, item in enumerate(rows):
            values = (
                item["created_at"],
                KIND_LABELS.get(item["kind"], item["kind"]),
                item["display_name"],
                item["description"],
                f"{item['requested_amount']:,} تومان",
                item["payment_reference"] or "—",
                STATUS_LABELS.get(item["status"], item["status"]),
                item["last_error"] or "—",
            )
            for column, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if column == 0:
                    cell.setData(
                        Qt.ItemDataRole.UserRole,
                        (item["kind"], item["transaction_id"], item["status"], item["requested_amount"]),
                    )
                self.table.setItem(row, column, cell)
        self.notice.setText("مورد ناقصی وجود ندارد." if not rows else f"{len(rows)} مورد نیازمند بررسی است.")
        self._update_actions()

    def _selected(self):
        row = self.table.currentRow()
        if row < 0:
            return None
        cell = self.table.item(row, 0)
        return cell.data(Qt.ItemDataRole.UserRole) if cell else None

    def _update_actions(self):
        selected = self._selected()
        pending = bool(selected and selected[2] == "payment_pending" and not self.busy)
        self.confirm_paid.setEnabled(pending)
        self.confirm_unpaid.setEnabled(pending)

    def _confirm_paid(self):
        selected = self._selected()
        if not selected or selected[2] != "payment_pending" or self.busy:
            return
        kind, transaction_id, _, amount = selected
        reference, accepted = QInputDialog.getText(
            self,
            "تأیید رسید کارتخوان",
            f"پس از تطبیق مبلغ {amount:,} تومان با رسید و حساب بانکی، شماره پیگیری را وارد کنید:",
        )
        if not accepted:
            return
        answer = QMessageBox.question(
            self,
            "تأیید نهایی پرداخت",
            "آیا مطمئن هستید این مبلغ واقعاً از کارت کسر شده است؟\n"
            "با تأیید، ثبت‌نام یا تمدید بدون کارت‌کشیدن دوباره تکمیل می‌شود.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._run_decision(
            self.recovery_service.confirm_paid,
            kind,
            transaction_id,
            reference,
        )

    def _confirm_unpaid(self):
        selected = self._selected()
        if not selected or selected[2] != "payment_pending" or self.busy:
            return
        kind, transaction_id, _, _ = selected
        answer = QMessageBox.question(
            self,
            "پرداخت انجام نشده",
            "فقط پس از بررسی رسید دستگاه و حساب بانکی ادامه دهید.\n"
            "آیا مطمئن هستید وجهی کسر نشده است؟",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._run_decision(
            self.recovery_service.confirm_unpaid,
            kind,
            transaction_id,
        )

    def _run_decision(self, function, *args):
        self.busy = True
        self._update_actions()
        worker = TaskWorker(function, *args)
        worker.signals.succeeded.connect(
            lambda _: QMessageBox.information(self, "تعیین تکلیف شد", "تراکنش با موفقیت تعیین تکلیف شد.")
        )
        worker.signals.failed.connect(self.notice.setText)
        worker.signals.finished.connect(self._finished)
        self.pool.start(worker)

    def _recover(self):
        if self.busy:
            return
        self.busy = True
        self.recover.setEnabled(False)
        worker = TaskWorker(self.recovery_service.recover_approved)
        worker.signals.succeeded.connect(self._recovered)
        worker.signals.failed.connect(self.notice.setText)
        worker.signals.finished.connect(self._finished)
        self.pool.start(worker)

    def _recovered(self, count):
        QMessageBox.information(
            self,
            "بازیابی پرداخت‌ها",
            f"{count} عملیات پرداختی بدون برداشت مجدد از کارت بازیابی شد.",
        )

    def _finished(self):
        self.busy = False
        self.recover.setEnabled(True)
        self._update_actions()
        self.refresh()

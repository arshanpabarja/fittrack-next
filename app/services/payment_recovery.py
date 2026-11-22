import logging
import re

from app.domain.errors import ValidationError


OPERATION_LABELS = {
    "renewal": "تمدید عضویت",
    "walk_in": "ثبت‌نام حضوری",
    "enrollment": "پذیرش آنلاین",
}


class PaymentRecoveryService:
    def __init__(
        self,
        repository,
        pos_terminal,
        member_service,
        walk_in_service,
        enrollment_service,
        audit=None,
    ):
        self.repository = repository
        self.pos = pos_terminal
        self.members = member_service
        self.walk_in = walk_in_service
        self.enrollment = enrollment_service
        self.audit = audit

    def list_incomplete(self):
        items = []
        for row in self.repository.incomplete_renewals():
            try:
                display_name = self.members.get_member(row["member_id"]).full_name
            except Exception:
                display_name = f"عضو {row['member_id']}"
            items.append({
                "kind": "renewal",
                "transaction_id": row["transaction_id"],
                "created_at": row["created_at"],
                "display_name": display_name,
                "description": row["new_plan"],
                "requested_amount": row["requested_amount"],
                "payment_reference": row["payment_reference"],
                "status": row["status"],
                "last_error": row["last_error"],
            })
        for row in self.repository.incomplete_pos_transactions():
            operation = row["operation"]
            items.append({
                "kind": operation,
                "transaction_id": row["transaction_id"],
                "created_at": row["created_at"],
                "display_name": row["display_name"] or row["subject_id"],
                "description": OPERATION_LABELS.get(operation, operation),
                "requested_amount": row["requested_amount"],
                "payment_reference": row["payment_reference"],
                "status": row["status"],
                "last_error": row["last_error"],
            })
        return tuple(sorted(items, key=lambda item: item["created_at"], reverse=True))

    def recover_approved(self):
        self.repository.import_emergency_receipts()
        self.repository.import_pos_emergency_receipts()
        completed = self.members.recover_incomplete_renewals()
        for transaction in self.repository.recoverable_pos_transactions():
            try:
                if transaction["operation"] == "walk_in":
                    self.walk_in.complete_transaction(transaction["transaction_id"])
                elif transaction["operation"] == "enrollment":
                    self.enrollment.complete_payment_transaction(transaction["transaction_id"])
                else:
                    raise ValidationError("نوع تراکنش کارتخوان شناخته‌شده نیست.")
                completed += 1
            except Exception as exc:
                self.repository.record_pos_recovery_error(transaction["transaction_id"], exc)
                logging.getLogger(__name__).exception(
                    "Could not recover POS transaction %s",
                    transaction["transaction_id"],
                )
        return completed

    @staticmethod
    def _reference(value):
        value = str(value or "").strip()
        if not re.fullmatch(r"[0-9A-Za-zآ-ی_-]{4,100}", value):
            raise ValidationError("شماره پیگیری باید بین ۴ تا ۱۰۰ نویسه معتبر باشد.")
        return value

    def confirm_paid(self, kind, transaction_id, payment_reference):
        payment_reference = self._reference(payment_reference)
        if kind == "renewal":
            transaction = self.repository.renewal_transaction(transaction_id)
            if not transaction or transaction["status"] != "payment_pending":
                raise ValidationError("تراکنش تمدید در وضعیت قابل تأیید نیست.")
            amount = transaction["requested_amount"]
            self.repository.record_emergency_receipt(
                transaction_id,
                paid_amount=amount,
                payment_reference=payment_reference,
            )
            self.repository.mark_payment_approved(
                transaction_id,
                paid_amount=amount,
                payment_reference=payment_reference,
            )
            self.repository.clear_emergency_receipt(transaction_id)
            self.pos.resolve_uncertain()
            self.members.recover_incomplete_renewals()
        else:
            transaction = self.repository.pos_transaction(transaction_id)
            if (
                not transaction
                or transaction["operation"] != kind
                or transaction["status"] != "payment_pending"
            ):
                raise ValidationError("تراکنش کارتخوان در وضعیت قابل تأیید نیست.")
            amount = transaction["requested_amount"]
            self.repository.record_pos_emergency_receipt(
                transaction_id,
                paid_amount=amount,
                payment_reference=payment_reference,
            )
            self.repository.mark_pos_payment_approved(
                transaction_id,
                paid_amount=amount,
                payment_reference=payment_reference,
            )
            self.repository.clear_pos_emergency_receipt(transaction_id)
            self.pos.resolve_uncertain()
            if kind == "walk_in":
                self.walk_in.complete_transaction(transaction_id)
            elif kind == "enrollment":
                self.enrollment.complete_payment_transaction(transaction_id)
            else:
                raise ValidationError("نوع تراکنش کارتخوان شناخته‌شده نیست.")
        if self.audit:
            self.audit.record(
                "pos_payment_confirmed",
                entity_type=kind,
                entity_id=transaction_id,
                summary="تأیید دستی پرداخت نامشخص با تطبیق رسید",
                after={"payment_reference": payment_reference, "amount": amount},
            )
        return True

    def confirm_unpaid(self, kind, transaction_id):
        message = "مدیر پس از بررسی رسید و وضعیت بانکی، انجام‌نشدن پرداخت را تأیید کرد."
        if kind == "renewal":
            transaction = self.repository.renewal_transaction(transaction_id)
            if not transaction or transaction["status"] != "payment_pending":
                raise ValidationError("تراکنش تمدید در وضعیت قابل لغو نیست.")
            self.repository.mark_payment_failed(transaction_id, message)
        else:
            transaction = self.repository.pos_transaction(transaction_id)
            if (
                not transaction
                or transaction["operation"] != kind
                or transaction["status"] != "payment_pending"
            ):
                raise ValidationError("تراکنش کارتخوان در وضعیت قابل لغو نیست.")
            self.repository.mark_pos_payment_failed(
                transaction_id,
                message,
                cancelled=True,
            )
        self.pos.resolve_uncertain()
        if self.audit:
            self.audit.record(
                "pos_payment_cancelled",
                entity_type=kind,
                entity_id=transaction_id,
                summary="لغو پرداخت نامشخص پس از بررسی مدیر",
                success=True,
            )
        return True

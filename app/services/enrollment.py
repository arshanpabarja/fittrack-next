import logging

from app.domain.errors import FitTrackError, ValidationError
from app.domain.models import PaymentReceipt


class PendingApplicationsService:
    def __init__(self, api):
        self.api = api

    def list_pending(self, mobile=""):
        return self.api.list_pending(mobile)


class EnrollmentService:
    def __init__(self, api, workflows, members, pos, cloud_sync=None, payment_repository=None, audit=None):
        self.api = api
        self.workflows = workflows
        self.members = members
        self.pos = pos
        self.cloud_sync = cloud_sync
        self.payments = payment_repository
        self.audit = audit

    def start(self, application):
        return self.workflows.start(application)

    def save_face(self, application_id, embedding, face_image):
        if not embedding or not face_image:
            raise ValidationError("تصویر چهره معتبر ثبت نشد.")
        return self.workflows.store_face(application_id, embedding, face_image)

    def take_payment(self, application):
        state = self.workflows.get(application.id) or self.workflows.start(application)
        if state and state.payment_reference and state.paid_amount >= application.price:
            return PaymentReceipt(True, state.paid_amount, state.payment_reference, "پرداخت قبلاً ثبت شده است.")
        if self.payments is None:
            raise FitTrackError("دفتر امن تراکنش‌های کارتخوان آماده نیست.")
        if getattr(self.pos, "has_uncertain_outcome", False) is True:
            raise FitTrackError(
                "یک پرداخت قبلی هنوز نامشخص است. ابتدا مدیر باید آن را در بخش "
                "«پرداخت‌های ناقص» تعیین تکلیف کند."
            )
        active = self.payments.active_pos_transaction("enrollment", application.id)
        if active:
            raise FitTrackError(
                "برای این درخواست یک پرداخت ناقص وجود دارد. ابتدا مدیر باید آن را "
                "از بخش «پرداخت‌های ناقص» بررسی کند."
            )
        transaction_id = self.payments.prepare_pos_transaction(
            operation="enrollment",
            subject_id=application.id,
            display_name=application.full_name,
            requested_amount=application.price,
            payload={
                "application_id": application.id,
                "mobile": application.mobile,
                "plan": application.plan,
            },
        )
        try:
            receipt = self.pos.charge(application.price)
        except Exception as exc:
            self.payments.record_pos_pending_error(transaction_id, exc)
            self.workflows.mark_error(application.id, exc)
            logging.getLogger(__name__).exception(
                "Unexpected POS exception during online enrollment: %s", transaction_id
            )
            raise FitTrackError(
                "نتیجه پرداخت کارتخوان مشخص نیست. پرداخت را دوباره انجام ندهید؛ "
                "مدیر باید رسید را در بخش پرداخت‌های ناقص بررسی کند."
            ) from exc
        if not receipt.success:
            if receipt.uncertain:
                self.payments.record_pos_pending_error(transaction_id, receipt.message)
                self.workflows.mark_error(application.id, receipt.message)
            else:
                self.payments.mark_pos_payment_failed(transaction_id, receipt.message)
            raise FitTrackError(receipt.message)
        self.payments.record_pos_emergency_receipt(
            transaction_id,
            paid_amount=receipt.amount,
            payment_reference=receipt.reference,
        )
        try:
            self.payments.mark_pos_payment_approved(
                transaction_id,
                paid_amount=receipt.amount,
                payment_reference=receipt.reference,
            )
        except Exception as exc:
            logging.getLogger(__name__).exception(
                "Enrollment POS receipt saved to emergency journal: %s", transaction_id
            )
            raise FitTrackError(
                "پرداخت تأیید شد و رسید اضطراری ذخیره شد، اما پذیرش هنوز کامل نیست. "
                "پرداخت را دوباره انجام ندهید؛ از بخش پرداخت‌های ناقص بازیابی کنید."
            ) from exc
        self.payments.clear_pos_emergency_receipt(transaction_id)
        self.complete_payment_transaction(transaction_id)
        return receipt

    def complete_payment_transaction(self, transaction_id):
        transaction = self.payments.pos_transaction(transaction_id)
        if not transaction or transaction["operation"] != "enrollment":
            raise FitTrackError("تراکنش پذیرش آنلاین پیدا نشد.")
        if transaction["status"] == "completed":
            return self.workflows.get(int(transaction["subject_id"]))
        if transaction["status"] not in {"payment_approved", "member_updated"}:
            raise FitTrackError("این پرداخت هنوز توسط مدیر تأیید نشده است.")
        application_id = int(transaction["subject_id"])
        try:
            self.workflows.store_payment(
                application_id,
                transaction["paid_amount"],
                transaction["payment_reference"],
            )
            self.payments.mark_pos_member_updated(transaction_id)
            self.payments.mark_pos_completed(transaction_id)
        except Exception as exc:
            self.payments.record_pos_recovery_error(transaction_id, exc)
            logging.getLogger(__name__).exception(
                "Enrollment payment approved but workflow update is pending: %s",
                transaction_id,
            )
            raise FitTrackError(
                "پرداخت تأیید شده است، اما ثبت پذیرش کامل نشد. پرداخت را دوباره انجام ندهید."
            ) from exc
        if self.audit:
            self.audit.record(
                "enrollment_payment_recovery",
                entity_type="application",
                entity_id=application_id,
                summary=f"ثبت پرداخت پذیرش آنلاین {transaction['display_name']}",
                after={"transaction_id": transaction_id, "paid_amount": transaction["paid_amount"]},
            )
        return self.workflows.get(application_id)

    def complete(self, application, details):
        state = self.workflows.get(application.id)
        if not state:
            state = self.workflows.start(application)
        if state.status == 'activated' and state.legacy_member_id:
            return state.legacy_member_id
        biometric = self.workflows.biometric_payload(application.id)
        if not biometric:
            raise ValidationError("ابتدا چهره عضو را ثبت کنید.")
        if state.paid_amount < application.price:
            raise ValidationError("پرداخت کامل نشده است.")
        embedding, face_image = biometric
        member_id = state.legacy_member_id
        if not member_id:
            member_id = self.members.create_from_application(
                application,
                details,
                embedding,
                face_image,
                state.paid_amount,
            )
            state = self.workflows.mark_member_created(application.id, member_id)
        try:
            if self.cloud_sync:
                # The periodic worker retries activation if internet is unavailable.
                self.cloud_sync.run()
                return member_id
            self.api.activate(application.id, member_id, state.paid_amount)
        except Exception as exc:
            self.workflows.mark_error(application.id, exc)
            if self.cloud_sync:
                import logging
                logging.getLogger(__name__).warning('Local enrollment saved; cloud activation pending')
                return member_id
            raise
        self.workflows.mark_activated(application.id)
        return member_id

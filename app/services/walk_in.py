import re
import json
import logging
from pathlib import Path

from app.domain.errors import ValidationError
from app.domain.models import WalkInSignupResult
from app.services.plans import PlansService


DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


class WalkInSignupService:
    def __init__(self, plans_path, members_repository, pos_terminal, payment_repository=None, audit=None):
        self.plans_path = Path(plans_path)
        self.members = members_repository
        self.pos = pos_terminal
        self.payments = payment_repository
        self.audit = audit

    def list_plans(self):
        # Share canonical gender codes and metadata with the management catalog.
        return tuple(plan for plan in PlansService(None, self.plans_path).load() if plan.is_active)

    def validate_profile(self, values):
        cleaned = dict(values)
        full_name = re.sub(r"\s+", " ", str(values.get("full_name", ""))).strip()
        parts = full_name.split(" ", 1)
        if len(parts) != 2 or len(parts[0]) < 2 or len(parts[1]) < 2:
            raise ValidationError("نام و نام خانوادگی را کامل وارد کنید.")
        mobile = re.sub(r"\s+", "", str(values.get("mobile", "")).translate(DIGITS))
        national_id = re.sub(r"\s+", "", str(values.get("national_id", "")).translate(DIGITS))
        address = re.sub(r"\s+", " ", str(values.get("address", ""))).strip()
        if not re.fullmatch(r"09\d{9}", mobile):
            raise ValidationError("شماره موبایل باید ۱۱ رقم و با ۰۹ شروع شود.")
        if not re.fullmatch(r"\d{10}", national_id):
            raise ValidationError("کد ملی باید دقیقاً ۱۰ رقم باشد.")
        if len(address) < 8:
            raise ValidationError("آدرس کامل محل سکونت را وارد کنید.")
        if self.members.find_id_by_mobile(mobile):
            raise ValidationError("عضوی با این شماره موبایل قبلاً ثبت شده است.")
        if self.members.find_id_by_national_id(national_id):
            raise ValidationError("عضوی با این کد ملی قبلاً ثبت شده است.")
        cleaned.update({
            "first_name": parts[0],
            "last_name": parts[1],
            "mobile": mobile,
            "national_id": national_id,
            "address": address,
            "father_name": str(values.get("father_name", "")).strip(),
            "certificate_no": str(values.get("certificate_no", "")).strip().translate(DIGITS),
            "gender": str(values.get("gender", "مرد")),
            "age": values.get("age"),
        })
        return cleaned

    def register(self, profile, plan, embedding, face_image):
        if not embedding or not face_image:
            raise ValidationError("چهره عضو هنوز ثبت نشده است.")
        cleaned = self.validate_profile(profile)
        if self.payments is None:
            raise ValidationError("دفتر امن تراکنش‌های کارتخوان آماده نیست.")
        if getattr(self.pos, "has_uncertain_outcome", False) is True:
            raise ValidationError(
                "یک پرداخت قبلی هنوز نامشخص است. ابتدا مدیر باید آن را در بخش "
                "«پرداخت‌های ناقص» تعیین تکلیف کند."
            )
        if self.payments.active_pos_transaction("walk_in", cleaned["mobile"]):
            raise ValidationError(
                "برای این شماره موبایل یک ثبت‌نام پرداختی ناقص وجود دارد. "
                "ابتدا آن را از بخش «پرداخت‌های ناقص» بررسی کنید."
            )
        payload = dict(cleaned)
        payload["plan"] = plan.name
        transaction_id = self.payments.prepare_pos_transaction(
            operation="walk_in",
            subject_id=cleaned["mobile"],
            display_name=f"{cleaned['first_name']} {cleaned['last_name']}",
            requested_amount=plan.price,
            payload=payload,
            embedding=embedding,
            face_image=face_image,
        )
        try:
            receipt = self.pos.charge(plan.price)
        except Exception as exc:
            self.payments.record_pos_pending_error(transaction_id, exc)
            logging.getLogger(__name__).exception(
                "Unexpected POS exception during walk-in registration: %s", transaction_id
            )
            raise ValidationError(
                "نتیجه پرداخت کارتخوان مشخص نیست. پرداخت را دوباره انجام ندهید؛ "
                "مدیر باید رسید را در بخش پرداخت‌های ناقص بررسی کند."
            ) from exc
        if not receipt.success:
            if receipt.uncertain:
                self.payments.record_pos_pending_error(transaction_id, receipt.message)
            else:
                self.payments.mark_pos_payment_failed(transaction_id, receipt.message)
            raise ValidationError(receipt.message)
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
                "Walk-in POS receipt saved to emergency journal: %s", transaction_id
            )
            raise ValidationError(
                "پرداخت تأیید شد و رسید اضطراری ذخیره شد، اما ثبت‌نام هنوز کامل نیست. "
                "پرداخت را دوباره انجام ندهید؛ از بخش پرداخت‌های ناقص بازیابی کنید."
            ) from exc
        self.payments.clear_pos_emergency_receipt(transaction_id)
        return self.complete_transaction(transaction_id)

    def complete_transaction(self, transaction_id):
        transaction = self.payments.pos_transaction(transaction_id)
        if not transaction or transaction["operation"] != "walk_in":
            raise ValidationError("تراکنش ثبت‌نام حضوری پیدا نشد.")
        if transaction["status"] == "completed" and transaction["member_id"]:
            member = self.members.get(transaction["member_id"])
            return WalkInSignupResult(
                member_id=member.id,
                full_name=member.full_name,
                plan=member.plan,
                paid_amount=transaction["paid_amount"],
                payment_reference=transaction["payment_reference"],
            )
        if transaction["status"] not in {"payment_approved", "member_updated"}:
            raise ValidationError("این پرداخت هنوز توسط مدیر تأیید نشده است.")
        payload = json.loads(transaction["payload_json"])
        member_id = transaction["member_id"]
        try:
            if not member_id:
                mobile_id = self.members.find_id_by_mobile(payload["mobile"])
                national_id = self.members.find_id_by_national_id(payload["national_id"])
                existing_ids = {value for value in (mobile_id, national_id) if value}
                if len(existing_ids) > 1:
                    raise ValidationError("شماره موبایل و کد ملی به دو عضو متفاوت تعلق دارند.")
                if existing_ids:
                    candidate = self.members.get(existing_ids.pop())
                    if candidate.plan != payload["plan"] or candidate.payment != transaction["paid_amount"]:
                        raise ValidationError(
                            "عضوی با این مشخصات وجود دارد، اما مبلغ یا پلن او با تراکنش یکسان نیست."
                        )
                    member_id = candidate.id
                else:
                    embedding = json.loads(transaction["embedding_json"])
                    face_image = transaction["face_image"]
                    if not embedding or not face_image:
                        raise ValidationError("اطلاعات چهره ثبت‌نام ناقص است.")
                    member_id = self.members.create_walk_in(
                        payload,
                        embedding,
                        face_image,
                        transaction["paid_amount"],
                    )
                self.payments.mark_pos_member_updated(transaction_id, member_id)
            self.payments.mark_pos_completed(transaction_id)
        except Exception as exc:
            self.payments.record_pos_recovery_error(transaction_id, exc)
            logging.getLogger(__name__).exception(
                "Walk-in payment approved but registration is pending: %s", transaction_id
            )
            if isinstance(exc, ValidationError):
                raise
            raise ValidationError(
                "پرداخت تأیید شده است، اما ساخت عضو کامل نشد. پرداخت را دوباره انجام ندهید."
            ) from exc
        member = self.members.get(member_id)
        if self.audit:
            self.audit.record(
                "walk_in_payment_recovery",
                entity_type="member",
                entity_id=member_id,
                summary=f"تکمیل ثبت‌نام حضوری {member.full_name}",
                after={"transaction_id": transaction_id, "paid_amount": transaction["paid_amount"]},
            )
        return WalkInSignupResult(
            member_id=member_id,
            full_name=member.full_name,
            plan=member.plan,
            paid_amount=transaction["paid_amount"],
            payment_reference=transaction["payment_reference"],
        )

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.data.enrollments import EnrollmentRepository
from app.data.members import MembersRepository
from app.data.memberships import MembershipRepository
from app.domain.errors import FitTrackError, ValidationError
from app.domain.models import MembershipApplication, PaymentReceipt, SignupPlan
from app.services.enrollment import EnrollmentService
from app.services.members import MemberService
from app.services.payment_recovery import PaymentRecoveryService
from app.services.walk_in import WalkInSignupService
from tests.test_repositories import MEMBERS_SCHEMA


class UncertainPos:
    def __init__(self):
        self.calls = 0
        self.has_uncertain_outcome = False
        self.resolve_calls = 0

    def charge(self, amount):
        self.calls += 1
        self.has_uncertain_outcome = True
        return PaymentReceipt(
            False,
            int(amount),
            "",
            "نتیجه پرداخت کارتخوان مشخص نیست.",
            uncertain=True,
        )

    def resolve_uncertain(self):
        self.resolve_calls += 1
        self.has_uncertain_outcome = False
        return True


class NullApi:
    def activate(self, *args):
        return {"ok": True}


class ApprovedPos(UncertainPos):
    def charge(self, amount):
        self.calls += 1
        return PaymentReceipt(True, int(amount), "812770823799", "پرداخت موفق")


class PaymentRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.members_path = self.root / "members.db"
        with closing(sqlite3.connect(self.members_path)) as connection:
            connection.execute(MEMBERS_SCHEMA)
            connection.execute(
                """
                INSERT INTO users (
                    first_name, last_name, national_id, mobile, gender,
                    plan, signup_time, used_sessions, payment
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "آرش", "احمدی", "0012345678", "09120000001", "مرد",
                    "بدنسازی ۱۲ جلسه در ماه", "2026-08-18 10:00:00", 12, 100,
                ),
            )
            connection.commit()
        self.members_repository = MembersRepository(self.members_path)
        self.state_path = self.root / "state.db"
        self.payments = MembershipRepository(self.state_path)
        self.workflows = EnrollmentRepository(self.state_path)
        self.pos = UncertainPos()
        self.member_service = MemberService(
            self.members_repository,
            self.payments,
            self.pos,
        )
        plans = self.root / "plans.json"
        plans.write_text(json.dumps({"مرد": [], "زن": []}, ensure_ascii=False), encoding="utf-8")
        self.walk_in = WalkInSignupService(
            plans,
            self.members_repository,
            self.pos,
            self.payments,
        )
        self.enrollment = EnrollmentService(
            NullApi(),
            self.workflows,
            self.members_repository,
            self.pos,
            payment_repository=self.payments,
        )
        self.recovery = PaymentRecoveryService(
            self.payments,
            self.pos,
            self.member_service,
            self.walk_in,
            self.enrollment,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_uncertain_renewal_is_confirmed_without_second_charge(self):
        with self.assertRaisesRegex(ValidationError, "مشخص نیست"):
            self.member_service.renew_member(
                1,
                "بدنسازی ۱۲ جلسه در ماه",
                2_500_000,
            )
        pending = self.recovery.list_incomplete()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["kind"], "renewal")
        self.assertEqual(pending[0]["status"], "payment_pending")
        self.assertEqual(self.members_repository.get(1).payment, 100)

        self.recovery.confirm_paid(
            "renewal",
            pending[0]["transaction_id"],
            "812770823734",
        )

        self.assertEqual(self.pos.calls, 1)
        self.assertEqual(self.pos.resolve_calls, 1)
        self.assertEqual(self.members_repository.get(1).payment, 2_500_000)
        self.assertEqual(len(self.payments.renewal_history(1)), 1)
        self.assertEqual(self.recovery.list_incomplete(), ())

    def test_uncertain_walk_in_can_be_completed_from_receipt(self):
        plan = SignupPlan(1, "بدنسازی ۱۲ جلسه در ماه", 2_400_000)
        with self.assertRaisesRegex(ValidationError, "مشخص نیست"):
            self.walk_in.register(
                {
                    "full_name": "سام کریمی",
                    "mobile": "09123334455",
                    "national_id": "0098765432",
                    "address": "تهران، خیابان آزادی",
                    "gender": "مرد",
                },
                plan,
                [1.0, 0.0],
                b"face-image",
            )
        pending = self.recovery.list_incomplete()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["kind"], "walk_in")
        self.assertIsNone(self.members_repository.find_id_by_mobile("09123334455"))

        self.recovery.confirm_paid(
            "walk_in",
            pending[0]["transaction_id"],
            "812770823735",
        )

        member_id = self.members_repository.find_id_by_mobile("09123334455")
        self.assertIsNotNone(member_id)
        self.assertEqual(self.members_repository.get(member_id).payment, 2_400_000)
        self.assertEqual(self.pos.calls, 1)
        self.assertEqual(self.recovery.list_incomplete(), ())

    def test_confirming_no_charge_unlocks_pos_without_creating_member(self):
        plan = SignupPlan(1, "بدنسازی ۱۲ جلسه در ماه", 2_400_000)
        with self.assertRaises(ValidationError):
            self.walk_in.register(
                {
                    "full_name": "سام کریمی",
                    "mobile": "09123334455",
                    "national_id": "0098765432",
                    "address": "تهران، خیابان آزادی",
                    "gender": "مرد",
                },
                plan,
                [1.0, 0.0],
                b"face-image",
            )
        pending = self.recovery.list_incomplete()[0]
        self.recovery.confirm_unpaid(pending["kind"], pending["transaction_id"])
        self.assertFalse(self.pos.has_uncertain_outcome)
        self.assertIsNone(self.members_repository.find_id_by_mobile("09123334455"))
        self.assertEqual(self.recovery.list_incomplete(), ())

    def test_uncertain_online_enrollment_is_reconciled_without_second_charge(self):
        application = MembershipApplication(
            id=17,
            full_name="مینا رضایی",
            first_name="مینا",
            last_name="رضایی",
            mobile="09121111111",
            national_id="0012345679",
            address="تهران، خیابان نمونه",
            plan="بدنسازی ۱۲ جلسه",
            plan_id=2,
            gender="female",
            price=2_400_000,
            requested_at="2026-08-12T10:00:00",
            status="pending",
        )
        self.enrollment.start(application)
        with self.assertRaisesRegex(FitTrackError, "مشخص نیست"):
            self.enrollment.take_payment(application)
        pending = self.recovery.list_incomplete()[0]
        self.assertEqual(pending["kind"], "enrollment")

        self.recovery.confirm_paid(
            "enrollment",
            pending["transaction_id"],
            "812770823736",
        )

        state = self.workflows.get(application.id)
        self.assertEqual(state.paid_amount, application.price)
        self.assertEqual(state.payment_reference, "812770823736")
        self.assertEqual(self.pos.calls, 1)
        self.assertEqual(self.recovery.list_incomplete(), ())

    def test_walk_in_receipt_survives_state_write_failure(self):
        approved_pos = ApprovedPos()
        walk_in = WalkInSignupService(
            self.root / "plans.json",
            self.members_repository,
            approved_pos,
            self.payments,
        )
        recovery = PaymentRecoveryService(
            self.payments,
            approved_pos,
            self.member_service,
            walk_in,
            self.enrollment,
        )
        plan = SignupPlan(1, "بدنسازی ۱۲ جلسه در ماه", 2_400_000)
        real_mark = self.payments.mark_pos_payment_approved
        with patch.object(
            self.payments,
            "mark_pos_payment_approved",
            side_effect=RuntimeError("database is locked"),
        ):
            with self.assertRaisesRegex(ValidationError, "رسید اضطراری"):
                walk_in.register(
                    {
                        "full_name": "سام کریمی",
                        "mobile": "09123334455",
                        "national_id": "0098765432",
                        "address": "تهران، خیابان آزادی",
                        "gender": "مرد",
                    },
                    plan,
                    [1.0, 0.0],
                    b"face-image",
                )
        self.assertTrue(self.payments.pos_emergency_path.is_file())
        self.assertIsNone(self.members_repository.find_id_by_mobile("09123334455"))

        self.payments.mark_pos_payment_approved = real_mark
        self.assertEqual(recovery.recover_approved(), 1)

        self.assertEqual(approved_pos.calls, 1)
        self.assertFalse(self.payments.pos_emergency_path.exists())
        self.assertIsNotNone(self.members_repository.find_id_by_mobile("09123334455"))


if __name__ == "__main__":
    unittest.main()

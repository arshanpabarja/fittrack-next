import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from app.domain.models import MemberDetails
from app.ui.pages.members import MemberDialog


class MemberFaceUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def member(self):
        return MemberDetails(
            id=25,
            first_name="عضو",
            last_name="نمونه",
            mobile="09120000001",
            national_id="",
            plan="بدنسازی ۱۲ جلسه در ماه",
            used_sessions=2,
            debt=0,
            signup_time="1405-08-01",
            father_name="",
            certificate_no="",
            address="",
            age=None,
            gender="مرد",
            payment=0,
        )

    def test_dialog_offers_registration_for_missing_face(self):
        dialog = MemberDialog(self.member(), face_registered=False)
        self.assertEqual(dialog.face_button.text(), "ثبت چهره")
        self.assertIn("ثبت نشده", dialog.face_status.text())
        dialog.face_succeeded()
        self.assertEqual(dialog.face_button.text(), "تعویض چهره")
        self.assertIn("ثبت شده", dialog.face_status.text())
        dialog.close()

    def test_dialog_offers_manual_check_in_for_selected_member(self):
        dialog = MemberDialog(self.member(), face_registered=True)
        requests = []
        dialog.manual_check_in_requested.connect(lambda: requests.append(True))

        self.assertEqual(dialog.manual_check_in_button.text(), "ثبت ورود دستی")
        dialog.manual_check_in_button.click()

        self.assertEqual(requests, [True])
        dialog.close()


if __name__ == "__main__":
    unittest.main()

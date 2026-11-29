import json
from dataclasses import replace
from datetime import datetime

from app.domain.dates import normalize_membership_datetime, membership_expired
from app.domain.errors import FitTrackError, MembershipExpired
from app.domain.membership import remaining_sessions, session_allowance
from app.domain.models import AttendanceResult, RecognizedMember


class AttendanceService:
    def __init__(
        self,
        face_index,
        repository,
        members_repository,
        access_controller,
        membership_repository=None,
        audit=None,
    ):
        self.face_index = face_index
        self.repository = repository
        self.members_repository = members_repository
        self.access_controller = access_controller
        self.membership_repository = membership_repository
        self.audit = audit

    def refresh_faces(self):
        return self.face_index.refresh()

    def lookup_member(self, embedding):
        matched = self.face_index.match(embedding)
        return self.members_repository.get(matched.id)

    def check_in(self, embedding):
        matched = self.face_index.match(embedding)
        return self._check_in_member(matched.id, matched)

    def manual_check_in(self, member_id):
        result = self._check_in_member(member_id)
        if self.audit:
            self.audit.record(
                "manual_check_in",
                entity_type="member",
                entity_id=result.member.id,
                summary=f"ثبت ورود دستی {result.member.full_name}",
                after={
                    "checked_in_at": result.occurred_at,
                    "locker_id": result.locker_id,
                    "remaining_sessions": result.member.remaining_sessions,
                },
            )
        return result

    def _check_in_member(self, member_id, matched=None):
        current = self.members_repository.get(member_id)
        try:
            expired = membership_expired(current.signup_time)
        except ValueError as exc:
            raise FitTrackError("تاریخ ثبت‌نام معتبر نیست؛ برای اصلاح تاریخ به مدیر مراجعه کنید.") from exc
        remaining_before = remaining_sessions(current.plan, current.used_sessions)
        if expired and (
            self.membership_repository is None
            or remaining_before is None
            or remaining_before < 0
            or self.membership_repository.grace_started_at(current.id)
        ):
            raise MembershipExpired(current.id)
        if matched is None:
            member = RecognizedMember(
                id=current.id,
                full_name=current.full_name,
                mobile=current.mobile,
                plan=current.plan,
                used_sessions=current.used_sessions,
                similarity=1.0,
                signup_time=current.signup_time,
            )
        else:
            member = replace(
                matched,
                full_name=current.full_name,
                mobile=current.mobile,
                plan=current.plan,
                used_sessions=current.used_sessions,
                signup_time=current.signup_time,
            )
        if not expired and remaining_before is not None and remaining_before <= -5:
            raise FitTrackError(
                "پنج جلسه مهلت این عضو تمام شده است. ابتدا عضویت او را تمدید کنید."
            )
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        grace_allowance = session_allowance(member.plan) if expired else None
        _, locker_id = self.repository.check_in(member, timestamp, grace_allowance=grace_allowance)
        self._flush_outbox()
        member = replace(member, used_sessions=max(member.used_sessions + 1, grace_allowance + 1) if expired else member.used_sessions + 1)
        if member.remaining_sessions is not None and member.remaining_sessions < 0:
            if self.membership_repository is not None:
                self.membership_repository.begin_grace(
                    member.id,
                    normalize_membership_datetime(timestamp),
                )
        self.access_controller.open_entry(locker_id)
        return AttendanceResult("check_in", member, locker_id, timestamp)

    def check_out(self, embedding):
        member = self.face_index.match(embedding)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _, locker_id = self.repository.check_out(member.mobile, timestamp)
        self.access_controller.open_exit()
        return AttendanceResult("check_out", member, locker_id, timestamp)

    def summary(self):
        return self.repository.summary()

    def auto_checkout(self):
        return self.repository.auto_checkout(minutes=90)

    def _flush_outbox(self):
        for event in self.repository.pending_outbox():
            try:
                payload = json.loads(event["payload_json"])
                if event["event_type"] == "increment_session":
                    self.members_repository.increment_used_sessions(
                        payload["member_id"], payload.get("grace_allowance")
                    )
                self.repository.mark_outbox_processed(event["id"])
            except Exception as exc:
                self.repository.mark_outbox_error(event["id"], exc)

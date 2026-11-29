import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from app.data.attendance import AttendanceRepository
from app.data.enrollments import EnrollmentRepository
from app.data.memberships import MembershipRepository
from app.domain.models import SignupPlan
from app.integrations.django_api import DjangoApiError
from app.services.cloud_sync import CloudSyncService
from tests.test_repositories import MEMBERS_SCHEMA


class CloudQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.members, self.state = root / 'members.db', root / 'state.db'
        with closing(sqlite3.connect(self.members)) as conn:
            conn.execute(MEMBERS_SCHEMA)
            conn.execute("INSERT INTO users (first_name,last_name,mobile,gender,plan,signup_time,embedding,face_image) VALUES ('A','B','09121112233','male','Gym 12','1405/07/01','secret-vector',X'010203')")
            conn.commit()
        AttendanceRepository(self.state)
        MembershipRepository(self.state)
        self.plans = Mock()
        self.plans.load.return_value = (SignupPlan(12, 'Gym 12', 100, 'male', 12),)
        self.api = Mock(base_url='https://lifeboxgym.com', token='s'*40)
        self.api._request.side_effect = lambda method, path, body: dict(ok=True, sequence=body['sequence'])

    def service(self):
        return CloudSyncService(self.api, self.members, self.state, self.plans, 'test-gym')

    def test_network_loss_replays_identical_persisted_batch_after_restart(self):
        service = self.service()
        self.api._request.side_effect = TimeoutError('lost reply')
        with self.assertRaises(TimeoutError):
            service.run()
        first = self.api._request.call_args.args[2]
        with closing(sqlite3.connect(self.members)) as conn:
            conn.execute('UPDATE users SET used_sessions=3')
            conn.commit()
        self.api._request.side_effect = lambda method, path, body: dict(ok=True, sequence=body['sequence'])
        self.service().run()
        bodies = [call.args[2] for call in self.api._request.call_args_list]
        self.assertEqual(bodies[1], first)
        self.assertEqual(bodies[2]['sequence'], 2)
        self.assertEqual(bodies[2]['records'][0]['data']['used_sessions'], 3)
        self.assertNotIn('secret-vector', json.dumps(bodies))
        self.assertNotIn('face_image', json.dumps(bodies))
        self.assertTrue(first['records'][0]['data']['face_registered'])
        self.api._request.reset_mock()
        self.assertEqual(self.service().run(), 0)
        self.assertEqual(self.api._request.call_count, 1)
        self.assertEqual(self.api._request.call_args.args[2]['records'], [])

    def test_checkout_changes_and_deletions_are_replicated(self):
        with closing(sqlite3.connect(self.state)) as conn:
            conn.execute("INSERT INTO attendance_sessions (member_id,full_name,mobile,plan) VALUES (1,'A B','09121112233','Gym 12')")
            conn.commit()
        service = self.service()
        service.run()
        with closing(sqlite3.connect(self.state)) as conn:
            conn.execute("UPDATE attendance_sessions SET checked_out_at='2026-09-29 13:00:00'")
            conn.commit()
        with closing(sqlite3.connect(self.members)) as conn:
            conn.execute('DELETE FROM users')
            conn.commit()
        service.run()
        batch = self.api._request.call_args_list[-2].args[2]
        self.assertIn(dict(kind='member', id=1, data=None), batch['records'])
        self.assertEqual(batch['records'][0]['data']['checked_out_at'], '2026-09-29 13:00:00')

    def test_identity_change_and_http_are_rejected(self):
        self.service()
        with self.assertRaises(Exception):
            CloudSyncService(self.api, self.members, self.state, self.plans, 'another-gym')
        self.api.base_url = 'http://lifeboxgym.com'
        with self.assertRaises(Exception):
            self.service()

    def test_remote_member_command_is_applied_once_and_acknowledged(self):
        command = {
            'id': 7, 'kind': 'member', 'localId': 1, 'create': False,
            'data': {'first_name': 'Online', 'debt': 250},
        }
        delivered = False

        def response(method, path, body):
            nonlocal delivered
            results = body.get('commandResults', [])
            if not delivered:
                delivered = True
                commands = [command]
            else:
                commands = []
            return dict(ok=True, sequence=body['sequence'], commands=commands,
                        resultAcks=[item['id'] for item in results])

        self.api._request.side_effect = response
        self.service().run()
        with closing(sqlite3.connect(self.members)) as conn:
            row = conn.execute('SELECT first_name,debt FROM users WHERE id=1').fetchone()
        self.assertEqual(row, ('Online', 250))
        bodies = [call.args[2] for call in self.api._request.call_args_list]
        self.assertTrue(any(body.get('commandResults') == [
            {'id': 7, 'success': True, 'error': ''}
        ] for body in bodies))
        with closing(sqlite3.connect(self.state.with_name('cloud_sync.db'))) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM command_results').fetchone()[0], 0)

    def test_terminal_activation_conflict_is_preserved_without_endless_retry(self):
        workflows = EnrollmentRepository(self.state)
        with closing(sqlite3.connect(self.state)) as connection:
            connection.execute(
                """
                INSERT INTO enrollment_workflows(
                    application_id, application_json, status, paid_amount,
                    legacy_member_id
                ) VALUES (5, '{}', 'member_created', 2800000, 535)
                """
            )
            connection.commit()
        self.api.activate.side_effect = DjangoApiError(
            'این درخواست قبلاً تعیین تکلیف شده است.', status_code=409
        )
        service = CloudSyncService(
            self.api, self.members, self.state, self.plans, 'test-gym', workflows
        )

        service.run()
        service.run()

        state = workflows.get(5)
        self.assertEqual(state.status, 'activation_conflict')
        self.assertIn('قبلاً تعیین تکلیف', state.last_error)
        self.api.activate.assert_called_once_with(5, 535, 2800000)

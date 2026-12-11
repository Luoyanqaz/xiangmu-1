import smtplib
from unittest.mock import Mock, patch

from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.regions.email_utils import AccountMailSession, notify_school
from apps.regions.models import Region
from .models import AccountMailLog, School


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class AccountMailTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.admin = User.objects.create_user('platform', 'p@example.test', role='admin')
        self.manager = User.objects.create_user('manager', 'r@example.test', role='region_admin')
        self.region = Region.objects.create(name='测试区', code='123456', region_admin=self.manager)
        user = User.objects.create_user('campus', 's@example.test', password='testpass', role='school')
        self.school = School.objects.create(user=user, name='测试学校', region=self.region,
                                           contact_email=user.email, access_code='testpass')
        self.url = f'/api/account-mail/{self.school.pk}/'
        self.payload = {'last_id': None, 'recipient': user.email, 'confirmed': True}

    @patch('apps.regions.email_utils.time.sleep')
    @patch('apps.regions.email_utils.mail.get_connection')
    def test_import_reconnects_then_reuses_one_session(self, connect, sleep):
        disconnected, working = Mock(), Mock()
        disconnected.open.side_effect = smtplib.SMTPServerDisconnected()
        working.send_messages.return_value = 1
        connect.side_effect = [disconnected, working]
        rows = [dict(name=f'导入学校{i}', contact_name='联系人', contact_position='教师',
                     contact_phone='13900000000', school_type='primary', username=f'testuser{i}',
                     password='Ab123456', contact_email=f'school{i}@example.test') for i in (1, 2)]
        self.api.force_authenticate(self.manager)
        result = self.api.post('/api/region-admin/schools/import/', {'rows': rows}, format='json')
        self.assertEqual(result.data['data']['created'], 2, result.data)
        self.assertTrue(all(row['email_sent'] for row in result.data['data']['details']))
        self.assertEqual(connect.call_count, 2)
        working.open.assert_called_once()
        working.close.assert_called_once()
        sleep.assert_called_once_with(1)
        self.assertEqual(working.send_messages.call_count, 2)
        self.assertEqual(AccountMailLog.objects.filter(operation='区域导入', status='accepted').count(), 2)

    def import_forty(self, admin, endpoint):
        rows = [dict(name=f'批量测试学校{i}', contact_name='联系人', contact_position='教师',
                     province='江苏省', city='徐州市', district='云龙区',
                     contact_phone='13900000000', school_type='primary', username=f'batch{i}',
                     password='Ab123456', contact_email=f'batch{i}@example.test') for i in range(40)]
        self.api.force_authenticate(admin)
        response = self.api.post(endpoint, {'rows': rows}, format='json')
        self.assertEqual(response.status_code, 200)
        report = response.data['data']
        self.assertEqual((report['created'], report['failed'], report['skipped']), (40, 0, 0))
        self.assertEqual(len(report['details']), 40)
        self.assertEqual(School.objects.filter(user__username__startswith='batch').count(), 40)
        self.assertEqual(AccountMailLog.objects.values('school_id').distinct().order_by().count(), 40)
        return report['details']

    def check_forty_accepted(self, admin, endpoint):
        details = self.import_forty(admin, endpoint)
        self.assertTrue(all(row['email_sent'] for row in details))
        expected = [f'batch{i}@example.test' for i in range(40)]
        self.assertCountEqual([msg.to for msg in mail.outbox], [[address] for address in expected])
        self.assertCountEqual(AccountMailLog.objects.filter(status='accepted').values_list('recipient', flat=True),
                              expected)

    def test_region_import_forty(self):
        self.check_forty_accepted(self.manager, '/api/region-admin/schools/import/')

    def test_platform_import_forty(self):
        self.check_forty_accepted(self.admin, '/api/schools/import/')

    @patch('apps.regions.email_utils.time.sleep')
    @patch('apps.regions.email_utils.mail.get_connection')
    def test_region_import_forty_with_mid_batch_disconnect(self, connect, sleep):
        first, reconnect = Mock(), Mock()
        first.send_messages.side_effect = [1] * 10 + [smtplib.SMTPServerDisconnected()]
        reconnect.open.side_effect = smtplib.SMTPServerDisconnected()
        connect.side_effect = [first, reconnect, reconnect, reconnect]
        details = self.import_forty(self.manager, '/api/region-admin/schools/import/')
        self.assertEqual([row['email_sent'] for row in details], [True] * 10 + [False] * 30)
        self.assertEqual(AccountMailLog.objects.filter(status='accepted').count(), 10)
        self.assertEqual(AccountMailLog.objects.get(status='unknown').recipient, 'batch10@example.test')
        self.assertEqual(AccountMailLog.objects.filter(status='failed').count(), 29)
        self.assertEqual(connect.call_count, 4)
        self.assertEqual(sleep.call_count, 2)

    @patch('apps.regions.email_utils.time.sleep')
    @patch('apps.regions.email_utils.mail.get_connection')
    def test_stops_batch_login_after_three_failures(self, connect, sleep):
        connect.return_value.open.side_effect = smtplib.SMTPServerDisconnected('testpass')
        session = AccountMailSession()
        for _ in range(2):
            self.assertFalse(notify_school(self.school, '区域导入', session))
        self.assertEqual(connect.call_count, 3)
        self.assertEqual([c.args for c in sleep.call_args_list], [(1,), (2,)])
        logs = AccountMailLog.objects.all()
        self.assertEqual(logs.filter(status='failed').count(), 2)
        self.assertFalse(logs.filter(reason__contains='testpass').exists())

    @patch('apps.regions.email_utils.mail.get_connection')
    def test_lost_ack_not_retried_then_operator_can_resend(self, connect):
        connect.return_value.send_messages.side_effect = smtplib.SMTPServerDisconnected()
        self.assertFalse(notify_school(self.school, '区域创建'))
        connect.return_value.send_messages.assert_called_once()
        log = AccountMailLog.objects.get()
        self.assertEqual(log.status, 'unknown')
        self.api.force_authenticate(self.manager)
        self.payload['last_id'] = log.pk
        connect.return_value.send_messages.side_effect = None
        connect.return_value.send_messages.return_value = 1
        self.assertEqual(self.api.post(self.url, self.payload, format='json').data['status'], 'accepted')
        self.assertEqual(self.api.post(self.url, self.payload, format='json').status_code, 409)
        self.assertEqual(len(self.api.get(self.url).data), 2)
        self.assertEqual(self.api.get('/api/account-mail/?status=unknown').data['total'], 0)

    def test_visibility_filters_and_legacy_resend(self):
        self.api.force_authenticate(self.school.user)
        self.assertEqual(self.api.get('/api/account-mail/').status_code, 403)
        self.school.region = None
        self.school.save()
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.get('/api/account-mail/').data['total'], 0)
        self.assertEqual(self.api.post(self.url, self.payload, format='json').status_code, 404)
        self.api.force_authenticate(self.admin)
        self.assertEqual(self.api.get('/api/account-mail/?status=untracked').data['total'], 1)
        self.assertEqual(self.api.post(self.url, self.payload, format='json').data['status'], 'accepted')
        self.assertEqual(self.api.get('/api/account-mail/?status=failed').data['total'], 0)
        School.objects.filter(pk=self.school.pk).update(access_code='stale-code')
        self.payload['last_id'] = AccountMailLog.objects.get().pk
        self.assertEqual(self.api.post(self.url, self.payload, format='json').status_code, 409)

    @patch('apps.regions.email_utils.time.sleep')
    @patch('apps.regions.email_utils.mail.get_connection')
    def test_platform_import_records_auth_refusal_and_preserves_account(self, connect, sleep):
        connect.return_value.open.side_effect = smtplib.SMTPAuthenticationError(535, b'bad credentials')
        row = dict(name='新学校', school_type='primary', province='江苏省', city='徐州市', district='云龙区',
                   contact_name='联系人', contact_position='教师', contact_phone='13900000000',
                   contact_email='school99@example.test', username='school99', password='Ab123456')
        self.api.force_authenticate(self.admin)
        result = self.api.post('/api/schools/import/', {'rows': [row]}, format='json')
        self.assertEqual(result.data['data']['created'], 1, result.data)
        sleep.assert_not_called()
        connect.return_value.send_messages.assert_not_called()
        rows = self.api.get('/api/account-mail/?status=failed').data['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['last']['operation'], '平台导入')
        self.assertIn('535', rows[0]['last']['reason'])

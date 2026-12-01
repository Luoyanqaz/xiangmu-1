"""学校试用验收用例。按模块显式运行，所有业务记录由 Django TestCase 回滚。"""
import re
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.assessments.models import Assessment
from apps.regions.models import Region
from apps.schools.models import AccountApplication, School
from apps.surveys.models import SurveyInstance, SurveyQuestion, SurveyResponse, SurveyTemplate


@override_settings(
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    LLM_ALLOW_NETWORK=False, REPORT_ADVICE_VERSION='20261128',
)
class SchoolReleaseAcceptance(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user('qa-admin', 'admin@example.test', role='admin')
        cls.regional = User.objects.create_user('qa-region', 'region@example.test', role='region_admin')
        cls.region = Region.objects.create(code='110101', name='验收区', province='验收省',
                                           city='验收市', region_admin=cls.regional)
        user = User.objects.create_user('qa-school', 'owner@example.test', role='school')
        cls.school = School.objects.create(user=user, region=cls.region, name='验收小学', school_type='primary')

    def setUp(self):
        self.api = APIClient()

    def apply(self):
        payload = dict(school_name='功能测试学校', school_type='primary', apply_role='school',
                       province='验收省', city='验收市', district='验收区', district_code='110101',
                       contact_name='测试联系人', contact_position='教师',
                       contact_phone='13900000000', contact_email='qa-school@example.test')
        return self.api.post('/api/application/submit/', payload, format='json')

    def review(self, decision):
        response = self.apply()
        self.assertEqual(response.status_code, 201, response.data)
        key = response.data['data']['id']
        self.api.force_authenticate(self.admin)
        response = self.api.post(f'/api/applications/{key}/{decision}/',
                                 {'reject_reason': '请补充学校信息'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def test_application_duplicate_pending_no_mail(self):
        self.assertEqual(self.apply().status_code, 201)
        self.assertEqual(self.apply().status_code, 400)
        self.assertEqual(AccountApplication.objects.filter(contact_email='qa-school@example.test').count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_approval_email_credentials_login(self):
        self.review('approve')
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['qa-school@example.test'])
        username = re.search(r'用户名：(.+)', message.body)[1].strip()
        password = re.search(r'密码：(.+)', message.body)[1].strip()
        browser = APIClient()
        captcha = browser.get('/api/auth/captcha/').data['data']
        self.assertTrue(captcha['captcha_image'].startswith('data:image/png;base64,'))
        key = captcha['captcha_key']
        response = browser.post('/api/auth/login/', dict(username=username, password=password,
                                captcha_key=key, captcha_code=cache.get(f'captcha_{key}')), format='json')
        self.assertEqual(response.status_code, 200)
        browser.credentials(HTTP_AUTHORIZATION='Bearer ' + response.data['data']['access'])
        self.assertEqual(browser.get('/api/auth/current-user/').data['data']['role'], 'school')

    def test_rejection_email_includes_reason_and_no_account(self):
        self.review('reject')
        self.assertEqual(mail.outbox[0].to, ['qa-school@example.test'])
        self.assertIn('请补充学校信息', mail.outbox[0].body)
        self.assertFalse(User.objects.filter(email='qa-school@example.test').exists())

    def check_failed_delivery(self, decision):
        with patch('django.core.mail.send_mail', return_value=0) as send:
            response = self.review(decision)
        send.assert_called_once()
        self.assertNotIn('已发送', response.data['message'])

    def test_failed_approval_delivery(self):
        self.check_failed_delivery('approve')

    def test_failed_rejection_delivery(self):
        self.check_failed_delivery('reject')

    def school_round(self):
        return Assessment.objects.create(school=self.school, status='completed',
                    completed_at=timezone.now(), total_score=3, maturity_level='growing', technology_score=0,
                    score_details={'version': 1, 'secondary_scores': {}, 'observation_scores': {}})

    def report_data(self, assessment):
        self.api.force_authenticate(self.school.user)
        response = self.api.get(f'/api/assessments/{assessment.pk}/data/')
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_school_page_grade_matches_1128_advice_at_three(self):
        data = self.report_data(self.school_round())
        self.assertIn('成熟级', data['suggestions']['overall'])
        self.assertEqual(data['scores']['maturity_level_display'], '成熟级')

    def test_missing_dimension_differs_from_recorded_zero(self):
        data = self.report_data(self.school_round())
        self.assertEqual(data['dimension_scores']['technology'], 0)
        self.assertIn('数据素养暂无有效得分', data['suggestions']['literacy'])
        self.assertIsNone(data['dimension_scores']['literacy'])

    def test_no_observations_have_no_mean(self):
        data = self.report_data(self.school_round())
        self.assertEqual(data['average_scores']['technology'], 0)
        self.assertIsNone(data['average_scores']['literacy'])

    def test_regional_technology_charts_match_latest_observations(self):
        prior = self.school_round()
        prior.score_details['observation_scores'] = dict.fromkeys(('E11', 'E12', 'E21', 'E22'), 5)
        prior.save(update_fields=['score_details'])
        latest = self.school_round()
        latest.score_details['observation_scores'] = {'E11': 2, 'E12': 5, 'E21': 0, 'E22': None}
        latest.save(update_fields=['score_details'])
        for endpoint, user in [('admin', self.admin), ('region-admin', self.regional)]:
            self.api.force_authenticate(user)
            response = self.api.get(f'/api/{endpoint}/region-report/statistics/', {'region_id': self.region.pk})
            self.assertEqual(response.status_code, 200)
            rows = response.data['data']['dimension_statistics']
            technology = next(row for row in rows if row['key'] == 'technology')
            groups = technology['secondary_indicators']
            self.assertEqual([g['label'] for g in groups], ['数据基础设施', '数据安保水平'])
            self.assertEqual([(p['key'], p['average']) for g in groups for p in g['observation_indicators']],
                             [('E11', 2), ('E12', 5), ('E21', 0), ('E22', None)])

    def test_only_platform_admin_gets_collection_from_separate_endpoint(self):
        assessment = self.school_round()
        assessment.survey_snapshot = {'teacher': {'received': 9, 'valid': 4},
                                      'student': {'received': 6, 'valid': 3}}
        assessment.save(update_fields=['survey_snapshot'])
        url = '/api/admin/region-report/survey-collection/'
        params = {'region_id': self.region.pk}
        for user, expected in [(None, 401), (self.school.user, 403), (self.regional, 403), (self.admin, 200)]:
            self.api.force_authenticate(user)
            response = self.api.get(url, params)
            self.assertEqual(response.status_code, expected)
        self.assertEqual(response.data['data']['teacher']['valid'], 4)
        self.assertEqual(response.data['data']['student']['received'], 6)

    def test_actual_25_question_timing_and_discard(self):
        assessment = Assessment.objects.create(school=self.school)
        for role in ('teacher', 'student'):
            template = SurveyTemplate.objects.create(survey_type=role, title=role, description='本说明不计入题数')
            for order in range(1, 25):
                SurveyQuestion.objects.create(template=template, order=order,
                    question_type='single_choice' if order <= 4 else 'scale',
                    question_text='基本信息' if order <= 4 else '量表题', options=['选项'])
            instance = SurveyInstance.objects.create(assessment=assessment, template=template)
            for elapsed, attention, reasons in [(31250, '不符合', []), (31249, '不符合', ['duration']),
                                               (31250, '符合', ['attention'])]:
                with self.subTest(role=role, elapsed=elapsed, attention=attention):
                    with patch('apps.surveys.quality.time.time_ns', return_value=100_000_000_000):
                        form = self.api.get(reverse('survey-public-get', args=[instance.uuid])).data
                    self.assertEqual(len(form['questions']), 25)
                    answers = {f'q{n}': '选项' for n in range(1, 25)}
                    answers['qattention'] = attention
                    with patch('apps.surveys.quality.time.time_ns', return_value=(100_000 + elapsed) * 1_000_000):
                        response = self.api.post(reverse('survey-public-submit', args=[instance.uuid]),
                            dict(attempt=form['attempt'], elapsed_ms=elapsed, answers=answers), format='json')
                    self.assertEqual(response.status_code, 201)
                    row = SurveyResponse.objects.get(pk=response.data['response_id'])
                    self.assertEqual(row.quality_details['question_count'], 25)
                    self.assertEqual(row.quality_details['reasons'], reasons)
                    self.assertEqual(row.is_valid, not reasons)
                    self.assertEqual(len(row.answers), 0 if reasons else 24)

from datetime import timedelta
from importlib import import_module
from unittest.mock import Mock, patch

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.assessments.models import Assessment, AssetAssessment, BehaviorAssessment, InstitutionAssessment, TechnologyAssessment
from apps.assessments.scoring_service import ScoringService
from apps.assessments.services.submission import submit_round
from apps.assessments.serializers import AssessmentSerializer
from apps.schools.models import School
from apps.reports.statistics import latest_completed
from .models import SurveyInstance, SurveyQuestion, SurveyResponse, SurveyTemplate
from .quality import collection, regional_collection


class SurveyQualityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user('school', 'school@test.local', 'pw')
        cls.school = School.objects.create(user=user, name='测试学校', contact_email=user.email)
        cls.round = Assessment.objects.create(school=cls.school)
        cls.instances = {}
        for role, order in [('teacher', 6), ('student', 4)]:
            template = SurveyTemplate.objects.create(survey_type=role, title=role)
            SurveyQuestion.objects.create(template=template, question_type='scale', order=order,
                                          question_text='测试题', options=['符合', '不符合'])
            cls.instances[role] = SurveyInstance.objects.create(template=template, assessment=cls.round)

    def answer(self, role, attention, elapsed, repeat=False):
        api = APIClient()
        instance = self.instances[role]
        with patch('apps.surveys.quality.time.time_ns', return_value=100_000_000_000):
            form = api.get(reverse('survey-public-get', args=[instance.uuid])).data
        self.assertEqual(len(form['questions']), 2)
        answers = {'q' + str(q['order']): '符合' for q in form['questions']}
        answers['qattention'] = attention
        payload = {'attempt': form['attempt'], 'elapsed_ms': elapsed, 'answers': answers}
        url = reverse('survey-public-submit', args=[instance.uuid])
        with patch('apps.surveys.quality.time.time_ns', return_value=(100_000 + elapsed) * 1_000_000):
            result = api.post(url, payload, format='json')
            self.assertEqual(result.status_code, 201, result.data)
            if repeat:
                self.assertEqual(api.post(url, payload, format='json').data, result.data)
        return SurveyResponse.objects.get(id=result.data['response_id'])

    def use_previous_submission_rule(self):
        self.round.require_valid_surveys = False
        self.round.save(update_fields=['require_valid_surveys'])

    def test_new_links_have_independent_eight_day_deadlines(self):
        api = APIClient()
        api.force_authenticate(self.school.user)
        assessment = Assessment.objects.create(school=self.school)
        start = timezone.now()
        payload = {'assessment_id': assessment.pk, 'survey_type': 'teacher'}
        with patch.object(timezone, 'now', return_value=start):
            result = api.post(reverse('survey-instance-list'), payload)
            self.assertEqual(result.status_code, 201, result.data)
        teacher = assessment.survey_instances.get()
        self.assertEqual(teacher.expired_at, start + timedelta(hours=192))
        original = teacher.uuid
        with patch.object(timezone, 'now', return_value=start + timedelta(days=1)), patch(
                'apps.surveys.views.generate_qrcode_and_save', return_value='test.png'):
            self.assertEqual(api.post(reverse('survey-instance-list'), payload).status_code, 200)
            self.assertEqual(api.get(f'/api/surveys/assessments/{assessment.pk}/literacy/publish/').status_code, 200)
            self.assertEqual(api.post(reverse('survey-instance-regenerate-link', args=[teacher.pk])).status_code, 200)
        teacher.refresh_from_db()
        self.assertNotEqual(teacher.uuid, original)
        self.assertEqual(teacher.expired_at, start + timedelta(days=8))
        student = assessment.survey_instances.get(template__survey_type='student')
        self.assertEqual(student.expired_at, start + timedelta(days=9))

    def test_extend_open_links_once_and_keep_answers_until_new_deadline(self):
        migrate = import_module('apps.surveys.migrations.0004_extend_active_surveys').extend_active_surveys
        now = timezone.now()
        start = now - timedelta(days=3)
        teacher = self.instances['teacher']
        old_uuid = teacher.uuid
        self.answer('teacher', '不符合', 2500)
        self.answer('teacher', '符合', 2500)
        answers = list(teacher.responses.values())
        for offset, instance in enumerate(self.instances.values()):
            issued = start + timedelta(hours=offset)
            SurveyInstance.objects.filter(pk=instance.pk).update(
                created_at=issued + timedelta(milliseconds=5), expired_at=issued + timedelta(days=5))
        for _ in range(2):
            migrate(apps, Mock(connection=connection))
        teacher.refresh_from_db()
        self.assertEqual(teacher.uuid, old_uuid)
        self.assertEqual(teacher.collected_count, 2)
        self.assertEqual(list(teacher.responses.values()), answers)
        self.assertEqual(teacher.expired_at, start + timedelta(days=8))
        self.assertEqual(self.round.survey_instances.get(template__survey_type='student').expired_at,
                         start + timedelta(days=8, hours=1))
        api = APIClient()
        url = reverse('survey-public-get', args=[old_uuid])
        with patch.object(timezone, 'now', return_value=start + timedelta(days=6)):
            self.assertTrue(self.answer('teacher', '不符合', 2500).is_valid)
            form = api.get(url).data
        with patch.object(timezone, 'now', return_value=teacher.expired_at):
            self.assertEqual(api.get(url).status_code, 400)
            late = api.post(reverse('survey-public-submit', args=[old_uuid]), {
                'attempt': form['attempt'], 'answers': {'q6': '符合', 'qattention': '不符合'},
                'elapsed_ms': 3000}, format='json')
            self.assertEqual(late.data['error'], '问卷已过期')
        self.assertEqual(collection(self.round)['teacher'], {'received': 3, 'valid': 2})

    def test_extension_skips_closed_legacy_and_nonstandard_deadlines(self):
        migrate = import_module('apps.surveys.migrations.0004_extend_active_surveys').extend_active_surveys
        now = timezone.now()
        for status, quality, active, age, hours in [
            ('draft', True, True, 120, 120), ('draft', True, True, 121, 120),
            ('draft', True, False, 1, 120), ('draft', False, True, 1, 120),
            ('draft', True, True, 1, 192), ('draft', True, True, 1, 48),
            *[(state, True, True, 1, 120) for state in ('collecting', 'analyzing', 'completed', 'expired')],
        ]:
            assessment = Assessment.objects.create(school=self.school, status=status, check_survey_quality=quality)
            start = now - timedelta(hours=age)
            instance = SurveyInstance.objects.create(assessment=assessment, template=self.instances['teacher'].template,
                                                     is_active=active, expired_at=start + timedelta(hours=hours))
            SurveyInstance.objects.filter(pk=instance.pk).update(created_at=start)
        before = list(SurveyInstance.objects.order_by('pk').values())
        with patch.object(timezone, 'now', return_value=now):
            migrate(apps, Mock(connection=connection))
        self.assertEqual(list(SurveyInstance.objects.order_by('pk').values()), before)

    def test_previous_round_one_valid_group_filters_answers_and_freezes_counts(self):
        self.use_previous_submission_rule()
        good = self.answer('teacher', '不符合', 2500, repeat=True)
        self.assertTrue(good.is_valid)
        self.assertNotIn('qattention', good.answers)
        self.assertEqual(self.answer('teacher', '符合', 2500).quality_details['reasons'], ['attention'])
        bad = self.answer('student', '不符合', 2499)
        self.assertEqual(bad.quality_details['reasons'], ['duration'])
        self.assertEqual(bad.answers, {})
        submit_round(self.round, Mock())
        self.round.refresh_from_db()
        counts = collection(self.round)
        self.assertEqual(counts, {'teacher': {'valid': 1, 'received': 2}, 'student': {'valid': 0, 'received': 1}})
        scoring = ScoringService(self.round)
        scoring.calculate_all_scores()
        self.assertEqual(scoring.observation_scores['A11'], 0.5)
        self.assertEqual(scoring.secondary_scores['A2'], 0)
        self.assertEqual(regional_collection([self.round])['shortages']['student'], 1)
        self.assertIsNone(submit_round(self.round, Mock()))
        self.assertEqual(APIClient().get(reverse('survey-public-get', args=[self.instances['teacher'].uuid])).status_code, 403)

    def test_only_student_and_both_groups(self):
        self.answer('student', '不符合', 2501)
        scoring = ScoringService(self.round)
        scoring.calculate_all_scores()
        self.assertGreater(scoring.secondary_scores['A2'], 0)
        self.assertEqual(scoring.secondary_scores['A1'], 0)
        self.assertEqual(regional_collection([self.round])['shortages']['teacher'], 1)
        self.answer('teacher', '不符合', 2500)
        submit_round(self.round, Mock())
        self.round.refresh_from_db()
        self.assertEqual(collection(self.round)['teacher']['valid'], 1)
        self.assertEqual(regional_collection([self.round])['shortages'], {'both': 0, 'teacher': 0, 'student': 0})

    def test_both_groups_without_valid_responses_keep_non_survey_scores(self):
        self.use_previous_submission_rule()
        bad = self.answer('student', '符合', 2499)
        self.assertEqual(bad.quality_details['reasons'], ['attention', 'duration'])
        InstitutionAssessment.objects.create(assessment=self.round, management_doc_status='follow_policy')
        TechnologyAssessment.objects.create(assessment=self.round, has_independent_data_center=True,
                                            data_center_standard='fully_compliant', student_device_ratio='low',
                                            teacher_device_ratio='low')
        BehaviorAssessment.objects.create(assessment=self.round, published_paper_count=2)
        AssetAssessment.objects.create(assessment=self.round)
        submit_round(self.round, Mock())
        self.round.refresh_from_db()
        scoring = ScoringService(self.round)
        scores = scoring.calculate_all_scores()
        points = self.round.score_details['observation_scores']
        for key in ('A11', 'A31', 'C23', 'D11', 'D12', 'D13'):
            self.assertEqual(points[key], 0)
        self.assertEqual(scores['literacy_score'], 0)
        self.assertEqual(points['E11'], 5)
        self.assertGreater(points['B31'], 0)
        self.assertGreater(points['C21'], 0)
        self.assertGreater(scores['total_score'], 0)
        self.assertEqual(regional_collection([self.round])['shortages']['both'], 1)

    def test_legacy_links_and_expired_links(self):
        self.use_previous_submission_rule()
        self.round.check_survey_quality = False
        self.round.save()
        api = APIClient()
        instance = self.instances['teacher']
        form = api.get(reverse('survey-public-get', args=[instance.uuid])).data
        self.assertNotIn('attempt', form)
        url = reverse('survey-public-submit', args=[instance.uuid])
        self.assertEqual(api.post(url, {'answers': {'q6': '符合'}}, format='json').status_code, 201)
        self.assertEqual(collection(self.round)['teacher'], {'received': 1, 'valid': None})
        self.assertEqual(regional_collection([self.round])['teacher']['unjudged'], 1)
        instance.expired_at = timezone.now()
        instance.save()
        self.assertEqual(api.post(url, {'answers': {}}, format='json').status_code, 400)

    def assert_submission_blocked(self, message):
        api = APIClient()
        api.force_authenticate(self.school.user)
        info = AssessmentSerializer(self.round).data
        self.assertEqual(info['survey_submission_message'], message)
        self.assertFalse(info['module_status']['literacy'])
        with patch('apps.assessments.tasks.calculate_assessment_scores.delay') as score_task, \
             patch('apps.reports.views.generate_assessment_report.delay') as report_task:
            for endpoint in ('assessment-submit', 'generate_report'):
                response = api.post(reverse(endpoint, args=[self.round.pk]))
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data['error'], message)
            score_task.assert_not_called()
            report_task.assert_not_called()
        self.round.refresh_from_db()
        self.assertEqual(self.round.status, 'draft')
        self.assertIsNone(self.round.survey_snapshot)

    def test_new_round_requires_both_valid_groups_before_freezing(self):
        self.assertTrue(self.round.require_valid_surveys)
        invalid = self.answer('student', '非常不符合', 2499, repeat=True)
        self.assertEqual(invalid.quality_details['reasons'], ['attention', 'duration'])
        self.assert_submission_blocked('教师、学生有效样本均不足')
        self.answer('teacher', '不符合', 2500)
        self.assert_submission_blocked('学生有效样本不足')
        self.answer('student', '不符合', 2500)
        info = AssessmentSerializer(self.round).data
        self.assertEqual(info['survey_submission_message'], '')
        self.assertTrue(info['module_status']['literacy'])
        submit_round(self.round, Mock())
        self.round.refresh_from_db()
        self.assertEqual(self.round.survey_snapshot, {'teacher': {'received': 1, 'valid': 1},
                                                    'student': {'received': 2, 'valid': 1}})

    def test_new_round_with_only_student_valid_after_teacher_expiry(self):
        self.answer('student', '不符合', 2500)
        teacher = self.instances['teacher']
        teacher.expired_at = timezone.now()
        teacher.save(update_fields=['expired_at'])
        self.assert_submission_blocked('教师有效样本不足')

    def test_restart_archives_old_round_and_starts_two_fresh_surveys(self):
        previous = Assessment.objects.create(school=self.school, status='completed', total_score=3)
        self.answer('teacher', '不符合', 2500)
        self.answer('student', '非常不符合', 2500)
        student = self.instances['student']
        student.expired_at = timezone.now()
        student.save(update_fields=['expired_at'])
        api = APIClient()
        api.force_authenticate(self.school.user)
        surveys = reverse('assessment-surveys', args=[self.round.pk])
        self.assertIsInstance(api.get(surveys).data, list)
        self.assertEqual(api.get(surveys, {'with_restart_status': 1}).data['expired_sample_roles'], ['student'])
        restart = reverse('assessment-restart', args=[self.round.pk])
        restarted_at = timezone.now()
        with patch.object(timezone, 'now', return_value=restarted_at):
            result = api.post(restart)
        self.assertEqual(result.status_code, 201, result.data)
        fresh = Assessment.objects.get(pk=result.data['id'])
        self.round.refresh_from_db()
        self.assertEqual(self.round.status, 'expired')
        self.assertIsNone(self.round.total_score)
        self.assertEqual(self.round.survey_snapshot, {'teacher': {'received': 1, 'valid': 1},
                                                    'student': {'received': 1, 'valid': 0}})
        self.assertEqual(latest_completed().get(school=self.school), previous)
        self.assertEqual(fresh.status, 'draft')
        self.assertEqual(result.data['survey_submission_message'], '教师、学生有效样本均不足')
        self.assertEqual(set(fresh.survey_instances.values_list('template__survey_type', flat=True)), {'teacher', 'student'})
        old_ids = {s.uuid for s in self.instances.values()}
        for instance in fresh.survey_instances.all():
            self.assertNotIn(instance.uuid, old_ids)
            self.assertEqual(instance.expired_at, restarted_at + timedelta(days=8))
            self.assertEqual(api.get(reverse('survey-public-get', args=[instance.uuid])).status_code, 200)
        for instance in self.instances.values():
            self.assertEqual(api.get(reverse('survey-public-get', args=[instance.uuid])).status_code, 404)
        for endpoint in ('get_report_data', 'assessment-data'):
            self.assertEqual(api.get(reverse(endpoint, args=[self.round.pk])).status_code, 400)
        self.assertEqual(api.post(restart).status_code, 409)
        self.assertEqual(api.post(reverse('assessment-list')).data['id'], fresh.pk)
        self.assertEqual(Assessment.objects.filter(school=self.school, status='draft').count(), 1)
        self.instances = {s.template.survey_type: s for s in fresh.survey_instances.all()}
        for role in self.instances:
            self.answer(role, '不符合', 2500)
        submit_round(fresh, Mock())
        fresh.refresh_from_db()
        self.assertEqual(fresh.survey_snapshot, dict.fromkeys(('student', 'teacher'), {'received': 1, 'valid': 1}))

    def test_restart_requires_expired_missing_group_and_own_new_rule_round(self):
        api = APIClient()
        api.force_authenticate(self.school.user)
        restart = reverse('assessment-restart', args=[self.round.pk])
        self.assertEqual(api.post(restart).status_code, 400)
        self.answer('teacher', '不符合', 2500)
        self.instances['teacher'].expired_at = timezone.now()
        self.instances['teacher'].save(update_fields=['expired_at'])
        self.assertEqual(api.post(restart).status_code, 400)  # 已到期的是样本充足的群体
        student = self.instances['student']
        student.expired_at = timezone.now()
        student.save(update_fields=['expired_at'])
        other = User.objects.create_user('other-school', 'other@example.test', 'pw')
        School.objects.create(user=other, name='其他学校')
        api.force_authenticate(other)
        self.assertEqual(api.post(restart).status_code, 404)
        api.force_authenticate(self.school.user)
        student.template.is_active = False
        student.template.save(update_fields=['is_active'])
        self.assertEqual(api.post(restart).status_code, 409)
        self.round.refresh_from_db()
        self.assertEqual(self.round.status, 'draft')
        self.assertIsNone(self.round.survey_snapshot)
        self.assertTrue(self.round.survey_instances.filter(is_active=True).exists())
        self.use_previous_submission_rule()
        self.assertEqual(api.post(restart).status_code, 400)

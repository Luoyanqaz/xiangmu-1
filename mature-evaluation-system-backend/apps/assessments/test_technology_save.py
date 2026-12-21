from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.assessments.models import Assessment, TechnologyAssessment
from apps.assessments.scoring_service import ScoringService
from apps.assessments.services.module_status import compute_module_status
from apps.schools.models import School


class TechnologySaveTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.user = User.objects.create_user('tech_school', 'tech@example.test', password='testpass', role='school')
        self.school = School.objects.create(
            user=self.user,
            name='技术测试学校',
            school_type='primary',
            contact_email='tech@example.test',
        )
        self.assessment = Assessment.objects.create(school=self.school, status='draft')
        TechnologyAssessment.objects.create(assessment=self.assessment)
        self.api.force_authenticate(self.user)
        self.url = f'/api/assessments/{self.assessment.id}/save_technology/'

    def test_save_technology_accepts_zero_security_ratio(self):
        payload = {
            'has_independent_data_center': False,
            'data_center_standard': None,
            'cloud_dedicated_service': None,
            'student_device_ratio': 'medium',
            'teacher_device_ratio': 'low',
            'has_data_platform': True,
            'platform_build_mode': 'self_built',
            'security_certified_count': 0,
            'security_certified_ratio': 'zero',
            'has_security_incident': False,
        }
        response = self.api.put(self.url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['security_certified_ratio'], 'zero')

        self.assessment = Assessment.objects.get(pk=self.assessment.pk)
        tech = self.assessment.technology
        self.assertEqual(tech.security_certified_ratio, 'zero')
        self.assertEqual(tech.get_security_certified_ratio_display(), '认定比例 = 0')
        self.assertTrue(compute_module_status(self.assessment)['technology'])

        scorer = ScoringService(self.assessment)
        score = scorer.calculate_technology_score()
        self.assertEqual(scorer.observation_scores['E21'], 0.0)
        self.assertEqual(scorer.observation_scores['E22'], 5.0)
        self.assertGreater(score, 0)

    def test_save_technology_accepts_all_valid_ratios_and_rejects_invalid(self):
        for ratio in ('zero', 'low', 'medium', 'high'):
            response = self.api.put(
                self.url,
                {'platform_build_mode': 'mixed', 'security_certified_ratio': ratio},
                format='json',
            )
            self.assertEqual(response.status_code, 200, (ratio, response.data))

        bad = self.api.put(self.url, {'security_certified_ratio': 'invalid'}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertIn('security_certified_ratio', bad.data)

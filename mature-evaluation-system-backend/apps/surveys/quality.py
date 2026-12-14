"""按评估轮次区分历史口径与有效问卷口径。"""
import time
import uuid
from datetime import timedelta

from django.core import signing
from django.db.models import Count, Q
from django.utils import timezone

from .models import SurveyResponse

ROLES = ('teacher', 'student')
ATTENTION = 'attention'
SALT = 'surveys.displayed-questions.v1'
MIN_MS_PER_QUESTION = 1250
COLLECTION_PERIOD = timedelta(hours=192)


def scored_responses(instance, assessment):
    rows = instance.responses.all()
    return rows.filter(is_valid=True) if assessment.check_survey_quality else rows


def issue_attempt(instance, questions):
    return signing.dumps({
        'link': str(instance.uuid), 'id': str(uuid.uuid4()),
        'start_ms': time.time_ns() // 1_000_000, 'count': len(questions),
        'required': ['q' + str(q['order']) for q in questions if q['is_required']],
    }, salt=SALT, compress=True)


def evaluate(attempt, answers, elapsed_ms):
    duration = max(0, min(elapsed_ms, time.time_ns() // 1_000_000 - attempt['start_ms']))
    reasons = []
    if answers.get('q' + ATTENTION) != '不符合':
        reasons.append('attention')
    if duration < MIN_MS_PER_QUESTION * attempt['count']:
        reasons.append('duration')
    return {'question_count': attempt['count'], 'duration_ms': duration, 'reasons': reasons}


def collection(assessment):
    if assessment.survey_snapshot is not None:
        return assessment.survey_snapshot
    counts = {role: {'received': 0, 'valid': 0 if assessment.check_survey_quality else None} for role in ROLES}
    rows = SurveyResponse.objects.filter(instance__assessment=assessment).values('instance__template__survey_type').annotate(
        received=Count('pk'), valid=Count('pk', filter=Q(is_valid=True)))
    for row in rows:
        role = row['instance__template__survey_type']
        if role in counts:
            counts[role]['received'] = row['received']
            if assessment.check_survey_quality:
                counts[role]['valid'] = row['valid']
    return counts


def sample_shortage(counts):
    teacher_missing = counts['teacher']['valid'] == 0
    student_missing = counts['student']['valid'] == 0
    if teacher_missing and student_missing:
        return '教师、学生有效样本均不足'
    if teacher_missing:
        return '教师有效样本不足'
    if student_missing:
        return '学生有效样本不足'
    return ''


def expired_sample_roles(assessment, instances, counts):
    """已有链接过期且该群体没有其他可用链接时，才需要重开。"""
    if assessment.status != 'draft' or not assessment.require_valid_surveys:
        return []
    now = timezone.now()
    expired = set()
    open_roles = set()
    for instance in instances:
        role = instance.template.survey_type
        if instance.expired_at and instance.expired_at <= now:
            expired.add(role)
        elif instance.is_active:
            open_roles.add(role)
    return [role for role in ROLES if role in expired - open_roles and counts[role]['valid'] == 0]


def regional_collection(assessments):
    totals = {role: {'received': 0, 'valid': 0, 'unjudged': 0} for role in ROLES}
    shortages = {'teacher': 0, 'student': 0, 'both': 0}
    for assessment in assessments:
        counts = collection(assessment)
        missing = []
        for role in ROLES:
            received, valid = counts[role]['received'], counts[role]['valid']
            totals[role]['received'] += received
            if valid is None:
                totals[role]['unjudged'] += received
            else:
                totals[role]['valid'] += valid
                if valid == 0:
                    missing.append(role)
        if missing:
            shortages['both' if len(missing) == 2 else missing[0]] += 1
    for counts in totals.values():
        counts['invalid'] = counts['received'] - counts['valid'] - counts['unjudged']
    return {**totals, 'shortages': shortages}

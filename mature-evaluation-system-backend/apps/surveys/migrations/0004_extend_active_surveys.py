"""只延长仍在收集的原 120 小时问卷，回退代码时保留已公布的截止时间。"""
from datetime import timedelta

from django.db import migrations
from django.db.models import F
from django.utils import timezone


def extend_active_surveys(apps, schema_editor):
    alias = schema_editor.connection.alias
    Assessment = apps.get_model('assessments', 'Assessment')
    Survey = apps.get_model('surveys', 'SurveyInstance')
    Template = apps.get_model('surveys', 'SurveyTemplate')
    templates = list(Template.objects.using(alias).filter(
        survey_type__in=('teacher', 'student')
    ).values_list('pk', flat=True))
    # 与提交、重开共用评估行锁。旧版未校验草稿仍按原整轮期限结算。
    drafts = list(Assessment.objects.using(alias).select_for_update().filter(
        status='draft', check_survey_quality=True, survey_snapshot__isnull=True,
        pk__in=Survey.objects.using(alias).filter(
            is_active=True, template_id__in=templates, expired_at__gt=timezone.now()
        ).values('assessment_id'),
    ).order_by('pk').values_list('pk', flat=True))
    # 原截止时间在写入 created_at 前计算，允许一分钟写入时差。
    # 排除自定义期限、已延长的记录和新版本创建的 192 小时问卷。
    original = F('created_at') + timedelta(hours=120)
    Survey.objects.using(alias).filter(
        assessment_id__in=drafts, template_id__in=templates, is_active=True,
        expired_at__gt=timezone.now(),
        expired_at__range=(original - timedelta(minutes=1), original + timedelta(minutes=1)),
    ).update(expired_at=F('expired_at') + timedelta(hours=72))


class Migration(migrations.Migration):
    dependencies = [
        ('assessments', '0022_assessment_expired_status'),
        ('surveys', '0003_surveyresponse_attempt_id_surveyresponse_is_valid_and_more'),
    ]
    operations = [
        migrations.RunPython(extend_active_surveys, migrations.RunPython.noop, atomic=True),
    ]

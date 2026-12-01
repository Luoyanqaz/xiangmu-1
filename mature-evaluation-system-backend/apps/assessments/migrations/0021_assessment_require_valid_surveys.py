from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('assessments', '0020_assessment_check_survey_quality_and_more')]

    operations = [
        # 存量轮次保留原提交口径，从下一轮评估起启用。
        migrations.AddField(
            model_name='assessment', name='require_valid_surveys',
            field=models.BooleanField(default=False, editable=False, verbose_name='提交时教师和学生均须有有效答卷'),
        ),
        migrations.AlterField(
            model_name='assessment', name='require_valid_surveys',
            field=models.BooleanField(default=True, editable=False, verbose_name='提交时教师和学生均须有有效答卷'),
        ),
    ]

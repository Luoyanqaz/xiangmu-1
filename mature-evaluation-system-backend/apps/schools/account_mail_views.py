from contextlib import closing
from datetime import timedelta

from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from apps.accounts.permissions import IsPlatformAdmin, IsRegionAdmin, get_user_region
from apps.regions.email_utils import AccountMailSession, school_message
from .models import AccountMailLog, School


def schools_for(user):
    schools = School.objects.filter(user__role='school')
    if user.is_admin_user():
        return schools
    region = get_user_region(user)
    return schools.filter(region=region) if region and region.is_active else schools.none()


def log_data(log):
    return {'id': log.pk, 'operation': log.operation, 'recipient': log.recipient,
            'status': log.status, 'reason': log.reason, 'created_at': log.created_at}


@api_view(['GET'])
@permission_classes([IsPlatformAdmin | IsRegionAdmin])
def mail_list(request):
    latest = AccountMailLog.objects.filter(school=OuterRef('pk')).order_by('-pk')
    rows = schools_for(request.user).annotate(last_id=Subquery(latest.values('id')[:1]),
                                              last_state=Subquery(latest.values('status')[:1]))
    term = request.query_params.get('search', '').strip()
    if term:
        rows = rows.filter(name__icontains=term)
    state = request.query_params.get('status')
    if state == 'untracked':
        rows = rows.filter(last_id__isnull=True)
    elif state:
        rows = rows.filter(last_state=state)
    try:
        page = max(1, int(request.query_params.get('page', 1)))
    except ValueError:
        return Response({'error': '页码无效'}, status=400)
    total = rows.count()
    page = min(page, max(1, (total + 19) // 20))
    schools = list(rows.order_by('-last_id', 'pk')[(page-1)*20:page*20])
    logs = AccountMailLog.objects.in_bulk([s.last_id for s in schools if s.last_id])
    return Response({'total': total, 'page': page, 'rows': [
        {'id': s.pk, 'name': s.name, 'recipient': s.contact_email,
         'last': log_data(logs[s.last_id]) if s.last_id else None} for s in schools]})


@api_view(['GET', 'POST'])
@permission_classes([IsPlatformAdmin | IsRegionAdmin])
def school_mail(request, school_id):
    schools = schools_for(request.user)
    if request.method == 'GET':
        school = get_object_or_404(schools, pk=school_id)
        return Response([log_data(log) for log in school.account_mail_logs.order_by('-pk')])
    with transaction.atomic():
        school = get_object_or_404(schools.select_for_update().select_related('user'), pk=school_id)
        previous = school.account_mail_logs.order_by('-pk').first()
        if ('last_id' not in request.data or request.data['last_id'] != (previous.pk if previous else None)
                or request.data.get('recipient') != school.contact_email):
            return Response({'error': '发送记录或邮箱已变更，请刷新后确认'}, status=409)
        if previous and previous.status == 'pending':
            if previous.created_at > timezone.now() - timedelta(minutes=10):
                return Response({'error': '当前已有发送任务'}, status=409)
            if not request.data.get('confirmed'):
                return Response({'error': '上次发送结果未返回，请核实收件后再操作'}, status=409)
            previous.status, previous.reason = 'unknown', '上次发送未返回结果'
            previous.save(update_fields=['status', 'reason'])
        if request.data.get('confirmed') is not True:
            return Response({'error': '请先确认学校和收件邮箱'}, status=400)
        if school.user.last_login is not None:
            return Response({'error': '该账号已有登录记录，需要找回密码时请使用密码重置流程'}, status=409)
        if (not school.user.is_active or school.contact_email != school.user.email or not school.access_code
                or not school.user.check_password(school.access_code)):
            return Response({'error': '账号、登记邮箱或初始密码已变更，请核实后处理'}, status=409)
        log = AccountMailLog.objects.create(school=school, recipient=school.contact_email, operation='人工补发')
        content = school_message(school)
    with closing(AccountMailSession()) as session:
        session.deliver(log, *content)
    return Response(log_data(log))

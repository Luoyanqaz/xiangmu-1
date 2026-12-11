"""学校账号通知按次留痕。仅在提交邮件前重试临时连接错误。"""
import logging
import smtplib
import socket
import time
from contextlib import closing

from django.conf import settings
from django.core import mail

from apps.schools.models import AccountMailLog

logger = logging.getLogger(__name__)


def school_message(school):
    school_name = school.name
    username = school.user.username
    password = school.access_code
    subject = "【中小学数据文化成熟度评估监测系统】账号创建通知"
    message = f"""尊敬的 {school_name} 用户：

您好！

您的学校账号已创建成功，以下是您的登录信息：

登录地址：{settings.FRONTEND_URL}
用户名：{username}
密码：{password}
======================================================
智能学习与评价江苏省产业技术工程化中心
邮箱:2020250606@jsnu.edu.cn
地址:江苏省徐州市铜山新区上海路101号
此邮件由系统自动发送，请勿回复
======================================================
"""
    return subject, message


def error_label(exc):
    code = getattr(exc, 'smtp_code', None)
    if isinstance(exc, smtplib.SMTPRecipientsRefused) and exc.recipients:
        code = next(iter(exc.recipients.values()))[0]
    return type(exc).__name__ + (f' (SMTP {code})' if isinstance(code, int) else '')


class AccountMailSession:
    def __init__(self):
        self.backend = None
        self.blocked = ''

    def close(self):
        if self.backend is not None:
            try:
                self.backend.close()
            except OSError:
                pass
            finally:
                self.backend = None

    def connect(self):
        if self.backend is not None:
            return
        for attempt in range(3):
            try:
                self.backend = mail.get_connection(timeout=5, fail_silently=False)
                self.backend.open()
                return
            except OSError as exc:
                self.close()
                if isinstance(exc, smtplib.SMTPResponseException):
                    temporary = 400 <= exc.smtp_code < 500
                else:
                    temporary = isinstance(exc, (ConnectionError, TimeoutError, smtplib.SMTPServerDisconnected))
                    if isinstance(exc, socket.gaierror):
                        temporary = exc.errno == socket.EAI_AGAIN
                if not temporary or attempt == 2:
                    raise
                time.sleep(2 ** attempt)

    def deliver(self, log, subject, message):
        state = 'failed'
        reason = ('本批次已暂停，未尝试发送。' + self.blocked) if self.blocked else ''
        if not reason:
            try:
                self.connect()
            except Exception as exc:
                self.blocked = reason = '连接或认证失败：' + error_label(exc)
            else:
                try:
                    if settings.EMAIL_BACKEND in (
                        'django.core.mail.backends.console.EmailBackend',
                        'django.core.mail.backends.dummy.EmailBackend',
                        'django.core.mail.backends.filebased.EmailBackend',
                    ):
                        reason = '当前邮件后端仅用于本地测试'
                    elif mail.send_mail(subject, message, settings.DEFAULT_FROM_EMAIL,
                                        [log.recipient], connection=self.backend, fail_silently=False) == 1:
                        state = 'accepted'
                    else:
                        reason = '邮件后端返回 0'
                except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused) as exc:
                    reason = '邮件被拒绝：' + error_label(exc)
                    self.close()
                except Exception as exc:
                    state, reason = 'unknown', '发送中断，需核对投递结果：' + error_label(exc)
                    self.close()
        log.status, log.reason = state, reason
        log.save(update_fields=['status', 'reason'])
        logger.info('学校账号邮件 log_id=%s school_id=%s status=%s reason=%s',
                    log.pk, log.school_id, state, reason)
        return state == 'accepted'


def notify_school(school, operation, session=None, content=None):
    log = AccountMailLog.objects.create(school=school, operation=operation, recipient=school.contact_email)
    subject, message = content or school_message(school)
    if session is not None:
        return session.deliver(log, subject, message)
    with closing(AccountMailSession()) as session:
        return session.deliver(log, subject, message)

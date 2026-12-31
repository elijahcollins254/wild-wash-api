import logging
import hashlib
import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import ScheduleEntry
from .schedule_messages import render_schedule_message_template


logger = logging.getLogger(__name__)
SCHEDULE_TIME_ZONE = ZoneInfo('Africa/Nairobi')


def send_schedule_sms(phone, message, order_code):
    from services.sms_service import AfricasTalkingSMSService

    if order_code not in message:
        message = f'Order ID: {order_code}. {message}'
    return AfricasTalkingSMSService().send_sms(phone, message)


def schedule_reminder_default_message(entry):
    date_text = f'{entry.date:%A}, {entry.date.day} {entry.date:%B} {entry.date.year}'
    time_text = entry.time.strftime('%I:%M %p').lstrip('0')
    return f'Reminder: You have {entry.title} booked for {date_text} at {time_text}.'


def issue_location_request_link(entry):
    token = secrets.token_urlsafe(32)
    entry.location_request_token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
    scheduled_at = datetime.combine(entry.date, entry.time).replace(tzinfo=SCHEDULE_TIME_ZONE)
    entry.location_request_expires_at = max(
        scheduled_at + timedelta(days=1),
        timezone.now() + timedelta(days=7),
    )
    entry.save(update_fields=[
        'location_request_token_hash',
        'location_request_expires_at',
        'updated_at',
    ])
    frontend_url = getattr(settings, 'WILDWASH_FRONTEND_URL', 'https://www.wildwash.co.ke').rstrip('/')
    return f'{frontend_url}/schedule/location/{token}'


def send_schedule_sms_with_location_link(entry):
    link = issue_location_request_link(entry)
    reminder_message = schedule_reminder_default_message(entry)
    message_parts = [reminder_message]
    template_message = render_schedule_message_template(entry.reminder_template, entry)
    if template_message:
        message_parts.append(template_message)
    if entry.reminder_message.strip():
        message_parts.append(f'Additional message: {entry.reminder_message.strip()}')
    address_request = (
        'Please enter your address using this link so we can execute your order '
        f'efficiently and on time: {link}'
    )
    sms_body = (
        f'Order ID: {entry.order_code}. '
        f'{" ".join(message_parts)} {address_request}'
    )
    try:
        result = send_schedule_sms(entry.phone, sms_body, entry.order_code)
    except Exception:
        entry.location_request_token_hash = ''
        entry.location_request_expires_at = None
        entry.save(update_fields=[
            'location_request_token_hash',
            'location_request_expires_at',
            'updated_at',
        ])
        raise

    if not result or result.get('status') != 'success':
        entry.location_request_token_hash = ''
        entry.location_request_expires_at = None
        entry.save(update_fields=[
            'location_request_token_hash',
            'location_request_expires_at',
            'updated_at',
        ])
    return result


def get_entry_for_location_token(token):
    if not token or len(token) > 128:
        return None
    token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
    return ScheduleEntry.objects.filter(
        location_request_token_hash=token_hash,
        location_request_expires_at__gt=timezone.now(),
    ).first()


def send_due_schedule_reminder(entry_id, now=None):
    now = now or timezone.now()
    local_now = now.astimezone(SCHEDULE_TIME_ZONE)

    with transaction.atomic():
        entry = (
            ScheduleEntry.objects.select_for_update()
            .filter(pk=entry_id)
            .first()
        )
        if (
            entry is None
            or not entry.automatic_reminder_enabled
            or entry.completed
            or entry.automatic_reminder_sent_at is not None
        ):
            return 'skipped'

        scheduled_at = datetime.combine(entry.date, entry.time).replace(tzinfo=SCHEDULE_TIME_ZONE)
        reminder_at = scheduled_at - timedelta(minutes=entry.reminder_lead_minutes)
        if reminder_at > local_now:
            return 'skipped'

        try:
            result = send_schedule_sms_with_location_link(entry)
        except Exception as error:
            logger.exception('Automatic schedule reminder failed for entry %s.', entry.pk)
            entry.automatic_reminder_last_error = str(error)[:1000]
            entry.save(update_fields=['automatic_reminder_last_error', 'updated_at'])
            return 'failed'

        if not result or result.get('status') != 'success':
            error_message = (
                result.get('message', 'No response from SMS service')
                if result
                else 'No response from SMS service'
            )
            logger.error(
                'Automatic schedule reminder failed for entry %s: %s',
                entry.pk,
                error_message,
            )
            entry.automatic_reminder_last_error = error_message[:1000]
            entry.save(update_fields=['automatic_reminder_last_error', 'updated_at'])
            return 'failed'

        entry.automatic_reminder_sent_at = timezone.now()
        entry.automatic_reminder_last_error = ''
        entry.save(update_fields=[
            'automatic_reminder_sent_at',
            'automatic_reminder_last_error',
            'updated_at',
        ])
        return 'sent'


def process_due_schedule_reminders(now=None):
    now = now or timezone.now()
    local_today = now.astimezone(SCHEDULE_TIME_ZONE).date()
    entry_ids = ScheduleEntry.objects.filter(
        automatic_reminder_enabled=True,
        completed=False,
        automatic_reminder_sent_at__isnull=True,
        date__lte=local_today + timedelta(days=1),
    ).values_list('pk', flat=True)

    counts = {'sent': 0, 'failed': 0, 'skipped': 0}
    for entry_id in entry_ids.iterator():
        result = send_due_schedule_reminder(entry_id, now=now)
        counts[result] += 1
    return counts

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from .models import ScheduleEntry


logger = logging.getLogger(__name__)
SCHEDULE_TIME_ZONE = ZoneInfo('Africa/Nairobi')


def send_schedule_sms(phone, message):
    from services.sms_service import AfricasTalkingSMSService

    return AfricasTalkingSMSService().send_sms(phone, message)


def schedule_reminder_default_message(entry):
    date_text = f'{entry.date:%A}, {entry.date.day} {entry.date:%B} {entry.date.year}'
    time_text = entry.time.strftime('%I:%M %p').lstrip('0')
    return f'Reminder: You have {entry.title} booked for {date_text} at {time_text}.'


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

        message = entry.reminder_message.strip() or schedule_reminder_default_message(entry)
        try:
            result = send_schedule_sms(entry.phone, message)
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

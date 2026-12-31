import hashlib
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import ScheduleEntry
from .schedule_messages import render_schedule_message_template
from .schedule_reminders import send_schedule_sms


logger = logging.getLogger(__name__)
RATING_LINK_LIFETIME = timedelta(days=90)


def get_entry_for_rating_token(token):
    if not token or len(token) > 128:
        return None
    token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
    return ScheduleEntry.objects.filter(
        rating_request_token_hash=token_hash,
        rating_request_expires_at__gt=timezone.now(),
        completed=True,
    ).first()


def send_schedule_rating_invitation(entry):
    with transaction.atomic():
        entry = ScheduleEntry.objects.select_for_update().get(pk=entry.pk)
        if entry.rating_request_sent_at:
            return True
        if not entry.phone.strip():
            entry.rating_request_last_error = 'Add a customer phone number before requesting a rating.'
            entry.save(update_fields=['rating_request_last_error', 'updated_at'])
            return False

        token = secrets.token_urlsafe(32)
        entry.rating_request_token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
        entry.rating_request_expires_at = timezone.now() + RATING_LINK_LIFETIME
        entry.save(update_fields=[
            'rating_request_token_hash',
            'rating_request_expires_at',
            'updated_at',
        ])

        frontend_url = getattr(settings, 'WILDWASH_FRONTEND_URL', 'https://www.wildwash.co.ke').rstrip('/')
        rating_url = f'{frontend_url}/schedule/rating/{token}'
        additional_message = render_schedule_message_template(entry.rating_template, entry)
        message = (
            f'Order ID: {entry.order_code}. Thank you for choosing Wildwash for {entry.title}. '
            f'{additional_message + " " if additional_message else ""}'
            f'Please rate our service and share a comment, opinion, or complaint: {rating_url}'
        )
        try:
            result = send_schedule_sms(entry.phone, message, entry.order_code)
        except Exception as error:
            logger.exception('Unable to send rating invitation for schedule entry %s.', entry.pk)
            entry.rating_request_last_error = str(error)[:1000]
            entry.save(update_fields=['rating_request_last_error', 'updated_at'])
            return False

        if not result or result.get('status') != 'success':
            entry.rating_request_last_error = (
                result.get('message', 'No response from SMS service')
                if result
                else 'No response from SMS service'
            )[:1000]
            entry.save(update_fields=['rating_request_last_error', 'updated_at'])
            return False

        entry.rating_request_sent_at = timezone.now()
        entry.rating_request_last_error = ''
        entry.save(update_fields=[
            'rating_request_sent_at',
            'rating_request_last_error',
            'updated_at',
        ])
        return True

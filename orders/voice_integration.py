import re
from datetime import timedelta, timezone as datetime_timezone
from urllib.parse import quote, urlsplit

import requests
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from orders.models import IncomingCallSession, Order
from users.models import User


class VoiceProviderConfigurationError(Exception):
    pass


class VoiceProviderVerificationError(Exception):
    pass


def normalize_kenyan_phone_number(value):
    if not isinstance(value, str):
        return None

    phone = value.strip()
    if not phone or not re.fullmatch(r'[0-9+().\-\s]+', phone):
        return None
    if phone.count('+') > 1 or ('+' in phone and not phone.lstrip().startswith('+')):
        return None

    digits = re.sub(r'\D', '', phone)
    if digits.startswith('2540') and len(digits) == 13:
        digits = '254' + digits[4:]
    elif digits.startswith('254') and len(digits) == 12 and digits[3] in {'1', '7'}:
        pass
    elif len(digits) == 10 and digits.startswith(('01', '07')):
        digits = '254' + digits[1:]
    else:
        return None

    return {
        'e164': '+' + digits,
        'local': '0' + digits[3:],
        'digits': digits,
    }


def phone_number_variants(normalized_number):
    if not normalized_number:
        return set()
    return {
        normalized_number['e164'],
        normalized_number['local'],
        normalized_number['digits'],
    }


def parse_sautikit_call_start_time(value):
    if not isinstance(value, str):
        return None
    parsed = parse_datetime(value)
    if parsed is None and len(value) > 11 and value[10] == '+':
        parsed = parse_datetime(value[:10] + 'T' + value[11:])
    if parsed is not None and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, datetime_timezone.utc)
    return parsed


def verify_sautikit_call(session):
    if not settings.SAUTIKIT_API_TOKEN:
        raise VoiceProviderConfigurationError('Sautikit API token is not configured.')

    base_url = settings.SAUTIKIT_API_BASE_URL
    if urlsplit(base_url).scheme != 'https':
        raise VoiceProviderConfigurationError('Sautikit API base URL must use HTTPS.')

    response = requests.get(
        f'{base_url}/v1/calls/{quote(session.sautikit_session_id, safe="")}',
        headers={'Authorization': f'Bearer {settings.SAUTIKIT_API_TOKEN}'},
        timeout=(1.5, 2.0),
    )
    response.raise_for_status()
    try:
        call = response.json().get('call')
    except (AttributeError, ValueError) as error:
        raise VoiceProviderVerificationError('Sautikit returned an invalid call record.') from error
    if not isinstance(call, dict):
        raise VoiceProviderVerificationError('Sautikit returned no call record.')
    if call.get('session_id') != session.sautikit_session_id:
        raise VoiceProviderVerificationError('Sautikit session ID did not match.')
    if str(call.get('direction', '')).lower() != 'inbound':
        raise VoiceProviderVerificationError('Sautikit call is not inbound.')
    if 'ended_at' not in call or call.get('ended_at') is not None:
        raise VoiceProviderVerificationError('Sautikit call is no longer active.')
    if str(call.get('status', '')).lower() not in {'ringing', 'answered'}:
        raise VoiceProviderVerificationError('Sautikit call is no longer active.')

    caller = normalize_kenyan_phone_number(call.get('remote_e164'))
    event_caller = normalize_kenyan_phone_number(session.original_caller_number)
    called_numbers = {
        number['e164']
        for number in (
            normalize_kenyan_phone_number(session.called_number),
            normalize_kenyan_phone_number(session.client_dialed_number),
        )
        if number
    }
    local_number = normalize_kenyan_phone_number(call.get('local_e164'))
    configured_number = normalize_kenyan_phone_number(
        settings.SAUTIKIT_WILDWASH_NUMBER
    )
    if not caller or not event_caller or caller['e164'] != event_caller['e164']:
        raise VoiceProviderVerificationError('Caller number did not match the Sautikit event.')
    if not local_number or local_number['e164'] not in called_numbers:
        raise VoiceProviderVerificationError('Called number did not match the Sautikit event.')
    if not configured_number or local_number['e164'] != configured_number['e164']:
        raise VoiceProviderVerificationError('Sautikit call was not made to the Wild Wash number.')

    return caller, local_number


def build_incoming_customer_context(session):
    variants = phone_number_variants(
        normalize_kenyan_phone_number(session.caller_number_e164)
    )
    if not variants:
        session.customer_lookup_status = 'invalid'
        session.customer = None
        session.save(update_fields=[
            'customer_lookup_status', 'customer', 'updated_at',
        ])
        return {
            'success': True,
            'customer_found': False,
            'customer': None,
            'order_count': 0,
            'orders': [],
        }

    matching_orders = Order.objects.filter(
        Q(customer_phone__in=variants) | Q(user__phone__in=variants)
    ).select_related('user', 'service').prefetch_related('services').distinct()

    active_statuses = [
        value for value, _label in Order.STATUS_CHOICES
        if value not in {'delivered', 'cancelled'}
    ]
    active_orders = list(
        matching_orders.filter(status__in=active_statuses).order_by('-created_at')
    )
    recent_closed_orders = list(
        matching_orders.filter(
            status__in=['delivered', 'cancelled'],
            updated_at__gte=timezone.now() - timedelta(days=60),
        ).order_by('-updated_at')[:3]
    )
    orders = active_orders + recent_closed_orders

    customer = User.objects.filter(phone__in=variants).first()
    if customer is None:
        customer = next((order.user for order in orders if order.user_id), None)

    customer_name = ''
    if customer:
        customer_name = customer.get_full_name().strip()
    if not customer_name:
        customer_name = next(
            (order.customer_name.strip() for order in orders if order.customer_name),
            '',
        )

    order_context = []
    for order in orders:
        service_name = order.service.name if order.service_id else ''
        if not service_name:
            service_name = next(iter(order.services.all()), None)
            service_name = service_name.name if service_name else ''
        order_context.append({
            'reference': order.code,
            'service': service_name or None,
            'status': order.get_status_display(),
            'expected_completion': (
                order.estimated_delivery.isoformat()
                if order.estimated_delivery else None
            ),
        })

    session.customer = customer
    session.orders.set(orders)
    session.customer_lookup_status = 'complete' if (customer or orders) else 'not_found'
    session.save(update_fields=[
        'customer', 'customer_lookup_status', 'updated_at',
    ])

    return {
        'success': True,
        'customer_found': bool(customer or orders),
        'customer': {'name': customer_name or None} if customer or orders else None,
        'order_count': len(order_context),
        'orders': order_context,
    }

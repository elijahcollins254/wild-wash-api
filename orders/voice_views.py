import hashlib
import hmac
import json
import logging
from datetime import timedelta

import requests
from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.views import APIView

from orders.models import IncomingCallSession
from orders.voice_integration import (
    VoiceProviderConfigurationError,
    VoiceProviderVerificationError,
    build_incoming_customer_context,
    normalize_kenyan_phone_number,
    parse_sautikit_call_start_time,
    verify_sautikit_call,
)

logger = logging.getLogger(__name__)


def _log_voice_event(event, level=logging.INFO, **fields):
    logger.log(level, json.dumps({'event': event, **fields}, sort_keys=True))


def _call_log_reference(session_id):
    return hashlib.sha256(session_id.encode('utf-8')).hexdigest()[:12]


class VapiServicePrincipal:
    is_authenticated = True
    is_anonymous = False


class VapiServerSecretAuthentication(BaseAuthentication):
    def authenticate(self, request):
        secret = settings.VAPI_SERVER_SECRET
        if not secret:
            _log_voice_event(
                'vapi_authentication_unconfigured',
                logging.ERROR,
            )
            raise AuthenticationFailed('Vapi server authentication is not configured.')

        scheme, separator, supplied_secret = request.headers.get(
            'Authorization', ''
        ).partition(' ')
        if (
            not separator
            or scheme.lower() != 'bearer'
            or not hmac.compare_digest(supplied_secret, secret)
        ):
            _log_voice_event(
                'vapi_authentication_rejected',
                logging.WARNING,
            )
            raise AuthenticationFailed('Invalid server credentials.')
        _log_voice_event('vapi_authentication_succeeded')
        return VapiServicePrincipal(), None

    def authenticate_header(self, request):
        return 'Bearer'


class SautikitCallEventsView(APIView):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request, webhook_secret):
        expected_secret = settings.SAUTIKIT_WEBHOOK_SECRET
        if not expected_secret:
            return Response(
                {'detail': 'Sautikit webhook is not configured.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if not hmac.compare_digest(webhook_secret, expected_secret):
            return Response(
                {'detail': 'Not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not isinstance(request.data, dict):
            return Response(
                {'detail': 'Event payload must be a JSON object.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        event = request.data
        direction = event.get('direction')
        if not isinstance(direction, str) or not direction.strip():
            return Response(
                {'detail': 'direction is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if direction.strip().lower() == 'outbound':
            _log_voice_event(
                'sautikit_outbound_event_ignored',
                direction='outbound',
            )
            return Response({'accepted': True, 'ignored': True})
        if direction.strip().lower() != 'inbound':
            return Response(
                {'detail': 'Unsupported call direction.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        session_id = event.get('sessionId')
        if (
            not isinstance(session_id, str)
            or not session_id.strip()
            or len(session_id.strip()) > 100
        ):
            return Response(
                {'detail': 'A valid sessionId is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        session_id = session_id.strip()
        call_ref = _call_log_reference(session_id)

        original_caller = event.get('callerNumber')
        if not isinstance(original_caller, str):
            original_caller = ''
        normalized_caller = normalize_kenyan_phone_number(original_caller)
        _log_voice_event(
            'sautikit_inbound_event_received',
            call_ref=call_ref,
            caller_number_valid=bool(normalized_caller),
        )

        called_number = event.get('destinationNumber')
        if not isinstance(called_number, str):
            called_number = ''
        client_dialed_number = event.get('clientDialedNumber')
        if not isinstance(client_dialed_number, str):
            client_dialed_number = ''

        active_value = str(event.get('isActive', '')).strip().lower()
        is_active = True if active_value in {'1', 'true'} else (
            False if active_value in {'0', 'false'} else None
        )
        now = timezone.now()
        defaults = {
            'original_caller_number': original_caller[:40],
            'caller_number_e164': normalized_caller['e164'] if normalized_caller else '',
            'caller_number_local': normalized_caller['local'] if normalized_caller else '',
            'called_number': called_number[:40],
            'client_dialed_number': client_dialed_number[:40],
            'direction': 'inbound',
            'call_state': str(event.get('callSessionState', ''))[:40],
            'call_status': (
                'completed' if is_active is False
                else 'answered' if 'answer' in str(event.get('callSessionState', '')).lower()
                else 'ringing'
            ),
            'is_active': is_active,
            'call_started_at': parse_sautikit_call_start_time(event.get('callStartTime')),
            'customer_lookup_status': 'pending' if normalized_caller else 'invalid',
            'context_expires_at': now + timedelta(
                seconds=settings.WILDWASH_CALL_CONTEXT_TTL
            ),
        }

        try:
            session, created = IncomingCallSession.objects.get_or_create(
                sautikit_session_id=session_id,
                defaults=defaults,
            )
            if not created:
                session.call_state = defaults['call_state']
                session.call_status = defaults['call_status']
                session.is_active = defaults['is_active']
                if called_number:
                    session.called_number = called_number[:40]
                if client_dialed_number:
                    session.client_dialed_number = client_dialed_number[:40]
                session.save(update_fields=[
                    'call_state', 'call_status', 'is_active', 'called_number',
                    'client_dialed_number', 'updated_at',
                ])
        except DatabaseError as error:
            _log_voice_event(
                'sautikit_session_persist_failed',
                logging.ERROR,
                call_ref=call_ref,
                error_type=type(error).__name__,
            )
            return Response(
                {'detail': 'Unable to save Sautikit call event.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        _log_voice_event(
            'sautikit_session_persisted',
            call_ref=call_ref,
            duplicate=not created,
            lookup_status=session.customer_lookup_status,
        )
        return Response(
            {'accepted': True, 'duplicate': not created},
            status=status.HTTP_202_ACCEPTED,
        )


class VapiIncomingCustomerContextView(APIView):
    authentication_classes = [VapiServerSecretAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def _record_lookup_error(self, session_id):
        try:
            IncomingCallSession.objects.filter(
                sautikit_session_id=session_id
            ).update(
                customer_lookup_status='error',
                updated_at=timezone.now(),
            )
        except DatabaseError as error:
            _log_voice_event(
                'voice_lookup_error_status_persist_failed',
                logging.ERROR,
                call_ref=_call_log_reference(session_id),
                error_type=type(error).__name__,
            )

    def post(self, request):
        payload = request.data
        if not isinstance(payload, dict):
            return Response(
                {'detail': 'Request body must be a JSON object.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        session_id = payload.get('sautikit_session_id')
        if session_id is None or (
            isinstance(session_id, str) and not session_id.strip()
        ):
            _log_voice_event(
                'vapi_call_correlation_missing',
                logging.WARNING,
            )
            return Response({
                'success': True,
                'customer_found': False,
                'lookup_status': 'correlation_required',
                'customer': None,
                'order_count': 0,
                'orders': [],
                'next_step': 'ask_for_registered_phone_or_order_reference',
                'message': (
                    'This call could not be securely matched to a saved call '
                    'session. Ask the caller for their registered phone number '
                    'or order reference; do not guess or disclose account data.'
                ),
            })
        if (
            not isinstance(session_id, str)
            or len(session_id.strip()) > 100
        ):
            return Response(
                {'detail': 'A valid sautikit_session_id is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        session_id = session_id.strip()
        call_ref = _call_log_reference(session_id)
        _log_voice_event(
            'vapi_customer_context_request_authenticated',
            call_ref=call_ref,
        )
        vapi_call_id = payload.get('vapi_call_id')
        if vapi_call_id is not None and (
            not isinstance(vapi_call_id, str) or len(vapi_call_id) > 100
        ):
            return Response(
                {'detail': 'vapi_call_id must be a string no longer than 100 characters.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        session = IncomingCallSession.objects.filter(
            sautikit_session_id=session_id
        ).first()
        if session is None:
            _log_voice_event(
                'vapi_call_session_not_found',
                logging.WARNING,
                call_ref=call_ref,
            )
            return Response(
                {
                    'error': 'call_session_not_found',
                    'detail': 'Incoming call context not found.',
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        _log_voice_event(
            'vapi_call_session_matched',
            call_ref=call_ref,
            call_status=session.call_status,
        )
        if session.context_expires_at <= timezone.now():
            _log_voice_event(
                'vapi_call_context_expired',
                logging.WARNING,
                call_ref=call_ref,
            )
            return Response(
                {
                    'error': 'call_context_expired',
                    'detail': 'Incoming call context has expired.',
                },
                status=status.HTTP_410_GONE,
            )
        if session.is_active is False:
            _log_voice_event(
                'vapi_call_no_longer_active',
                logging.WARNING,
                call_ref=call_ref,
            )
            return Response(
                {
                    'error': 'call_no_longer_active',
                    'detail': 'Incoming call is no longer active.',
                },
                status=status.HTTP_410_GONE,
            )
        if not normalize_kenyan_phone_number(session.caller_number_e164):
            session.customer_lookup_status = 'invalid'
            session.save(update_fields=['customer_lookup_status', 'updated_at'])
            _log_voice_event(
                'vapi_caller_number_invalid',
                logging.WARNING,
                call_ref=call_ref,
            )
            return Response(
                {
                    'success': False,
                    'customer_found': False,
                    'lookup_status': 'invalid_caller_number',
                    'customer': None,
                    'order_count': 0,
                    'orders': [],
                },
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        try:
            caller, local_number = verify_sautikit_call(session)
        except VoiceProviderConfigurationError as error:
            _log_voice_event(
                'sautikit_verification_unconfigured',
                logging.ERROR,
                call_ref=call_ref,
                error_type=type(error).__name__,
            )
            self._record_lookup_error(session_id)
            return Response(
                {'detail': 'Voice context verification is not configured.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except requests.RequestException as error:
            _log_voice_event(
                'sautikit_verification_failed',
                logging.ERROR,
                call_ref=call_ref,
                error_type=type(error).__name__,
            )
            self._record_lookup_error(session_id)
            return Response(
                {
                    'success': False,
                    'lookup_status': 'provider_unavailable',
                    'detail': 'Call verification is temporarily unavailable.',
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except VoiceProviderVerificationError as error:
            _log_voice_event(
                'sautikit_call_verification_mismatch',
                logging.WARNING,
                call_ref=call_ref,
                error_type=type(error).__name__,
            )
            return Response(
                {'detail': 'Call could not be verified.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            with transaction.atomic():
                session = IncomingCallSession.objects.select_for_update().get(
                    pk=session.pk
                )
                if session.context_expires_at <= timezone.now() or session.is_active is False:
                    _log_voice_event(
                        'vapi_call_context_expired_during_lookup',
                        logging.WARNING,
                        call_ref=call_ref,
                    )
                    return Response(
                        {
                            'error': 'call_context_expired',
                            'detail': 'Incoming call context has expired.',
                        },
                        status=status.HTTP_410_GONE,
                    )
                session.caller_number_e164 = caller['e164']
                session.caller_number_local = caller['local']
                session.provider_verified_at = timezone.now()
                session.call_status = 'active'
                if vapi_call_id:
                    session.vapi_call_id = vapi_call_id.strip()
                session.save(update_fields=[
                    'caller_number_e164', 'caller_number_local',
                    'provider_verified_at', 'call_status', 'vapi_call_id',
                    'updated_at',
                ])
                context = build_incoming_customer_context(session)
        except DatabaseError as error:
            _log_voice_event(
                'voice_customer_lookup_failed',
                logging.ERROR,
                call_ref=call_ref,
                error_type=type(error).__name__,
            )
            self._record_lookup_error(session_id)
            return Response(
                {
                    'success': False,
                    'lookup_status': 'lookup_unavailable',
                    'detail': 'Customer lookup is temporarily unavailable.',
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        context['lookup_status'] = session.customer_lookup_status
        context['correlation_id'] = str(session.correlation_id) if session.correlation_id else None
        _log_voice_event(
            'voice_customer_lookup_completed',
            call_ref=call_ref,
            customer_found=context['customer_found'],
            lookup_status=context['lookup_status'],
            order_count=context['order_count'],
        )
        return Response(context)

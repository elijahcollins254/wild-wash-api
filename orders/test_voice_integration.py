from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import requests
from django.core.management import call_command
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from orders.models import IncomingCallSession, Order
from orders.voice_integration import (
    VoiceProviderVerificationError,
    normalize_kenyan_phone_number,
    verify_sautikit_call,
)
from users.models import User


class KenyanPhoneNormalizationTests(TestCase):
    def test_supported_formats_normalize_to_e164_and_local(self):
        for value in (
            '0718693484',
            '+254718693484',
            '254718693484',
            '01 1234 5678',
            '+254112345678',
            '2540718693484',
        ):
            with self.subTest(value=value):
                normalized = normalize_kenyan_phone_number(value)
                self.assertEqual(normalized['e164'], '+254718693484' if '718' in value else '+254112345678')
                self.assertEqual(normalized['local'], '0718693484' if '718' in value else '0112345678')

    def test_rejects_withheld_invalid_and_non_kenyan_numbers(self):
        for value in ('', 'Private', '1234567890', '+14155550123', '+2547abc'):
            with self.subTest(value=value):
                self.assertIsNone(normalize_kenyan_phone_number(value))


@override_settings(
    SAUTIKIT_WEBHOOK_SECRET='test-sautikit-secret',
    VAPI_SERVER_SECRET='test-vapi-secret',
    WILDWASH_CALL_CONTEXT_TTL=900,
    SAUTIKIT_API_TOKEN='test-sautikit-token',
)
class SautikitEventEndpointTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse(
            'sautikit-call-events',
            kwargs={'webhook_secret': 'test-sautikit-secret'},
        )
        self.event = {
            'callSessionState': 'Ringing',
            'direction': 'Inbound',
            'sessionId': f'HD_{uuid4().hex}',
            'callerNumber': '+254718693484',
            'clientDialedNumber': '+254709094711',
            'destinationNumber': '+254709094711',
            'callStartTime': '2026-06-27+10:00:00',
            'isActive': '1',
        }

    def test_persists_inbound_call_with_normalized_phone(self):
        with self.assertLogs('orders.voice_views', level='INFO') as logs:
            response = self.client.post(self.url, self.event, format='json')

        self.assertEqual(response.status_code, 202)
        log_output = '\n'.join(logs.output)
        self.assertIn('sautikit_inbound_event_received', log_output)
        self.assertIn('sautikit_session_persisted', log_output)
        self.assertNotIn(self.event['callerNumber'], log_output)
        call = IncomingCallSession.objects.get(
            sautikit_session_id=self.event['sessionId']
        )
        self.assertEqual(call.caller_number_e164, '+254718693484')
        self.assertEqual(call.caller_number_local, '0718693484')
        self.assertEqual(call.client_dialed_number, '+254709094711')
        self.assertEqual(call.customer_lookup_status, 'pending')
        self.assertIsNotNone(call.call_started_at)

    def test_persist_failure_does_not_return_accepted(self):
        with patch(
            'orders.voice_views.IncomingCallSession.objects.get_or_create',
            side_effect=DatabaseError('database unavailable'),
        ):
            response = self.client.post(self.url, self.event, format='json')

        self.assertEqual(response.status_code, 503)

    def test_duplicate_event_is_idempotent(self):
        first = self.client.post(self.url, self.event, format='json')
        second = self.client.post(self.url, self.event, format='json')

        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.data['duplicate'], True)
        self.assertEqual(
            IncomingCallSession.objects.filter(
                sautikit_session_id=self.event['sessionId']
            ).count(),
            1,
        )

    def test_outbound_event_is_ignored(self):
        self.event['direction'] = 'Outbound'

        response = self.client.post(self.url, self.event, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['ignored'])
        self.assertFalse(
            IncomingCallSession.objects.filter(
                sautikit_session_id=self.event['sessionId']
            ).exists()
        )

    def test_invalid_payload_and_unknown_direction_are_rejected(self):
        missing_session = dict(self.event)
        missing_session.pop('sessionId')
        response = self.client.post(self.url, missing_session, format='json')
        self.assertEqual(response.status_code, 400)

        invalid_direction = dict(self.event, direction='Unknown')
        response = self.client.post(self.url, invalid_direction, format='json')
        self.assertEqual(response.status_code, 400)

    def test_missing_caller_id_is_recorded_without_customer_data(self):
        self.event['callerNumber'] = 'Private'

        response = self.client.post(self.url, self.event, format='json')

        self.assertEqual(response.status_code, 202)
        call = IncomingCallSession.objects.get(
            sautikit_session_id=self.event['sessionId']
        )
        self.assertEqual(call.caller_number_e164, '')
        self.assertEqual(call.customer_lookup_status, 'invalid')

    def test_webhook_secret_is_required(self):
        wrong_url = reverse(
            'sautikit-call-events',
            kwargs={'webhook_secret': 'wrong-secret'},
        )

        response = self.client.post(wrong_url, self.event, format='json')

        self.assertEqual(response.status_code, 404)

    def test_expired_call_session_cleanup_removes_only_expired_records(self):
        expired = self.client.post(self.url, self.event, format='json')
        self.assertEqual(expired.status_code, 202)
        expired_call = IncomingCallSession.objects.get(
            sautikit_session_id=self.event['sessionId']
        )
        expired_call.context_expires_at = timezone.now() - timedelta(seconds=1)
        expired_call.save(update_fields=['context_expires_at'])

        self.event['sessionId'] = f'HD_{uuid4().hex}'
        current = self.client.post(self.url, self.event, format='json')
        self.assertEqual(current.status_code, 202)

        call_command('purge_expired_call_sessions')

        self.assertFalse(
            IncomingCallSession.objects.filter(
                sautikit_session_id=expired_call.sautikit_session_id
            ).exists()
        )
        self.assertTrue(
            IncomingCallSession.objects.filter(
                sautikit_session_id=self.event['sessionId']
            ).exists()
        )


@override_settings(
    SAUTIKIT_WEBHOOK_SECRET='test-sautikit-secret',
    VAPI_SERVER_SECRET='test-vapi-secret',
    WILDWASH_CALL_CONTEXT_TTL=900,
    SAUTIKIT_API_TOKEN='test-sautikit-token',
)
class VapiIncomingCustomerContextTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse('vapi-incoming-customer-context')
        self.client.credentials(HTTP_AUTHORIZATION='Bearer test-vapi-secret')
        self.webhook_url = reverse(
            'sautikit-call-events',
            kwargs={'webhook_secret': 'test-sautikit-secret'},
        )

    def create_session(self, phone_number='+254718693484'):
        session_id = f'HD_{uuid4().hex}'
        response = self.client.post(
            self.webhook_url,
            {
                'sessionId': session_id,
                'direction': 'Inbound',
                'callerNumber': phone_number,
                'clientDialedNumber': '+254709094711',
                'destinationNumber': '+254709094711',
                'callSessionState': 'Ringing',
                'isActive': '1',
            },
            format='json',
        )
        self.assertEqual(response.status_code, 202)
        return IncomingCallSession.objects.get(sautikit_session_id=session_id)

    def create_customer(self, phone_number, username=None):
        with patch('django.db.transaction.on_commit'):
            return User.objects.create_user(
                username=username or f'voice_{uuid4().hex}',
                password='testpass123',
                first_name='Caller',
                last_name='Customer',
                phone=phone_number,
            )

    def create_order(self, customer, code=None, status='in_progress'):
        return Order.objects.create(
            code=code or '',
            user=customer,
            status=status,
            pickup_address='Private address',
            dropoff_address='Private address',
        )

    def verification_result(self, session):
        return (
            normalize_kenyan_phone_number(session.caller_number_e164),
            normalize_kenyan_phone_number(session.called_number),
        )

    def test_requires_vapi_server_authentication(self):
        self.client.credentials()

        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 401)

    def test_unknown_session_has_structured_not_found_response(self):
        response = self.client.post(
            self.url,
            {'sautikit_session_id': 'HD_not_saved'},
            format='json',
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data['error'], 'call_session_not_found')

    def test_missing_session_id_returns_safe_correlation_fallback(self):
        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['customer_found'])
        self.assertEqual(response.data['lookup_status'], 'correlation_required')
        self.assertEqual(
            response.data['next_step'],
            'ask_for_registered_phone_or_order_reference',
        )
        self.assertEqual(response.data['orders'], [])

    def test_expired_call_context_is_rejected(self):
        session = self.create_session()
        session.context_expires_at = timezone.now() - timedelta(seconds=1)
        session.save(update_fields=['context_expires_at'])

        with patch('orders.voice_views.verify_sautikit_call') as verify:
            response = self.client.post(
                self.url,
                {'sautikit_session_id': session.sautikit_session_id},
                format='json',
            )

        self.assertEqual(response.status_code, 410)
        verify.assert_not_called()

    def test_verified_lookup_returns_multiple_active_and_recent_orders(self):
        customer = self.create_customer('+254718693484')
        first_order = self.create_order(customer)
        second_order = self.create_order(customer, status='washed')
        delivered_order = self.create_order(customer, status='delivered')
        session = self.create_session()

        with patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=self.verification_result,
        ):
            response = self.client.post(
                self.url,
                {
                    'sautikit_session_id': session.sautikit_session_id,
                    'vapi_call_id': 'vapi-call-1',
                },
                format='json',
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['customer_found'])
        self.assertEqual(response.data['customer']['name'], 'Caller Customer')
        self.assertEqual(response.data['order_count'], 3)
        self.assertEqual(
            {order['reference'] for order in response.data['orders']},
            {first_order.code, second_order.code, delivered_order.code},
        )
        self.assertIn('Delivered', {
            order['status'] for order in response.data['orders']
        })
        self.assertNotIn('Private address', str(response.data))
        session.refresh_from_db()
        self.assertEqual(session.customer_lookup_status, 'complete')
        self.assertEqual(session.vapi_call_id, 'vapi-call-1')

    def test_unknown_customer_is_not_misreported_as_lookup_failure(self):
        session = self.create_session('+254711222333')

        with patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=self.verification_result,
        ):
            response = self.client.post(
                self.url,
                {'sautikit_session_id': session.sautikit_session_id},
                format='json',
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['success'])
        self.assertFalse(response.data['customer_found'])
        self.assertEqual(response.data['lookup_status'], 'not_found')
        self.assertEqual(response.data['orders'], [])

    def test_withheld_caller_id_does_not_trigger_customer_lookup(self):
        session = self.create_session('Private')

        with patch('orders.voice_views.verify_sautikit_call') as verify:
            response = self.client.post(
                self.url,
                {'sautikit_session_id': session.sautikit_session_id},
                format='json',
            )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.data['lookup_status'], 'invalid_caller_number')
        verify.assert_not_called()

    def test_simultaneous_sessions_never_share_customer_orders(self):
        first_customer = self.create_customer('+254718693484')
        second_customer = self.create_customer('+254711222333')
        first_order = self.create_order(first_customer)
        second_order = self.create_order(second_customer)
        first_session = self.create_session('+254718693484')
        second_session = self.create_session('+254711222333')

        with patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=self.verification_result,
        ):
            first_response = self.client.post(
                self.url,
                {'sautikit_session_id': first_session.sautikit_session_id},
                format='json',
            )
            second_response = self.client.post(
                self.url,
                {'sautikit_session_id': second_session.sautikit_session_id},
                format='json',
            )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(
            [order['reference'] for order in first_response.data['orders']],
            [first_order.code],
        )
        self.assertEqual(
            [order['reference'] for order in second_response.data['orders']],
            [second_order.code],
        )

    def test_provider_outage_is_not_returned_as_customer_not_found(self):
        session = self.create_session()

        with patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=requests.Timeout('provider timeout'),
        ):
            response = self.client.post(
                self.url,
                {'sautikit_session_id': session.sautikit_session_id},
                format='json',
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data['lookup_status'], 'provider_unavailable')
        session.refresh_from_db()
        self.assertEqual(session.customer_lookup_status, 'error')

    def test_failed_database_lookup_is_not_returned_as_customer_not_found(self):
        session = self.create_session()

        with patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=self.verification_result,
        ):
            with patch(
                'orders.voice_integration.Order.objects.filter',
                side_effect=DatabaseError('database unavailable'),
            ):
                response = self.client.post(
                    self.url,
                    {'sautikit_session_id': session.sautikit_session_id},
                    format='json',
                )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data['lookup_status'], 'lookup_unavailable')
        session.refresh_from_db()
        self.assertEqual(session.customer_lookup_status, 'error')

    def test_call_verification_mismatch_is_rejected(self):
        session = self.create_session()

        with patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=VoiceProviderVerificationError('caller mismatch'),
        ):
            response = self.client.post(
                self.url,
                {'sautikit_session_id': session.sautikit_session_id},
                format='json',
            )

        self.assertEqual(response.status_code, 403)


@override_settings(
    SAUTIKIT_API_BASE_URL='https://api.sautikit.com',
    SAUTIKIT_API_TOKEN='test-token',
)
class SautikitVerificationTests(TestCase):
    def test_verifies_provider_call_and_matches_both_numbers(self):
        session = IncomingCallSession(
            sautikit_session_id='HD_provider_verify',
            original_caller_number='+254718693484',
            called_number='+254709094711',
            client_dialed_number='+254709094711',
            context_expires_at=timezone.now() + timedelta(minutes=5),
        )
        response = Mock()
        response.json.return_value = {
            'call': {
                'session_id': 'HD_provider_verify',
                'direction': 'inbound',
                'remote_e164': '+254718693484',
                'local_e164': '+254709094711',
                'status': 'answered',
                'ended_at': None,
            },
        }

        with patch('orders.voice_integration.requests.get', return_value=response) as get:
            caller, local_number = verify_sautikit_call(session)

        self.assertEqual(caller['e164'], '+254718693484')
        self.assertEqual(local_number['e164'], '+254709094711')
        get.assert_called_once()
        self.assertEqual(
            get.call_args.kwargs['headers']['Authorization'],
            'Bearer test-token',
        )

    def test_rejects_provider_record_with_another_caller(self):
        session = IncomingCallSession(
            sautikit_session_id='HD_provider_mismatch',
            original_caller_number='+254718693484',
            called_number='+254709094711',
            client_dialed_number='+254709094711',
            context_expires_at=timezone.now() + timedelta(minutes=5),
        )
        response = Mock()
        response.json.return_value = {
            'call': {
                'session_id': 'HD_provider_mismatch',
                'direction': 'inbound',
                'remote_e164': '+254711222333',
                'local_e164': '+254709094711',
                'status': 'answered',
                'ended_at': None,
            },
        }

        with patch('orders.voice_integration.requests.get', return_value=response):
            with self.assertRaises(VoiceProviderVerificationError):
                verify_sautikit_call(session)

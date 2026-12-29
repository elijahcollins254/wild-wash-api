from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.management import call_command
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from orders.active_call_context import context_cache_key, remove_active_context, store_active_context
from orders.models import IncomingCallSession, Order
from orders.voice_integration import (
    SautikitCallEndedError,
    SautikitCallVerificationError,
    SautikitVerificationUnavailable,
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
    SAUTIKIT_API_BASE_URL='https://api.sautikit.com',
    SAUTIKIT_API_TOKEN='test-sautikit-api-token',
    SAUTIKIT_WILDWASH_NUMBER='+254709094711',
)
class SautikitCallVerificationTests(TestCase):
    def setUp(self):
        self.session = SimpleNamespace(
            sautikit_session_id='HD_provider_verify',
            caller_number_e164='+254718693484',
            called_number='+254709094711',
            client_dialed_number='+254709094711',
        )
        self.call_response = Mock(status_code=200)
        self.call_response.json.return_value = {
            'call': {
                'session_id': self.session.sautikit_session_id,
                'direction': 'inbound',
                'status': 'ringing',
                'remote_e164': '+254718693484',
                'local_e164': '+254709094711',
                'ended_at': None,
            },
        }

    def test_verifies_provider_call_identity_and_numbers(self):
        with patch(
            'orders.voice_integration.requests.get',
            return_value=self.call_response,
        ) as get_call:
            caller, destination = verify_sautikit_call(self.session)

        self.assertEqual(caller['e164'], '+254718693484')
        self.assertEqual(destination['e164'], '+254709094711')
        self.assertEqual(
            get_call.call_args.args[0],
            'https://api.sautikit.com/v1/calls/HD_provider_verify',
        )
        self.assertEqual(
            get_call.call_args.kwargs['headers']['Authorization'],
            'Bearer test-sautikit-api-token',
        )
        self.assertEqual(get_call.call_args.kwargs['timeout'], (2, 4))

    def test_rejects_mismatched_caller_and_detects_ended_call(self):
        self.call_response.json.return_value['call']['remote_e164'] = (
            '+254711222333'
        )
        with patch(
            'orders.voice_integration.requests.get',
            return_value=self.call_response,
        ):
            with self.assertRaises(SautikitCallVerificationError):
                verify_sautikit_call(self.session)

        self.call_response.json.return_value['call'].update(
            remote_e164='+254718693484',
            status='completed',
            ended_at='2026-06-27T10:01:00Z',
        )
        with patch(
            'orders.voice_integration.requests.get',
            return_value=self.call_response,
        ):
            with self.assertRaises(SautikitCallEndedError):
                verify_sautikit_call(self.session)


@override_settings(VOICE_CONTEXT_REDIS_URL='redis://localhost:6379/0')
class ActiveCallContextStoreTests(TestCase):
    def test_redis_context_uses_session_key_and_remaining_ttl(self):
        session = IncomingCallSession(
            sautikit_session_id='HD_context_ttl',
            is_active=True,
            context_expires_at=timezone.now() + timedelta(minutes=5),
        )
        client = Mock()

        with patch(
            'orders.active_call_context.get_redis_client',
            return_value=client,
        ):
            stored = store_active_context(
                session,
                {'lookup_status': 'pending'},
            )

        self.assertTrue(stored)
        pipeline = client.pipeline.return_value
        self.assertEqual(pipeline.set.call_args.args[0], context_cache_key(
            'HD_context_ttl'
        ))
        self.assertGreater(pipeline.set.call_args.kwargs['ex'], 0)
        self.assertLessEqual(pipeline.set.call_args.kwargs['ex'], 300)
        pipeline.zadd.assert_called_once()

    def test_call_cleanup_deletes_context_and_active_index_member(self):
        client = Mock()

        with patch(
            'orders.active_call_context.get_redis_client',
            return_value=client,
        ):
            remove_active_context('HD_context_end')

        pipeline = client.pipeline.return_value
        pipeline.delete.assert_called_once_with(
            context_cache_key('HD_context_end')
        )
        pipeline.zrem.assert_called_once()


@override_settings(
    SAUTIKIT_WEBHOOK_SECRET='test-sautikit-secret',
    VAPI_SERVER_SECRET='test-vapi-secret',
    WILDWASH_CALL_CONTEXT_TTL=900,
    VOICE_CONTEXT_REDIS_URL='',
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
        self.assertEqual(call.customer_lookup_status, 'not_found')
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
        call = IncomingCallSession.objects.get(
            sautikit_session_id=self.event['sessionId']
        )
        self.assertEqual(call.customer_lookup_status, 'not_found')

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

    def test_end_event_marks_history_and_removes_temporary_context(self):
        started = self.client.post(self.url, self.event, format='json')
        self.assertEqual(started.status_code, 202)
        call = IncomingCallSession.objects.get(
            sautikit_session_id=self.event['sessionId']
        )

        with patch('orders.voice_views.remove_active_context') as remove_context:
            ended_event = dict(
                self.event,
                callSessionState='Completed',
                isActive='0',
                status='Success',
            )
            response = self.client.post(self.url, ended_event, format='json')

        self.assertEqual(response.status_code, 202)
        call.refresh_from_db()
        self.assertFalse(call.is_active)
        self.assertEqual(call.call_status, 'completed')
        self.assertIsNotNone(call.call_ended_at)
        remove_context.assert_called_once_with(call.sautikit_session_id)

    def test_older_active_duplicate_does_not_reactivate_ended_call(self):
        self.client.post(self.url, self.event, format='json')
        ended_event = dict(
            self.event,
            callSessionState='Completed',
            isActive='0',
        )
        self.client.post(self.url, ended_event, format='json')
        call = IncomingCallSession.objects.get(
            sautikit_session_id=self.event['sessionId']
        )
        ended_at = call.call_ended_at

        response = self.client.post(self.url, self.event, format='json')

        self.assertEqual(response.status_code, 202)
        call.refresh_from_db()
        self.assertFalse(call.is_active)
        self.assertEqual(call.call_status, 'completed')
        self.assertEqual(call.call_ended_at, ended_at)

    def test_duplicate_active_event_preserves_completed_lookup(self):
        with patch('django.db.transaction.on_commit'):
            customer = User.objects.create_user(
                username=f'voice_{uuid4().hex}',
                password='testpass123',
                first_name='Caller',
                last_name='Customer',
                phone='+254718693484',
            )
        order = Order.objects.create(
            code=f'WW-{uuid4().hex[:8]}',
            user=customer,
            status='in_progress',
            pickup_address='Private address',
            dropoff_address='Private address',
        )

        self.client.post(self.url, self.event, format='json')
        duplicate = self.client.post(self.url, self.event, format='json')

        call = IncomingCallSession.objects.get(
            sautikit_session_id=self.event['sessionId']
        )
        self.assertTrue(duplicate.data['duplicate'])
        self.assertEqual(call.customer_lookup_status, 'complete')
        self.assertEqual(list(call.orders.values_list('pk', flat=True)), [order.pk])

    def test_older_ringing_event_does_not_regress_answered_state(self):
        self.client.post(self.url, self.event, format='json')
        answered_event = dict(
            self.event,
            callSessionState='Answered',
        )
        self.client.post(self.url, answered_event, format='json')

        self.client.post(self.url, self.event, format='json')
        call = IncomingCallSession.objects.get(
            sautikit_session_id=self.event['sessionId']
        )

        self.assertEqual(call.call_state, 'Answered')
        self.assertEqual(call.call_status, 'active')

    def test_webhook_secret_is_required(self):
        wrong_url = reverse(
            'sautikit-call-events',
            kwargs={'webhook_secret': 'wrong-secret'},
        )

        response = self.client.post(wrong_url, self.event, format='json')

        self.assertEqual(response.status_code, 404)

    def test_expired_context_cleanup_preserves_call_history(self):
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

        expired_call.refresh_from_db()
        self.assertTrue(
            IncomingCallSession.objects.filter(
                sautikit_session_id=expired_call.sautikit_session_id
            ).exists()
        )
        self.assertFalse(expired_call.is_active)
        self.assertEqual(expired_call.call_status, 'expired')
        self.assertIsNone(expired_call.call_ended_at)
        self.assertTrue(
            IncomingCallSession.objects.filter(
                sautikit_session_id=self.event['sessionId']
            ).exists()
        )


@override_settings(
    SAUTIKIT_API_BASE_URL='https://api.sautikit.com',
    SAUTIKIT_API_TOKEN='test-sautikit-api-token',
    SAUTIKIT_WEBHOOK_SECRET='test-sautikit-secret',
    SAUTIKIT_WILDWASH_NUMBER='+254709094711',
    VAPI_SERVER_SECRET='test-vapi-secret',
    WILDWASH_CALL_CONTEXT_TTL=900,
    VOICE_CONTEXT_REDIS_URL='',
)
class VapiIncomingCustomerContextTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse('vapi-incoming-customer-context')
        self.client.credentials(HTTP_AUTHORIZATION='Bearer test-vapi-secret')
        verification = patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=self.verification_result,
        )
        verification.start()
        self.addCleanup(verification.stop)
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
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_get_is_not_an_unauthenticated_context_endpoint(self):
        self.client.credentials()

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_no_active_calls_returns_404(self):
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data['error'], 'no_active_call')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_expired_call_context_is_rejected(self):
        session = self.create_session()
        session.context_expires_at = timezone.now() - timedelta(seconds=1)
        session.save(update_fields=['context_expires_at'])

        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data['error'], 'no_active_call')
        session.refresh_from_db()
        self.assertTrue(
            IncomingCallSession.objects.filter(pk=session.pk).exists()
        )
        self.assertFalse(session.is_active)
        self.assertEqual(session.call_status, 'expired')

    def test_vapi_retrieves_registered_customer_orders_without_call_id(self):
        customer = self.create_customer('+254718693484')
        first_order = self.create_order(customer)
        second_order = self.create_order(customer, status='washed')
        delivered_order = self.create_order(customer, status='delivered')
        session = self.create_session()

        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['customer_found'])
        self.assertEqual(response.data['customer_name'], 'Caller Customer')
        self.assertEqual(
            response.data['registered_phone_number'],
            '+254718693484',
        )
        self.assertEqual(response.data['registration_status'], 'registered')
        self.assertEqual(response.data['order_count'], 3)
        self.assertEqual(
            {order['order_reference'] for order in response.data['orders']},
            {first_order.code, second_order.code, delivered_order.code},
        )
        self.assertIn('Delivered', {
            order['status'] for order in response.data['orders']
        })
        self.assertNotIn('Private address', str(response.data))
        self.assertEqual(
            response.data['call_reference'],
            session.sautikit_session_id,
        )
        self.assertEqual(response['Cache-Control'], 'no-store')
        session.refresh_from_db()
        self.assertEqual(session.customer_lookup_status, 'complete')

    def test_not_found_lookup_recovers_order_for_phone_matched_non_customer_role(self):
        session = self.create_session()
        self.assertEqual(session.customer_lookup_status, 'not_found')
        with patch('django.db.transaction.on_commit'):
            customer = User.objects.create_user(
                username=f'voice_staff_{uuid4().hex}',
                password='testpass123',
                first_name='Elijah',
                last_name='Kibagendi',
                phone='+254718693484',
                role='staff',
            )
        order = self.create_order(customer, status='requested')

        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['customer_found'])
        self.assertEqual(response.data['customer_name'], 'Elijah Kibagendi')
        self.assertEqual(response.data['registration_status'], 'registered')
        self.assertEqual(response.data['order_count'], 1)
        self.assertEqual(
            response.data['orders'][0]['order_reference'],
            order.code,
        )
        self.assertEqual(response.data['orders'][0]['status'], 'Order Requested')
        session.refresh_from_db()
        self.assertEqual(session.customer_lookup_status, 'complete')

    def test_unknown_customer_is_not_invented(self):
        self.create_session('+254711222333')
        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['customer_found'])
        self.assertEqual(response.data['registration_status'], 'not_registered')
        self.assertIsNone(response.data['customer_name'])
        self.assertIsNone(response.data['registered_phone_number'])
        self.assertEqual(response.data['orders'], [])

    def test_pending_lookup_returns_no_customer_or_orders(self):
        IncomingCallSession.objects.create(
            sautikit_session_id=f'HD_{uuid4().hex}',
            original_caller_number='+254718693484',
            caller_number_e164='+254718693484',
            caller_number_local='0718693484',
            direction='inbound',
            call_state='Ringing',
            call_status='ringing',
            is_active=True,
            customer_lookup_status='pending',
            context_expires_at=timezone.now() + timedelta(minutes=5),
        )

        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['registration_status'], 'pending')
        self.assertFalse(response.data['customer_found'])
        self.assertIsNone(response.data['customer_name'])
        self.assertEqual(response.data['orders'], [])

    def test_withheld_caller_number_does_not_identify_customer(self):
        self.create_session('Private')
        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data['registration_status'],
            'caller_number_unavailable',
        )
        self.assertFalse(response.data['customer_found'])
        self.assertEqual(response.data['orders'], [])

    def test_simultaneous_sessions_return_409_without_customer_data(self):
        first_customer = self.create_customer('+254718693484')
        second_customer = self.create_customer('+254711222333')
        self.create_order(first_customer)
        self.create_order(second_customer)
        first_session = self.create_session('+254718693484')
        second_session = self.create_session('+254711222333')

        response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['error'], 'ambiguous_active_calls')
        self.assertNotIn('orders', response.data)
        self.assertNotIn('customer_name', response.data)
        self.assertTrue(first_session.is_active)
        self.assertTrue(second_session.is_active)

    def test_provider_verification_failure_never_returns_customer_context(self):
        customer = self.create_customer('+254718693484')
        self.create_order(customer)
        self.create_session()

        with patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=SautikitCallVerificationError('call mismatch'),
        ):
            response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error'], 'call_verification_failed')
        self.assertNotIn('orders', response.data)
        self.assertNotIn('customer_name', response.data)

    def test_provider_unavailable_fails_closed(self):
        self.create_session()

        with patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=SautikitVerificationUnavailable('provider unavailable'),
        ):
            response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.data['error'],
            'call_verification_unavailable',
        )

    def test_provider_ended_call_is_removed_from_active_context(self):
        session = self.create_session()

        with patch(
            'orders.voice_views.verify_sautikit_call',
            side_effect=SautikitCallEndedError('call ended'),
        ):
            response = self.client.post(self.url, {}, format='json')

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data['error'], 'no_active_call')
        session.refresh_from_db()
        self.assertFalse(session.is_active)
        self.assertEqual(session.call_status, 'completed')
        self.assertIsNotNone(session.call_ended_at)

    def test_failed_customer_lookup_is_not_reported_as_not_registered(self):
        with patch(
            'orders.voice_integration.User.objects.filter',
            side_effect=DatabaseError('database unavailable'),
        ):
            event_response = self.client.post(
                self.webhook_url,
                {
                    'sessionId': f'HD_{uuid4().hex}',
                    'direction': 'Inbound',
                    'callerNumber': '+254718693484',
                    'clientDialedNumber': '+254709094711',
                    'destinationNumber': '+254709094711',
                    'callSessionState': 'Ringing',
                    'isActive': '1',
                },
                format='json',
            )

        self.assertEqual(event_response.status_code, 202)
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['registration_status'], 'lookup_failed')
        self.assertEqual(response.data['lookup_status'], 'failed')
        self.assertFalse(response.data['customer_found'])

    def test_submitted_session_id_cannot_select_another_call(self):
        customer = self.create_customer('+254718693484')
        self.create_order(customer)
        session = self.create_session()

        response = self.client.post(
            self.url,
            {'sautikit_session_id': 'HD_unrelated'},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data['call_reference'],
            session.sautikit_session_id,
        )

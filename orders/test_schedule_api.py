import hashlib
from datetime import datetime, timedelta
from uuid import uuid4
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.utils import timezone
from django.test import override_settings
from rest_framework.test import APITestCase

from .models import ScheduleEntry, ScheduleEntryRating, ScheduleMessageTemplate, ScheduleSource, ScheduleTeam
from .schedule_reminders import (
    issue_location_request_link,
    process_due_schedule_reminders,
    send_due_schedule_reminder,
)
from services.models import Service, ServiceCategory


User = get_user_model()


class ScheduleEntryApiTests(APITestCase):
    def setUp(self):
        suffix = uuid4().hex
        with patch('users.signals.transaction.on_commit'):
            self.admin = User.objects.create_user(
                username=f'schedule_admin_{suffix}',
                password='testpass123',
                role='admin',
                is_staff=True,
            )
            self.staff = User.objects.create_user(
                username=f'schedule_staff_{suffix}',
                password='testpass123',
                role='staff',
                is_staff=True,
            )
            self.customer = User.objects.create_user(
                username=f'schedule_customer_{suffix}',
                password='testpass123',
            )
        self.list_url = '/orders/scheduled/'

    def test_admin_can_create_update_list_and_delete_entries(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(self.list_url, {
            'title': 'Laundry pickup',
            'customer': 'Alex',
            'source': 'tiktok',
            'phone': '+254712345678',
            'location': 'Westlands, Nairobi',
            'reference': 'WW-123',
            'date': '2026-12-01',
            'time': '09:30',
        })

        self.assertEqual(response.status_code, 201)
        entry_id = response.data['id']
        self.assertRegex(response.data['order_code'], r'^WW-SCH-[A-F0-9]{6}$')
        self.assertEqual(response.data['phone'], '+254712345678')
        self.assertEqual(response.data['source'], 'tiktok')
        self.assertEqual(response.data['location'], 'Westlands, Nairobi')
        self.assertFalse(response.data['automatic_reminder_enabled'])
        self.assertEqual(response.data['created_by'], self.admin.id)
        self.assertTrue(ScheduleEntry.objects.filter(pk=entry_id, created_by=self.admin).exists())

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        detail_url = f'{self.list_url}{entry_id}/'
        with patch('orders.schedule_feedback.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {'status': 'success', 'message': 'sent'}
            response = self.client.patch(detail_url, {
                'completed': True,
                'date': '2026-12-02',
                'source': 'instagram',
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['completed'])
        self.assertEqual(response.data['date'], '2026-12-02')
        self.assertEqual(response.data['source'], 'instagram')

        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(ScheduleEntry.objects.filter(pk=entry_id).exists())

    def test_admin_can_create_and_reuse_custom_schedule_sources(self):
        self.client.force_authenticate(user=self.admin)

        source_response = self.client.post(
            '/orders/scheduled/sources/',
            {'name': 'Community Event'},
            format='json',
        )

        self.assertEqual(source_response.status_code, 201)
        self.assertEqual(source_response.data['name'], 'Community Event')
        self.assertTrue(ScheduleSource.objects.filter(name='Community Event').exists())

        order_response = self.client.post(self.list_url, {
            'title': 'Laundry pickup',
            'source': source_response.data['name'],
            'date': (timezone.localdate() + timedelta(days=1)).isoformat(),
            'time': '09:30',
        }, format='json')
        self.assertEqual(order_response.status_code, 201)
        self.assertEqual(order_response.data['source'], 'Community Event')

        source_list_response = self.client.get('/orders/scheduled/sources/')
        self.assertEqual(source_list_response.status_code, 200)
        self.assertEqual(source_list_response.data[0]['name'], 'Community Event')

    def test_admin_can_retrieve_entry_by_order_code(self):
        entry = ScheduleEntry.objects.create(
            title='Fumigation visit',
            customer='Alex',
            date=timezone.localdate() + timedelta(days=1),
            time='10:00',
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        response = self.client.get(f'{self.list_url}order/{entry.order_code}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['order_code'], entry.order_code)
        self.assertEqual(response.data['title'], 'Fumigation visit')

    @patch('orders.views.send_schedule_sms')
    def test_new_rider_assignment_sends_order_details_and_pin_link(self, send_sms):
        send_sms.return_value = {'status': 'success', 'message': 'sent'}
        rider = User.objects.create_user(
            username=f'schedule_rider_{uuid4().hex}',
            password='testpass123',
            role='rider',
            phone='+254712345679',
        )
        category = ServiceCategory.objects.create(name='Laundry', slug=f'laundry-{uuid4().hex[:8]}')
        service = Service.objects.create(name='Wash and fold', category=category, price='125.50')
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            customer='Alex',
            phone='+254712345678',
            location='Westlands, Nairobi',
            location_latitude=-1.2676,
            location_longitude=36.8108,
            date=timezone.localdate() + timedelta(days=2),
            time='10:00',
        )
        entry.services.add(service)

        self.client.force_authenticate(user=self.admin)
        with override_settings(WILDWASH_FRONTEND_URL='https://wildwash.example'):
            response = self.client.patch(
                f'{self.list_url}{entry.pk}/',
                {'assigned_staff': [rider.pk]},
                format='json',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['order_code'][:7], 'WW-SCH-')
        self.assertEqual(response.data['services'], [service.pk])
        self.assertEqual(str(response.data['estimated_total']), '125.50')
        self.assertTrue(response.data['rider_sms_sent'])
        send_sms.assert_called_once()
        sms_phone, sms_body = send_sms.call_args.args
        self.assertEqual(sms_phone, rider.phone)
        self.assertIn('Laundry pickup', sms_body)
        self.assertIn('Wash and fold (KES 125.50)', sms_body)
        self.assertIn('Estimated total: KES 125.50', sms_body)
        self.assertIn('Alex', sms_body)
        self.assertIn('https://www.google.com/maps/search/?api=1&query=-1.2676,36.8108', sms_body)
        self.assertIn(f'Order ID: {entry.order_code}', sms_body)
        self.assertIn(
            f'https://wildwash.example/schedule/order/{entry.order_code}',
            sms_body,
        )

        self.client.force_authenticate(user=rider)
        detail_response = self.client.get(
            f'{self.list_url}order/{entry.order_code}/',
        )
        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(detail_response.data['order_code'], entry.order_code)
        self.assertEqual(detail_response.data['service_details'][0]['name'], 'Wash and fold')

        self.client.force_authenticate(user=self.admin)
        later_response = self.client.patch(
            f'{self.list_url}{entry.pk}/',
            {'date': (entry.date + timedelta(days=1)).isoformat()},
            format='json',
        )
        self.assertEqual(later_response.status_code, 200)
        self.assertIsNone(later_response.data['rider_sms_sent'])
        send_sms.assert_called_once()

    @patch('orders.views.send_schedule_sms')
    def test_customer_can_submit_a_public_booking_with_a_required_map_pin(self, send_sms):
        send_sms.return_value = {'status': 'success', 'message': 'sent'}
        booking_date = timezone.localdate() + timedelta(days=2)
        response = self.client.post('/orders/scheduled/book/', {
            'title': 'Laundry pickup',
            'customer': 'Alex Customer',
            'source': 'instagram',
            'phone': '+254712345678',
            'building': 'Acacia Apartments',
            'street': 'Westlands Road',
            'location_latitude': -1.2676,
            'location_longitude': 36.8108,
            'date': booking_date.isoformat(),
            'time': '10:00',
        }, format='json')

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data['sms_sent'])
        self.assertEqual(response.data['detail'], 'Your service has been booked.')
        entry = ScheduleEntry.objects.get(title='Laundry pickup', customer='Alex Customer')
        self.assertEqual(entry.source, 'instagram')
        self.assertEqual(entry.phone, '+254712345678')
        self.assertEqual(entry.building, 'Acacia Apartments')
        self.assertEqual(entry.street, 'Westlands Road')
        self.assertEqual(entry.location, 'Acacia Apartments, Westlands Road')
        self.assertEqual(entry.location_latitude, -1.2676)
        self.assertEqual(entry.location_longitude, 36.8108)
        self.assertEqual(entry.date, booking_date)
        self.assertIsNone(entry.created_by)
        self.assertIsNotNone(entry.location_confirmed_at)

    @patch('orders.views.send_schedule_sms')
    def test_customer_can_book_multiple_services(self, send_sms):
        send_sms.return_value = {'status': 'success', 'message': 'sent'}
        category_name = f'Test Laundry {uuid4().hex[:8]}'
        category = ServiceCategory.objects.create(
            name=category_name,
            slug=category_name.lower().replace(' ', '-'),
        )
        wash = Service.objects.create(name='Wash and fold', category=category, price='125.50')
        ironing = Service.objects.create(name='Ironing', category=category, price='80.00')

        response = self.client.post('/orders/scheduled/book/', {
            'title': 'Wash and fold, Ironing',
            'services': [wash.pk, ironing.pk],
            'customer': 'Alex Customer',
            'phone': '+254712345678',
            'building': 'Acacia Apartments',
            'street': 'Westlands Road',
            'location_latitude': -1.2676,
            'location_longitude': 36.8108,
            'date': (timezone.localdate() + timedelta(days=2)).isoformat(),
            'time': '10:00',
        }, format='json')

        self.assertEqual(response.status_code, 201)
        entry = ScheduleEntry.objects.get(customer='Alex Customer')
        self.assertSetEqual(set(entry.services.values_list('id', flat=True)), {wash.pk, ironing.pk})

    @patch('orders.views.send_schedule_sms')
    def test_booking_confirmation_sms_contains_service_date_time_and_address(self, send_sms):
        send_sms.return_value = {'status': 'success', 'message': 'sent'}
        booking_date = timezone.localdate() + timedelta(days=2)

        response = self.client.post('/orders/scheduled/book/', {
            'title': 'Laundry pickup',
            'customer': 'Alex Customer',
            'phone': '+254712345678',
            'building': 'Acacia Apartments',
            'street': 'Westlands Road',
            'location_latitude': -1.2676,
            'location_longitude': 36.8108,
            'date': booking_date.isoformat(),
            'time': '10:00',
        }, format='json')

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data['sms_sent'])
        send_sms.assert_called_once()
        self.assertEqual(send_sms.call_args.args[0], '+254712345678')
        message = send_sms.call_args.args[1]
        self.assertRegex(message, r'Order ID: WW-SCH-[A-F0-9]{6}')
        self.assertIn('Your Laundry pickup is booked', message)
        self.assertIn('Acacia Apartments', message)
        self.assertIn('Westlands Road', message)

    @patch('orders.views.send_schedule_sms')
    def test_booking_persists_when_confirmation_sms_provider_fails(self, send_sms):
        send_sms.side_effect = RuntimeError('SMS provider unavailable')
        response = self.client.post('/orders/scheduled/book/', {
            'title': 'Laundry pickup',
            'customer': 'Alex Customer',
            'phone': '+254712345678',
            'building': 'Acacia Apartments',
            'street': 'Westlands Road',
            'location_latitude': -1.2676,
            'location_longitude': 36.8108,
            'date': (timezone.localdate() + timedelta(days=2)).isoformat(),
            'time': '10:00',
        }, format='json')

        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.data['sms_sent'])
        self.assertTrue(ScheduleEntry.objects.filter(customer='Alex Customer').exists())

    def test_public_booking_rejects_missing_or_invalid_map_pin(self):
        booking = {
            'title': 'Laundry pickup',
            'customer': 'Alex Customer',
            'phone': '+254712345678',
            'building': 'Acacia Apartments',
            'street': 'Westlands Road',
            'date': (timezone.localdate() + timedelta(days=2)).isoformat(),
            'time': '10:00',
        }
        missing_pin_response = self.client.post(
            '/orders/scheduled/book/', booking, format='json',
        )
        self.assertEqual(missing_pin_response.status_code, 400)

        response = self.client.post('/orders/scheduled/book/', {
            **booking,
            'location_latitude': -91,
            'location_longitude': 36.8108,
        }, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(ScheduleEntry.objects.filter(customer='Alex Customer').exists())

    def test_public_booking_rejects_past_dates(self):
        response = self.client.post('/orders/scheduled/book/', {
            'title': 'Laundry pickup',
            'customer': 'Alex Customer',
            'phone': '+254712345678',
            'building': 'Acacia Apartments',
            'street': 'Westlands Road',
            'location_latitude': -1.2676,
            'location_longitude': 36.8108,
            'date': (timezone.localdate() - timedelta(days=1)).isoformat(),
            'time': '10:00',
        }, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(ScheduleEntry.objects.filter(customer='Alex Customer').exists())

    def test_completing_entry_sends_rating_sms_and_customer_can_leave_feedback(self):
        entry = ScheduleEntry.objects.create(
            title='Deep cleaning',
            customer='Alex',
            phone='+254712345678',
            reference='WW-123',
            date='2026-12-03',
            time='10:00',
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        with patch('orders.schedule_feedback.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {'status': 'success', 'message': 'sent'}
            with override_settings(WILDWASH_FRONTEND_URL='https://wildwash.example'):
                completed = self.client.patch(f'{self.list_url}{entry.pk}/', {'completed': True})

        self.assertEqual(completed.status_code, 200)
        self.assertTrue(completed.data['completed'])
        self.assertEqual(send_schedule_sms.call_count, 1, completed.data)
        self.assertIsNotNone(completed.data['rating_request_sent_at'])
        send_schedule_sms.assert_called_once()
        self.assertEqual(send_schedule_sms.call_args.args[0], entry.phone)
        sms_body = send_schedule_sms.call_args.args[1]
        self.assertIn(f'Order ID: {entry.order_code}', sms_body)
        self.assertIn('rate our service', sms_body)
        self.assertIn('comment, opinion, or complaint', sms_body)
        self.assertIn('https://wildwash.example/schedule/rating/', sms_body)

        entry.refresh_from_db()
        self.assertTrue(entry.rating_request_token_hash)
        self.assertNotIn(entry.rating_request_token_hash, sms_body)
        token = sms_body.rsplit('/', 1)[1]
        rating_url = f'/orders/scheduled/rating/{token}/'

        details = self.client.get(rating_url)
        self.assertEqual(details.status_code, 200)
        self.assertEqual(details.data['title'], 'Deep cleaning')
        self.assertNotIn('phone', details.data)
        self.assertNotIn('reference', details.data)

        response = self.client.post(rating_url, {
            'rating': 4,
            'feedback': 'Great service, please call before arriving.',
        })
        self.assertEqual(response.status_code, 200)
        review = ScheduleEntryRating.objects.get(schedule_entry=entry)
        self.assertEqual(review.rating, 4)
        self.assertEqual(review.feedback, 'Great service, please call before arriving.')

        schedule_response = self.client.get(self.list_url)
        scheduled_entry = next(item for item in schedule_response.data if item['id'] == entry.pk)
        self.assertEqual(scheduled_entry['customer_rating']['rating'], 4)
        self.assertEqual(
            scheduled_entry['customer_rating']['feedback'],
            'Great service, please call before arriving.',
        )

        updated_response = self.client.post(rating_url, {
            'rating': 5,
            'feedback': 'Excellent.',
        })
        self.assertEqual(updated_response.status_code, 200)
        self.assertEqual(ScheduleEntryRating.objects.filter(schedule_entry=entry).count(), 1)
        review.refresh_from_db()
        self.assertEqual(review.rating, 5)

        self.client.patch(f'{self.list_url}{entry.pk}/', {'completed': False})
        self.client.patch(f'{self.list_url}{entry.pk}/', {'completed': True})
        send_schedule_sms.assert_called_once()

    def test_failed_rating_sms_is_reported_and_admin_can_retry(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-03',
            time='10:00',
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        with patch('orders.schedule_feedback.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.side_effect = [
                {'status': 'error', 'message': 'Provider unavailable'},
                {'status': 'success', 'message': 'sent'},
            ]
            failed = self.client.patch(f'{self.list_url}{entry.pk}/', {'completed': True})
            self.assertEqual(failed.status_code, 200)
            self.assertIn('Provider unavailable', failed.data['rating_request_last_error'])

            retried = self.client.post(
                f'{self.list_url}{entry.pk}/send-rating-request/',
            )

        self.assertEqual(retried.status_code, 200)
        self.assertIsNotNone(retried.data['rating_request_sent_at'])
        self.assertEqual(retried.data['rating_request_last_error'], '')
        self.assertEqual(send_schedule_sms.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in send_schedule_sms.call_args_list],
            [entry.phone, entry.phone],
        )

    def test_rating_token_expires_and_rating_validation_is_enforced(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            date='2026-12-03',
            time='10:00',
            completed=True,
        )
        entry.rating_request_token_hash = hashlib.sha256(b'rating-token').hexdigest()
        entry.rating_request_expires_at = timezone.now() + timedelta(days=1)
        entry.save(update_fields=['rating_request_token_hash', 'rating_request_expires_at'])

        rating_url = '/orders/scheduled/rating/rating-token/'
        invalid_rating = self.client.post(rating_url, {'rating': 6, 'feedback': 'Too high'})
        self.assertEqual(invalid_rating.status_code, 400)
        self.assertFalse(ScheduleEntryRating.objects.filter(schedule_entry=entry).exists())

        entry.rating_request_expires_at = timezone.now() - timedelta(seconds=1)
        entry.save(update_fields=['rating_request_expires_at'])
        self.assertEqual(self.client.get(rating_url).status_code, 404)

    def test_admin_can_save_custom_automatic_reminder(self):
        self.client.force_authenticate(user=self.admin)

        response = self.client.post(self.list_url, {
            'title': 'Laundry pickup',
            'phone': '+254712345678',
            'date': '2026-12-01',
            'time': '09:30',
            'automatic_reminder_enabled': True,
            'reminder_lead_minutes': 1440,
            'reminder_message': 'Our driver is on the way.',
        })

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data['automatic_reminder_enabled'])
        self.assertEqual(response.data['reminder_lead_minutes'], 1440)
        self.assertEqual(response.data['reminder_message'], 'Our driver is on the way.')
        self.assertIsNone(response.data['automatic_reminder_sent_at'])

    def test_selected_rating_template_is_included_in_rating_sms(self):
        template = ScheduleMessageTemplate.objects.create(
            name='Friendly feedback request',
            category=ScheduleMessageTemplate.CATEGORY_RATING,
            message='Hi {{customer}}, thanks for booking {{service}} on {{date}}.',
        )
        self.client.force_authenticate(user=self.admin)

        with patch('orders.schedule_feedback.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {'status': 'success', 'message': 'sent'}
            with override_settings(WILDWASH_FRONTEND_URL='https://wildwash.example'):
                created = self.client.post(self.list_url, {
                    'title': 'Laundry pickup',
                    'customer': 'Alex',
                    'phone': '+254712345678',
                    'date': '2026-12-03',
                    'time': '10:00',
                    'rating_template': template.id,
                })
                self.assertEqual(created.status_code, 201)
                response = self.client.patch(
                    f'{self.list_url}{created.data["id"]}/',
                    {'completed': True},
                )

        self.assertEqual(response.status_code, 200)
        sent_message = send_schedule_sms.call_args.args[1]
        self.assertIn(f'Order ID: {created.data["order_code"]}', sent_message)
        self.assertIn('Hi Alex, thanks for booking Laundry pickup on Thursday, 3 December 2026.', sent_message)
        self.assertIn('Please rate our service and share a comment, opinion, or complaint:', sent_message)
        self.assertIn('https://wildwash.example/schedule/rating/', sent_message)

    def test_selected_reminder_template_is_included_in_schedule_sms(self):
        template = ScheduleMessageTemplate.objects.create(
            name='Driver arrival details',
            category=ScheduleMessageTemplate.CATEGORY_REMINDER,
            message='Hello {{customer}}, our team is coming for {{service}} at {{time}}.',
        )
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            customer='Alex',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            reminder_template=template,
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        with patch('orders.schedule_reminders.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {'status': 'success', 'message': 'sent'}
            with override_settings(WILDWASH_FRONTEND_URL='https://wildwash.example'):
                response = self.client.post(f'{self.list_url}{entry.pk}/send-reminder/')

        self.assertEqual(response.status_code, 200)
        sent_message = send_schedule_sms.call_args.args[1]
        self.assertIn(f'Order ID: {entry.order_code}', sent_message)
        self.assertIn('Hello Alex, our team is coming for Laundry pickup at 9:30 AM.', sent_message)

    def test_automatic_reminder_requires_a_phone_number(self):
        self.client.force_authenticate(user=self.admin)

        response = self.client.post(self.list_url, {
            'title': 'Laundry pickup',
            'date': '2026-12-01',
            'time': '09:30',
            'automatic_reminder_enabled': True,
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn('phone', response.data)

    def test_non_admin_staff_and_customers_cannot_access_schedule(self):
        self.client.force_authenticate(user=self.staff)
        staff_response = self.client.get(self.list_url)
        self.assertEqual(staff_response.status_code, 200)
        self.assertEqual(staff_response.data, [])

        for user in (self.customer, None):
            with self.subTest(user=user):
                self.client.force_authenticate(user=user)
                response = self.client.get(self.list_url)
                self.assertIn(response.status_code, (401, 403))

    def test_superuser_can_access_schedule(self):
        with patch('users.signals.transaction.on_commit'):
            superuser = User.objects.create_superuser(
                username=f'schedule_superuser_{uuid4().hex}',
                password='testpass123',
            )
        self.client.force_authenticate(user=superuser)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 200)

    def test_staff_only_sees_assigned_schedule_entries_and_limited_fields(self):
        team = ScheduleTeam.objects.create(name=f'Route team {uuid4().hex[:8]}')
        team.members.add(self.staff)
        team_entry = ScheduleEntry.objects.create(
            title='Team delivery',
            customer='Customer One',
            phone='+254712345678',
            location='Juja',
            date='2026-12-01',
            time='09:30',
            reminder_message='Private reminder details',
            created_by=self.admin,
        )
        team_entry.assigned_teams.add(team)
        direct_entry = ScheduleEntry.objects.create(
            title='Direct pickup',
            customer='Customer Two',
            location='Thika',
            date='2026-12-01',
            time='11:00',
        )
        direct_entry.assigned_staff.add(self.staff)
        unassigned_entry = ScheduleEntry.objects.create(
            title='Another team order',
            date='2026-12-01',
            time='12:00',
        )

        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([entry['id'] for entry in response.data], [team_entry.id, direct_entry.id])
        self.assertNotIn('reminder_message', response.data[0])
        self.assertNotIn('customer_rating', response.data[0])
        self.assertNotIn('automatic_reminder_enabled', response.data[0])
        self.assertEqual(
            self.client.get(f'{self.list_url}{team_entry.id}/').status_code,
            200,
        )
        self.assertEqual(
            self.client.get(f'{self.list_url}{unassigned_entry.id}/').status_code,
            404,
        )
        self.assertEqual(
            self.client.patch(f'{self.list_url}{team_entry.id}/', {'completed': True}).status_code,
            403,
        )

    def test_admin_can_assign_staff_and_teams_and_manage_teams(self):
        with patch('users.signals.transaction.on_commit'):
            staff_role_user = User.objects.create_user(
                username=f'schedule_washer_{uuid4().hex}',
                password='testpass123',
                role='washer',
                is_staff=False,
            )
        self.client.force_authenticate(user=self.admin)
        team_response = self.client.post('/orders/scheduled/teams/', {
            'name': 'Morning pickups',
            'members': [self.staff.id, staff_role_user.id],
        })

        self.assertEqual(team_response.status_code, 201)
        team_id = team_response.data['id']
        self.assertEqual(len(team_response.data['member_details']), 2)

        response = self.client.post(self.list_url, {
            'title': 'Scheduled pickup',
            'date': '2026-12-01',
            'time': '09:30',
            'assigned_staff': [staff_role_user.id],
            'assigned_teams': [team_id],
        })
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['assigned_staff'], [staff_role_user.id])
        self.assertEqual(response.data['assigned_teams'], [team_id])

        self.assertEqual(self.client.get('/orders/scheduled/assignees/').status_code, 200)
        self.client.force_authenticate(user=staff_role_user)
        staff_schedule = self.client.get(self.list_url)
        self.assertEqual([entry['id'] for entry in staff_schedule.data], [response.data['id']])
        self.assertNotIn('reminder_message', staff_schedule.data[0])

        self.client.force_authenticate(user=self.admin)
        self.assertEqual(self.client.delete(f'/orders/scheduled/teams/{team_id}/').status_code, 204)

    def test_non_admin_cannot_manage_or_list_schedule_assignments(self):
        self.client.force_authenticate(user=self.staff)
        self.assertEqual(self.client.get('/orders/scheduled/assignees/').status_code, 403)
        self.assertEqual(self.client.get('/orders/scheduled/teams/').status_code, 403)
        self.assertEqual(
            self.client.post('/orders/scheduled/teams/', {'name': 'Unauthorized'}).status_code,
            403,
        )

    def test_admin_can_send_reminder_and_timestamp_is_saved(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            customer='Alex',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        with patch('orders.schedule_reminders.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {
                'status': 'success',
                'message': 'SMS sent successfully',
            }
            with override_settings(WILDWASH_FRONTEND_URL='https://wildwash.example'):
                response = self.client.post(f'{self.list_url}{entry.pk}/send-reminder/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(send_schedule_sms.call_args.args[0], '+254712345678')
        sent_message = send_schedule_sms.call_args.args[1]
        self.assertIn(f'Order ID: {entry.order_code}', sent_message)
        self.assertIn('Reminder: You have Laundry pickup booked', sent_message)
        self.assertIn('Tuesday, 1 December 2026 at 9:30 AM', sent_message)
        self.assertIn('Please enter your address', sent_message)
        self.assertIn('efficiently and on time', sent_message)
        self.assertIn('https://wildwash.example/schedule/location/', sent_message)
        self.assertNotIn('location_request_token_hash', response.data)
        entry.refresh_from_db()
        self.assertIsNotNone(entry.reminder_sent_at)
        self.assertTrue(entry.location_request_token_hash)
        self.assertIsNotNone(entry.location_request_expires_at)
        self.assertEqual(response.data['reminder_sent_at'], entry.reminder_sent_at.isoformat().replace('+00:00', 'Z'))

    def test_customer_location_link_shows_limited_details_and_accepts_a_pin(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            customer='Alex',
            phone='+254712345678',
            date='2026-12-03',
            time='10:00',
            created_by=self.admin,
        )
        entry.refresh_from_db()
        link = issue_location_request_link(entry)
        token = link.rsplit('/', 1)[1]
        endpoint = f'/orders/scheduled/location/{token}/'

        details = self.client.get(endpoint)
        self.assertEqual(details.status_code, 200)
        self.assertEqual(details.data['title'], 'Laundry pickup')
        self.assertNotIn('phone', details.data)
        self.assertNotIn('reference', details.data)

        response = self.client.post(endpoint, {
            'address': 'Westlands, Nairobi',
            'latitude': -1.2676,
            'longitude': 36.8108,
        })

        self.assertEqual(response.status_code, 200)
        entry.refresh_from_db()
        self.assertEqual(entry.location, 'Westlands, Nairobi')
        self.assertEqual(entry.location_latitude, -1.2676)
        self.assertEqual(entry.location_longitude, 36.8108)
        self.assertIsNotNone(entry.location_confirmed_at)

    def test_expired_location_link_cannot_read_or_change_schedule(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-03',
            time='10:00',
            location_request_token_hash=hashlib.sha256(b'expired-token').hexdigest(),
            location_request_expires_at=timezone.now() - timedelta(minutes=1),
            created_by=self.admin,
        )

        response = self.client.post('/orders/scheduled/location/expired-token/', {
            'address': 'Westlands, Nairobi',
            'latitude': -1.2676,
            'longitude': 36.8108,
        })

        self.assertEqual(response.status_code, 404)
        entry.refresh_from_db()
        self.assertEqual(entry.location, '')
        self.assertIsNone(entry.location_latitude)

    def test_location_link_rejects_out_of_range_coordinates(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            date='2026-12-03',
            time='10:00',
        )
        entry.refresh_from_db()
        link = issue_location_request_link(entry)
        token = link.rsplit('/', 1)[1]

        response = self.client.post(f'/orders/scheduled/location/{token}/', {
            'address': 'Westlands, Nairobi',
            'latitude': -91,
            'longitude': 36.8108,
        })

        self.assertEqual(response.status_code, 400)
        entry.refresh_from_db()
        self.assertIsNone(entry.location_latitude)

    def test_reminder_requires_phone_and_does_not_call_provider(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            date='2026-12-01',
            time='09:30',
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        with patch('orders.schedule_reminders.send_schedule_sms') as send_schedule_sms:
            response = self.client.post(f'{self.list_url}{entry.pk}/send-reminder/')

        self.assertEqual(response.status_code, 400)
        self.assertIn('phone number', response.data['detail'])
        send_schedule_sms.assert_not_called()
        entry.refresh_from_db()
        self.assertIsNone(entry.reminder_sent_at)

    def test_failed_reminder_is_reported_without_saved_timestamp(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        with patch('orders.schedule_reminders.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {
                'status': 'error',
                'message': 'Provider unavailable',
            }
            response = self.client.post(f'{self.list_url}{entry.pk}/send-reminder/')

        self.assertEqual(response.status_code, 502)
        self.assertIn("Africa's Talking", response.data['detail'])
        entry.refresh_from_db()
        self.assertIsNone(entry.reminder_sent_at)
        self.assertEqual(entry.location_request_token_hash, '')
        self.assertIsNone(entry.location_request_expires_at)

    def test_schedule_changes_clear_previous_reminder_timestamp(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            reminder_sent_at=timezone.now(),
            automatic_reminder_sent_at=timezone.now(),
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        response = self.client.patch(f'{self.list_url}{entry.pk}/', {'date': '2026-12-02'})

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data['reminder_sent_at'])
        entry.refresh_from_db()
        self.assertIsNone(entry.reminder_sent_at)
        self.assertIsNone(entry.automatic_reminder_sent_at)
        self.assertEqual(entry.location_request_token_hash, '')
        self.assertIsNone(entry.location_request_expires_at)

    def test_changing_reminder_lead_time_resets_automatic_send_status(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            automatic_reminder_enabled=True,
            reminder_lead_minutes=60,
            automatic_reminder_sent_at=timezone.now(),
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        response = self.client.patch(
            f'{self.list_url}{entry.pk}/',
            {'reminder_lead_minutes': 1440},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['reminder_lead_minutes'], 1440)
        self.assertIsNone(response.data['automatic_reminder_sent_at'])

    def test_automatic_reminder_sends_once_at_scheduled_nairobi_time(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            automatic_reminder_enabled=True,
            reminder_lead_minutes=60,
            reminder_message='Our driver is on the way.',
            created_by=self.admin,
        )
        before_due = datetime(2026, 12, 1, 8, 29, tzinfo=ZoneInfo('Africa/Nairobi'))
        due = datetime(2026, 12, 1, 8, 30, tzinfo=ZoneInfo('Africa/Nairobi'))

        with patch('orders.schedule_reminders.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {'status': 'success', 'message': 'sent'}

            self.assertEqual(send_due_schedule_reminder(entry.pk, before_due), 'skipped')
            self.assertEqual(send_due_schedule_reminder(entry.pk, due), 'sent')
            self.assertEqual(send_due_schedule_reminder(entry.pk, due), 'skipped')

        send_schedule_sms.assert_called_once()
        self.assertEqual(send_schedule_sms.call_args.args[0], '+254712345678')
        sent_message = send_schedule_sms.call_args.args[1]
        self.assertIn(f'Order ID: {entry.order_code}', sent_message)
        self.assertIn('Reminder: You have Laundry pickup booked', sent_message)
        self.assertIn('Additional message: Our driver is on the way.', sent_message)
        self.assertIn('Please enter your address', sent_message)
        self.assertIn('efficiently and on time', sent_message)
        self.assertIn('/schedule/location/', sent_message)
        entry.refresh_from_db()
        self.assertIsNotNone(entry.automatic_reminder_sent_at)
        self.assertEqual(entry.automatic_reminder_last_error, '')

    def test_24_hour_reminder_is_selected_and_sent_on_the_previous_day(self):
        ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            automatic_reminder_enabled=True,
            reminder_lead_minutes=1440,
            created_by=self.admin,
        )
        due = datetime(2026, 11, 30, 9, 30, tzinfo=ZoneInfo('Africa/Nairobi'))

        with patch('orders.schedule_reminders.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {'status': 'success', 'message': 'sent'}

            counts = process_due_schedule_reminders(now=due)

        self.assertEqual(counts['sent'], 1)
        send_schedule_sms.assert_called_once()

    def test_automatic_reminder_failure_is_saved_and_retried(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            automatic_reminder_enabled=True,
            created_by=self.admin,
        )
        due = datetime(2026, 12, 1, 9, 30, tzinfo=ZoneInfo('Africa/Nairobi'))

        with patch('orders.schedule_reminders.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.side_effect = [
                {'status': 'error', 'message': 'Provider unavailable'},
                {'status': 'success', 'message': 'sent'},
            ]
            self.assertEqual(send_due_schedule_reminder(entry.pk, due), 'failed')
            entry.refresh_from_db()
            self.assertEqual(entry.automatic_reminder_last_error, 'Provider unavailable')
            self.assertEqual(send_due_schedule_reminder(entry.pk, due), 'sent')

        entry.refresh_from_db()
        self.assertIsNotNone(entry.automatic_reminder_sent_at)
        self.assertEqual(entry.automatic_reminder_last_error, '')

    def test_completed_entry_cannot_receive_reminder(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            completed=True,
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        with patch('orders.schedule_reminders.send_schedule_sms') as send_schedule_sms:
            response = self.client.post(f'{self.list_url}{entry.pk}/send-reminder/')

        self.assertEqual(response.status_code, 400)
        send_schedule_sms.assert_not_called()

    def test_non_admin_cannot_send_reminder(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            created_by=self.admin,
        )

        for user in (self.staff, self.customer, None):
            with self.subTest(user=user):
                self.client.force_authenticate(user=user)
                response = self.client.post(f'{self.list_url}{entry.pk}/send-reminder/')
                self.assertIn(response.status_code, (401, 403))

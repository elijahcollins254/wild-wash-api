from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import ScheduleEntry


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
            'phone': '+254712345678',
            'reference': 'WW-123',
            'date': '2026-12-01',
            'time': '09:30',
        })

        self.assertEqual(response.status_code, 201)
        entry_id = response.data['id']
        self.assertEqual(response.data['phone'], '+254712345678')
        self.assertEqual(response.data['created_by'], self.admin.id)
        self.assertTrue(ScheduleEntry.objects.filter(pk=entry_id, created_by=self.admin).exists())

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        detail_url = f'{self.list_url}{entry_id}/'
        response = self.client.patch(detail_url, {'completed': True, 'date': '2026-12-02'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['completed'])
        self.assertEqual(response.data['date'], '2026-12-02')

        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(ScheduleEntry.objects.filter(pk=entry_id).exists())

    def test_non_admin_staff_and_customers_cannot_access_schedule(self):
        for user in (self.staff, self.customer, None):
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

        with patch('orders.views.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {
                'status': 'success',
                'message': 'SMS sent successfully',
            }
            response = self.client.post(f'{self.list_url}{entry.pk}/send-reminder/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            send_schedule_sms.call_args.args,
            (
                '+254712345678',
                'Reminder: You have Laundry pickup booked for Tuesday, 1 December 2026 at 9:30 AM.',
            ),
        )
        entry.refresh_from_db()
        self.assertIsNotNone(entry.reminder_sent_at)
        self.assertEqual(response.data['reminder_sent_at'], entry.reminder_sent_at.isoformat().replace('+00:00', 'Z'))

    def test_reminder_requires_phone_and_does_not_call_provider(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            date='2026-12-01',
            time='09:30',
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        with patch('orders.views.send_schedule_sms') as send_schedule_sms:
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

        with patch('orders.views.send_schedule_sms') as send_schedule_sms:
            send_schedule_sms.return_value = {
                'status': 'error',
                'message': 'Provider unavailable',
            }
            response = self.client.post(f'{self.list_url}{entry.pk}/send-reminder/')

        self.assertEqual(response.status_code, 502)
        self.assertIn("Africa's Talking", response.data['detail'])
        entry.refresh_from_db()
        self.assertIsNone(entry.reminder_sent_at)

    def test_schedule_changes_clear_previous_reminder_timestamp(self):
        entry = ScheduleEntry.objects.create(
            title='Laundry pickup',
            phone='+254712345678',
            date='2026-12-01',
            time='09:30',
            reminder_sent_at=timezone.now(),
            created_by=self.admin,
        )
        self.client.force_authenticate(user=self.admin)

        response = self.client.patch(f'{self.list_url}{entry.pk}/', {'date': '2026-12-02'})

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data['reminder_sent_at'])
        entry.refresh_from_db()
        self.assertIsNone(entry.reminder_sent_at)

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

        with patch('orders.views.send_schedule_sms') as send_schedule_sms:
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

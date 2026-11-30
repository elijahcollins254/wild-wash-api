from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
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

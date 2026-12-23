from decimal import Decimal
from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import BalanceSheetItem, BalanceSheetReport


User = get_user_model()


class BalanceSheetApiTests(APITestCase):
    def setUp(self):
        with patch('users.signals.transaction.on_commit'):
            self.admin = User.objects.create_user(
                username=f'accounts_admin_{uuid4().hex}',
                password='testpass123',
                is_staff=True,
                role='admin',
            )
        self.client.force_authenticate(user=self.admin)
        self.reports_url = '/loans/accounting/balance-sheet/reports/'

    def test_create_add_and_edit_items_and_calculate_financial_position(self):
        report_response = self.client.post(self.reports_url, {
            'as_of_date': '2026-12-31',
            'notes': 'Year-end report',
        }, format='json')
        self.assertEqual(report_response.status_code, 201)
        report_id = report_response.data['id']

        items_url = f'{self.reports_url}{report_id}/items/'
        asset_response = self.client.post(items_url, {
            'side': BalanceSheetItem.ASSET,
            'group': 'Current assets',
            'name': 'Cash at bank',
            'amount': '25000.00',
        }, format='json')
        self.assertEqual(asset_response.status_code, 201)

        liability_response = self.client.post(items_url, {
            'side': BalanceSheetItem.LIABILITY,
            'group': 'Loans',
            'name': 'Business loan',
            'amount': '10000.00',
        }, format='json')
        self.assertEqual(liability_response.status_code, 201)

        equity_response = self.client.post(items_url, {
            'side': BalanceSheetItem.EQUITY,
            'group': 'Owner equity',
            'name': 'Retained earnings',
            'amount': '15000.00',
        }, format='json')
        self.assertEqual(equity_response.status_code, 201)

        detail_response = self.client.get(f'{self.reports_url}{report_id}/')
        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(Decimal(detail_response.data['assets_total']), Decimal('25000.00'))
        self.assertEqual(Decimal(detail_response.data['liabilities_total']), Decimal('10000.00'))
        self.assertEqual(Decimal(detail_response.data['equity_total']), Decimal('15000.00'))
        self.assertEqual(Decimal(detail_response.data['liabilities_and_equity']), Decimal('25000.00'))
        self.assertTrue(detail_response.data['is_balanced'])

        update_response = self.client.patch(
            f'/loans/accounting/balance-sheet/items/{asset_response.data["id"]}/',
            {'amount': '24000.00'},
            format='json',
        )
        self.assertEqual(update_response.status_code, 200)
        detail_response = self.client.get(f'{self.reports_url}{report_id}/')
        self.assertFalse(detail_response.data['is_balanced'])

    def test_duplicate_report_date_is_rejected(self):
        first = self.client.post(self.reports_url, {
            'as_of_date': '2026-12-31',
        }, format='json')
        duplicate = self.client.post(self.reports_url, {
            'as_of_date': '2026-12-31',
        }, format='json')

        self.assertEqual(first.status_code, 201)
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual(BalanceSheetReport.objects.count(), 1)

from decimal import Decimal
from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import BalanceSheetItem, BalanceSheetReport, CompanyAsset, ExpenseRecord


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
            'amount': '18000.00',
        }, format='json')
        self.assertEqual(equity_response.status_code, 201)

        inventory_response = self.client.post('/loans/accounting/assets/', {
            'name': 'Pressure washer',
            'category': 'Machines',
            'value': '3000.00',
            'condition': 'fair',
        }, format='json')
        self.assertEqual(inventory_response.status_code, 201)

        detail_response = self.client.get(f'{self.reports_url}{report_id}/')
        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(Decimal(detail_response.data['inventory_assets_total']), Decimal('3000.00'))
        self.assertEqual(Decimal(detail_response.data['assets_total']), Decimal('28000.00'))
        self.assertEqual(Decimal(detail_response.data['liabilities_total']), Decimal('10000.00'))
        self.assertEqual(Decimal(detail_response.data['equity_total']), Decimal('18000.00'))
        self.assertEqual(Decimal(detail_response.data['liabilities_and_equity']), Decimal('28000.00'))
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


class CompanyAssetApiTests(APITestCase):
    def setUp(self):
        with patch('users.signals.transaction.on_commit'):
            self.admin = User.objects.create_user(
                username=f'asset_admin_{uuid4().hex}',
                password='testpass123',
                is_staff=True,
                role='admin',
            )
        self.client.force_authenticate(user=self.admin)
        self.assets_url = '/loans/accounting/assets/'

    def test_admin_can_create_update_list_and_delete_company_assets(self):
        created = self.client.post(self.assets_url, {
            'name': 'Commercial washer',
            'category': 'Machines',
            'acquired_date': '2026-01-15',
            'value': '125000.00',
            'condition': 'good',
            'notes': 'Laundry room',
        }, format='json')
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.data['created_by'], self.admin.id)
        asset_id = created.data['id']

        listed = self.client.get(self.assets_url)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.data), 1)
        self.assertEqual(CompanyAsset.objects.get(pk=asset_id).value, Decimal('125000.00'))

        updated = self.client.patch(f'{self.assets_url}{asset_id}/', {
            'condition': 'needs_repair',
            'value': '110000.00',
        }, format='json')
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.data['condition'], 'needs_repair')

        deleted = self.client.delete(f'{self.assets_url}{asset_id}/')
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(CompanyAsset.objects.filter(pk=asset_id).exists())

    def test_assets_require_positive_value_and_admin_access(self):
        invalid = self.client.post(self.assets_url, {
            'name': 'Generator',
            'category': 'Machines',
            'value': '0',
        }, format='json')
        self.assertEqual(invalid.status_code, 400)

        with patch('users.signals.transaction.on_commit'):
            user = User.objects.create_user(
                username=f'asset_user_{uuid4().hex}',
                password='testpass123',
                role='customer',
            )
        self.client.force_authenticate(user=user)
        denied = self.client.get(self.assets_url)
        self.assertEqual(denied.status_code, 403)


class ExpenseRecordApiTests(APITestCase):
    def setUp(self):
        with patch('users.signals.transaction.on_commit'):
            self.admin = User.objects.create_user(
                username=f'expense_admin_{uuid4().hex}',
                password='testpass123',
                is_staff=True,
                role='admin',
            )
        self.client.force_authenticate(user=self.admin)
        self.expenses_url = '/loans/accounting/expenses/'

    def test_admin_can_create_update_list_and_delete_expenses(self):
        response = self.client.post(self.expenses_url, {
            'expense_date': '2026-12-01',
            'category': 'Utilities',
            'description': 'Water bill',
            'amount': '1250.50',
            'vendor': 'City Water',
        }, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['created_by'], self.admin.id)
        expense_id = response.data['id']

        listed = self.client.get(self.expenses_url)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.data), 1)
        self.assertEqual(ExpenseRecord.objects.get(pk=expense_id).amount, Decimal('1250.50'))

        updated = self.client.patch(f'{self.expenses_url}{expense_id}/', {
            'amount': '1400.00',
        }, format='json')
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(Decimal(updated.data['amount']), Decimal('1400.00'))

        deleted = self.client.delete(f'{self.expenses_url}{expense_id}/')
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(ExpenseRecord.objects.filter(pk=expense_id).exists())

    def test_expense_requires_positive_amount_and_admin_access(self):
        invalid = self.client.post(self.expenses_url, {
            'expense_date': '2026-12-01',
            'category': 'Utilities',
            'description': 'Water bill',
            'amount': '0',
        }, format='json')
        self.assertEqual(invalid.status_code, 400)

        with patch('users.signals.transaction.on_commit'):
            user = User.objects.create_user(
                username=f'expense_user_{uuid4().hex}',
                password='testpass123',
                role='customer',
            )
        self.client.force_authenticate(user=user)
        denied = self.client.get(self.expenses_url)
        self.assertEqual(denied.status_code, 403)

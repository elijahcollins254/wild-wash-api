from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase as DjangoTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Order, OrderReview, ScheduleEntry
from payments.models import Payment
from services.models import Service
from users.models import Location

User = get_user_model()


class OrderStatusChoiceTest(TestCase):
	def test_any_defined_status_can_follow_any_current_status(self):
		order = Order(status='assigned_pickup')
		valid_statuses = [value for value, _label in Order.STATUS_CHOICES]

		for current_status in valid_statuses:
			order.status = current_status
			for new_status in valid_statuses:
				with self.subTest(current=current_status, new=new_status):
					self.assertTrue(order.can_transition_to(new_status))

	def test_unknown_status_is_rejected(self):
		order = Order(status='assigned_pickup')

		self.assertFalse(order.can_transition_to('in_progress_typo'))
		self.assertFalse(order.can_transition_to(None))


class StaffOrderListTest(TestCase):
	def test_role_based_washer_sees_orders_for_assigned_location(self):
		suffix = uuid4().hex
		location = Location.objects.create(name=f'Washer location {suffix}')
		other_location = Location.objects.create(name=f'Other location {suffix}')
		customer = User.objects.create_user(username=f'order_customer_{suffix}', password='testpass123')
		washer = User.objects.create_user(
			username=f'role_washer_{suffix}',
			password='testpass123',
			role='washer',
			service_location=location,
			is_staff=False,
		)
		self.assertFalse(washer.is_staff)
		local_order = Order.objects.create(
			code=f'WW-LOCAL-{suffix[:20]}',
			user=customer,
			service_location=location,
			pickup_address='Local pickup',
			dropoff_address='Local dropoff',
		)
		Order.objects.create(
			code=f'WW-OTHER-{suffix[:20]}',
			user=customer,
			service_location=other_location,
			pickup_address='Other pickup',
			dropoff_address='Other dropoff',
		)

		client = APIClient()
		client.force_authenticate(user=washer)
		response = client.get('/orders/')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['count'], 1)
		self.assertEqual(response.data['results'][0]['id'], local_order.id)


class AdminOrderStatsTests(DjangoTestCase):
	def test_stats_cover_all_cart_and_scheduled_orders(self):
		suffix = uuid4().hex
		with patch('users.signals.transaction.on_commit'):
			admin = User.objects.create_user(
				username=f'stats_admin_{suffix}',
				password='testpass123',
				role='admin',
				is_staff=True,
			)
			customer = User.objects.create_user(
				username=f'stats_customer_{suffix}',
				password='testpass123',
			)
			User.objects.create_user(
				username=f'stats_rider_{suffix}',
				password='testpass123',
				role='rider',
				is_active=True,
			)
		Order.objects.bulk_create([
			Order(
				code=f'WW-STATS-{suffix[:12]}-{index}',
				user=customer,
				pickup_address='Pickup',
				dropoff_address='Dropoff',
				status=order_status,
				price=price,
			)
			for index, (order_status, price) in enumerate([
				('requested', Decimal('100.00')),
				('delivered', Decimal('200.00')),
				('cancelled', Decimal('300.00')),
			])
		])
		service = Service.objects.create(name=f'Stats service {suffix}', price='40.00')
		completed_schedule = ScheduleEntry.objects.create(
			title='Completed job',
			date='2026-12-30',
			time='10:00',
			completed=True,
			rider_amount_paid='75.00',
		)
		completed_schedule.services.add(service)
		ScheduleEntry.objects.create(
			title='Upcoming job',
			date='2026-12-31',
			time='11:00',
		).services.add(service)

		client = APIClient()
		client.force_authenticate(user=customer)
		self.assertEqual(client.get('/orders/admin-stats/').status_code, 403)

		client.force_authenticate(user=admin)
		response = client.get('/orders/admin-stats/')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data, {
			'total_orders': 5,
			'in_progress': 2,
			'completed': 2,
			'revenue': 715.0,
			'active_riders': 1,
			'total_users': User.objects.count(),
		})


class OrderPhoneNumberLookupTests(DjangoTestCase):
	def test_returns_latest_open_order_for_phone_number(self):
		suffix = uuid4().hex
		with patch('django.db.transaction.on_commit'):
			customer = User.objects.create_user(
				username=f'phone_lookup_{suffix}',
				password='testpass123',
				phone='+254711234567',
			)
		older_order = Order.objects.create(
			code=f'WW-OLD-{suffix[:16]}',
			user=customer,
			pickup_address='Older pickup',
			dropoff_address='Older dropoff',
		)
		newer_order = Order.objects.create(
			code=f'WW-NEW-{suffix[:16]}',
			user=customer,
			pickup_address='Newer pickup',
			dropoff_address='Newer dropoff',
		)
		Order.objects.filter(pk=older_order.pk).update(
			created_at=timezone.now() - timedelta(days=1)
		)
		Order.objects.create(
			code=f'WW-DONE-{suffix[:16]}',
			customer_phone='0711234567',
			status='delivered',
			pickup_address='Completed pickup',
			dropoff_address='Completed dropoff',
		)
		client = APIClient()
		client.force_authenticate(user=customer)

		for phone_number in ('0711234567', '254711234567', '+254 711 234 567'):
			with self.subTest(phone_number=phone_number):
				response = client.get(
					'/orders/phone-number/',
					{'phone_number': phone_number},
				)

				self.assertEqual(response.status_code, 200)
				self.assertEqual(response.data['code'], newer_order.code)

	def test_requires_authentication_and_phone_number(self):
		client = APIClient()
		self.assertEqual(client.get('/orders/phone-number/').status_code, 401)

		with patch('django.db.transaction.on_commit'):
			customer = User.objects.create_user(
				username=f'phone_lookup_{uuid4().hex}', password='testpass123'
			)
		client.force_authenticate(user=customer)
		response = client.get('/orders/phone-number/')
		self.assertEqual(response.status_code, 400)

	def test_normalizes_country_code_with_national_trunk_prefix(self):
		with patch('django.db.transaction.on_commit'):
			customer = User.objects.create_user(
				username=f'phone_lookup_{uuid4().hex}',
				password='testpass123',
				phone='+254711234567',
			)
		order = Order.objects.create(
			code=f'WW-2540-{uuid4().hex[:12]}',
			user=customer,
			pickup_address='Pickup',
			dropoff_address='Dropoff',
		)
		client = APIClient()
		client.force_authenticate(user=customer)

		response = client.get(
			'/orders/phone-number/',
			{'phone_number': '+254 071 123 4567'},
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['code'], order.code)


class LaundryOrderEndpointTests(DjangoTestCase):
	def setUp(self):
		suffix = uuid4().hex
		self.location = Location.objects.create(name=f'Laundry endpoint {suffix}')
		self.other_location = Location.objects.create(name=f'Other laundry {suffix}')
		with patch('django.db.transaction.on_commit'):
			self.manager = User.objects.create_user(
				username=f'laundry_manager_{suffix}',
				password='testpass123',
				role='staff',
				is_staff=True,
				service_location=self.location,
			)
			self.partner = User.objects.create_user(
				username=f'laundry_partner_{suffix}',
				password='testpass123',
				role='washer',
				service_location=self.location,
				pickup_address='Partner shop, Market Street',
			)
			self.rider = User.objects.create_user(
				username=f'laundry_rider_{suffix}',
				password='testpass123',
				role='rider',
				phone='+254711234567',
				service_location=self.location,
			)
			self.customer = User.objects.create_user(
				username=f'laundry_customer_{suffix}',
				password='testpass123',
				phone='+254700000000',
			)
		self.assigned_order = Order.objects.create(
			code=f'WW-LA-{suffix[:16]}',
			user=self.customer,
			customer_name='Laundry Customer',
			customer_phone='+254700000000',
			service_location=self.location,
			washer=self.partner,
			pickup_address='Customer pickup',
			dropoff_address='Customer delivery',
		)
		self.assigned_order.pickup_rider = self.rider
		self.assigned_order.save(update_fields=['pickup_rider'])
		self.other_order = Order.objects.create(
			code=f'WW-LB-{suffix[:16]}',
			user=self.customer,
			service_location=self.other_location,
			pickup_address='Other pickup',
			dropoff_address='Other delivery',
			price=250,
		)
		self.manager_client = APIClient()
		self.manager_client.force_authenticate(user=self.manager)
		self.rider_client = APIClient()
		self.rider_client.force_authenticate(user=self.rider)

	def test_staff_only_sees_orders_at_assigned_location(self):
		response = self.manager_client.get('/orders/laundry/')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['count'], 1)
		self.assertEqual(response.data['results'][0]['code'], self.assigned_order.code)

	def test_open_orders_are_prioritized_by_age(self):
		self.assigned_order.status = 'delivered'
		self.assigned_order.save(update_fields=['status'])
		newer_order = Order.objects.create(
			code=f'WW-LC-{uuid4().hex[:16]}',
			user=self.customer,
			service_location=self.location,
			pickup_address='Newer pickup',
			dropoff_address='Newer delivery',
		)
		older_order = Order.objects.create(
			code=f'WW-LD-{uuid4().hex[:16]}',
			user=self.customer,
			service_location=self.location,
			pickup_address='Older pickup',
			dropoff_address='Older delivery',
		)
		Order.objects.filter(pk=older_order.pk).update(
			created_at=timezone.now() - timedelta(days=2)
		)

		response = self.manager_client.get('/orders/laundry/')

		self.assertEqual(
			[order['code'] for order in response.data['results']],
			[older_order.code, newer_order.code, self.assigned_order.code],
		)

	def test_staff_cannot_open_an_order_from_another_location(self):
		response = self.manager_client.get(
			f'/orders/laundry/{self.other_order.code}/'
		)

		self.assertEqual(response.status_code, 404)

	def test_system_analytics_are_admin_only_and_include_all_locations(self):
		manager_response = self.manager_client.get('/orders/laundry/admin/')
		self.assertEqual(manager_response.status_code, 403)

		with patch('django.db.transaction.on_commit'):
			admin = User.objects.create_user(
				username=f'laundry_admin_{uuid4().hex}',
				password='testpass123',
				role='admin',
				is_staff=True,
			)
		admin_client = APIClient()
		admin_client.force_authenticate(user=admin)
		response = admin_client.get('/orders/laundry/admin/')

		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(response.data['summary']['total_orders'], 2)
		self.assertEqual(len(response.data['location_counts']), 2)
		self.assertEqual(len(response.data['daily_orders']), 14)
		self.assertIn('calendar_days', response.data)

	def test_rider_only_sees_assigned_orders_and_required_fields(self):
		response = self.rider_client.get('/orders/laundry/')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['count'], 1)
		order_data = response.data['results'][0]
		self.assertEqual(order_data['code'], self.assigned_order.code)
		self.assertEqual(order_data['customer_phone'], '+254700000000')
		self.assertEqual(order_data['pickup_address'], 'Customer pickup')
		self.assertNotIn('price', order_data)
		self.assertNotIn('payment_summary', order_data)

	def test_partner_only_sees_and_updates_its_assigned_orders(self):
		unassigned_order = Order.objects.create(
			code=f'WW-LU-{uuid4().hex[:16]}',
			user=self.customer,
			service_location=self.location,
			pickup_address='Unassigned pickup',
			dropoff_address='Unassigned delivery',
		)
		partner_client = APIClient()
		partner_client.force_authenticate(user=self.partner)

		response = partner_client.get('/orders/laundry/')
		other_order_response = partner_client.get(
			f'/orders/laundry/{unassigned_order.code}/'
		)
		update_response = partner_client.patch(
			f'/orders/laundry/{self.assigned_order.code}/',
			{'status': 'in_progress', 'description': 'Sorted for washing'},
			format='json',
		)
		restricted_update_response = partner_client.patch(
			f'/orders/laundry/{self.assigned_order.code}/',
			{'price': '1.00'},
			format='json',
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['count'], 1)
		self.assertEqual(response.data['results'][0]['code'], self.assigned_order.code)
		self.assertEqual(other_order_response.status_code, 404)
		self.assertEqual(update_response.status_code, 200, update_response.data)
		self.assertEqual(restricted_update_response.status_code, 403)
		self.assigned_order.refresh_from_db()
		self.assertEqual(self.assigned_order.status, 'in_progress')
		self.assertEqual(self.assigned_order.description, 'Sorted for washing')

	def test_admin_laundry_queue_includes_orders_from_all_locations(self):
		with patch('django.db.transaction.on_commit'):
			admin = User.objects.create_user(
				username=f'laundry_queue_admin_{uuid4().hex}',
				password='testpass123',
				role='admin',
				is_staff=True,
			)
		admin_client = APIClient()
		admin_client.force_authenticate(user=admin)

		response = admin_client.get('/orders/laundry/')

		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(response.data['count'], 2)

	def test_rider_cannot_create_or_update_orders(self):
		create_response = self.rider_client.post('/orders/laundry/', {
			'customer_name': 'New Customer',
			'customer_phone': '+254711111111',
			'pickup_address': 'Pickup',
			'dropoff_address': 'Delivery',
			'items': 1,
		}, format='json')
		update_response = self.rider_client.patch(
			f'/orders/laundry/{self.assigned_order.code}/',
			{'description': 'Changed by rider'},
			format='json',
		)

		self.assertEqual(create_response.status_code, 403)
		self.assertEqual(update_response.status_code, 403)

	def test_rider_cannot_send_customer_sms(self):
		response = self.rider_client.post(
			f'/orders/laundry/{self.assigned_order.code}/send-link/',
			{'type': 'payment'},
			format='json',
		)

		self.assertEqual(response.status_code, 403)
		rider_sms_response = self.rider_client.post(
			f'/orders/laundry/{self.assigned_order.code}/send-rider-sms/',
			{'rider_id': self.rider.id, 'task': 'pickup'},
			format='json',
		)
		self.assertEqual(rider_sms_response.status_code, 403)

	def test_staff_can_list_riders_for_their_location(self):
		response = self.manager_client.get('/orders/laundry/riders/')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data, [{
			'id': self.rider.id,
			'name': self.rider.username,
			'phone': self.rider.phone,
		}])

	def test_staff_can_send_pickup_sms_to_selected_rider(self):
		send_sms = Mock(return_value={'status': 'success', 'message': 'sent'})
		sms_service_stub = SimpleNamespace(
			AfricasTalkingSMSService=Mock(
				return_value=SimpleNamespace(send_sms=send_sms)
			)
		)
		with patch.dict('sys.modules', {'services.sms_service': sms_service_stub}):
			response = self.manager_client.post(
				f'/orders/laundry/{self.assigned_order.code}/send-rider-sms/',
				{'rider_id': self.rider.id, 'task': 'pickup'},
				format='json',
			)

		self.assertEqual(response.status_code, 200, response.data)
		send_sms.assert_called_once()
		self.assertEqual(send_sms.call_args.args[0], self.rider.phone)
		self.assertIn(
			'From: Customer pickup',
			send_sms.call_args.args[1],
		)
		self.assertIn(
			'To: Partner shop, Market Street',
			send_sms.call_args.args[1],
		)
		self.assertTrue(
			self.assigned_order.events.filter(
				event_type='laundry_rider_sms_sent',
				data__task='pickup',
				data__rider_id=self.rider.id,
			).exists()
		)
		self.assigned_order.refresh_from_db()
		self.assertEqual(self.assigned_order.pickup_rider, self.rider)
		self.assertEqual(self.assigned_order.status, 'assigned_pickup')

	def test_staff_can_assign_delivery_rider_and_promote_ready_order(self):
		self.assigned_order.status = 'ready'
		self.assigned_order.delivery_rider = None
		self.assigned_order.save(update_fields=['status', 'delivery_rider'])
		send_sms = Mock(return_value={'status': 'success', 'message': 'sent'})
		sms_service_stub = SimpleNamespace(
			AfricasTalkingSMSService=Mock(
				return_value=SimpleNamespace(send_sms=send_sms)
			)
		)
		with patch.dict('sys.modules', {'services.sms_service': sms_service_stub}):
			response = self.manager_client.post(
				f'/orders/laundry/{self.assigned_order.code}/send-rider-sms/',
				{'rider_id': self.rider.id, 'task': 'delivery'},
				format='json',
			)

		self.assertEqual(response.status_code, 200, response.data)
		self.assertIn(
			'From: Partner shop, Market Street',
			send_sms.call_args.args[1],
		)
		self.assertIn(
			'To: Customer delivery',
			send_sms.call_args.args[1],
		)
		self.assigned_order.refresh_from_db()
		self.assertEqual(self.assigned_order.delivery_rider, self.rider)
		self.assertEqual(self.assigned_order.status, 'assigned_delivery')
		self.assertEqual(response.data['order']['delivery_rider']['id'], self.rider.id)
		self.assertEqual(
			response.data['order']['laundry_location_address'],
			'Partner shop, Market Street',
		)
		self.assertTrue(
			self.assigned_order.events.filter(
				event_type='rider_assigned',
				data__task='delivery',
				data__new=self.rider.username,
			).exists()
		)

	def test_staff_cannot_send_rider_sms_outside_their_location(self):
		with patch('django.db.transaction.on_commit'):
			other_rider = User.objects.create_user(
				username=f'other_laundry_rider_{uuid4().hex}',
				password='testpass123',
				role='rider',
				phone='+254711111111',
				service_location=self.other_location,
			)
		response = self.manager_client.post(
			f'/orders/laundry/{self.assigned_order.code}/send-rider-sms/',
			{'rider_id': other_rider.id, 'task': 'delivery'},
			format='json',
		)

		self.assertEqual(response.status_code, 400)

	def test_staff_can_send_payment_link_sms_and_audit_it(self):
		send_sms = Mock(return_value={'status': 'success', 'message': 'sent'})
		sms_service_stub = SimpleNamespace(
			AfricasTalkingSMSService=Mock(
				return_value=SimpleNamespace(send_sms=send_sms)
			)
		)
		with patch.dict('sys.modules', {'services.sms_service': sms_service_stub}):
			response = self.manager_client.post(
				f'/orders/laundry/{self.assigned_order.code}/send-link/',
				{'type': 'payment'},
				format='json',
			)

		self.assertEqual(response.status_code, 200, response.data)
		send_sms.assert_called_once()
		self.assertIn(
			f'/orders/{self.assigned_order.code}',
			send_sms.call_args.args[1],
		)
		self.assertTrue(
			self.assigned_order.events.filter(
				event_type='laundry_link_sms_sent',
				data__type='payment',
			).exists()
		)

	def test_staff_can_update_order_details_and_status(self):
		response = self.manager_client.patch(
			f'/orders/laundry/{self.assigned_order.code}/',
			{
				'description': 'Keep whites separate',
				'status': 'in_progress',
			},
			format='json',
		)

		self.assertEqual(response.status_code, 200, response.data)
		self.assigned_order.refresh_from_db()
		self.assertEqual(self.assigned_order.description, 'Keep whites separate')
		self.assertEqual(self.assigned_order.status, 'in_progress')
		event = self.assigned_order.events.get(event_type='laundry_order_updated')
		self.assertIn('description', event.data['fields'])

	def test_staff_can_record_partial_cash_and_overpayment_is_rejected(self):
		self.assigned_order.price = Decimal('500.00')
		self.assigned_order.save(update_fields=['price'])

		with patch('notifications.push.queue_notification_push'):
			response = self.manager_client.post(
				f'/orders/laundry/{self.assigned_order.code}/cash-payment/',
				{'amount': '200.00'},
				format='json',
			)
			overpayment_response = self.manager_client.post(
				f'/orders/laundry/{self.assigned_order.code}/cash-payment/',
				{'amount': '300.01'},
				format='json',
			)

		self.assertEqual(response.status_code, 201, response.data)
		self.assertEqual(overpayment_response.status_code, 400)
		payment = Payment.objects.get(order=self.assigned_order, provider='cash')
		self.assertEqual(payment.amount, Decimal('200.00'))
		self.assertEqual(payment.status, Payment.STATUS_SUCCESS)
		self.assertEqual(
			response.data['order']['payment_summary']['remaining_amount'],
			300.0,
		)

	def test_staff_can_create_manual_order_for_own_location(self):
		with patch('django.db.transaction.on_commit'):
			response = self.manager_client.post('/orders/laundry/', {
				'customer_name': 'Walk-in Customer',
				'customer_phone': '+254722222222',
				'pickup_address': 'Front desk',
				'dropoff_address': 'Customer home',
				'items': 3,
				'description': 'Keep whites separate',
			}, format='json')

		self.assertEqual(response.status_code, 201, response.data)
		created_order = Order.objects.get(code=response.data['code'])
		self.assertEqual(created_order.service_location, self.location)
		self.assertEqual(created_order.created_by, self.manager)
		self.assertEqual(created_order.status, 'pending_assignment')
		self.assertTrue(
			created_order.events.filter(event_type='laundry_order_created').exists()
		)


class StaffOrderDateFilterTest(DjangoTestCase):
	def setUp(self):
		suffix = uuid4().hex
		self.location = Location.objects.create(name=f'Date filter location {suffix}')
		customer = User.objects.create_user(username=f'date_customer_{suffix}', password='testpass123')
		washer = User.objects.create_user(
			username=f'date_washer_{suffix}',
			password='testpass123',
			role='washer',
			service_location=self.location,
			is_staff=False,
		)
		self.client = APIClient()
		self.client.force_authenticate(user=washer)

		today = timezone.localdate()
		self.date_from = today - timedelta(days=3)
		self.date_to = today - timedelta(days=1)
		self.in_range_order_ids = []
		order_dates = [
			(self.date_from - timedelta(days=1), False),
			(self.date_from, True),
			(self.date_to, True),
			(today, False),
		]

		for order_date, in_range in order_dates:
			order = Order.objects.create(
				code=f'WW-DATE-{uuid4().hex[:16]}',
				user=customer,
				service_location=self.location,
				pickup_address='Date filter pickup',
				dropoff_address='Date filter dropoff',
			)
			created_at = timezone.make_aware(datetime.combine(order_date, datetime.min.time()))
			Order.objects.filter(pk=order.pk).update(created_at=created_at)
			if in_range:
				self.in_range_order_ids.append(order.id)

	def test_filters_orders_inclusive_of_both_dates(self):
		response = self.client.get('/orders/', {
			'date_from': self.date_from.isoformat(),
			'date_to': self.date_to.isoformat(),
		})

		self.assertEqual(response.status_code, 200)
		self.assertEqual(
			{order['id'] for order in response.data['results']},
			set(self.in_range_order_ids),
		)
		self.assertEqual(response.data['count'], len(self.in_range_order_ids))

	def test_rejects_invalid_date_filter(self):
		response = self.client.get('/orders/', {'date_from': 'not-a-date'})

		self.assertEqual(response.status_code, 400)


class OrderEventsEndpointTest(DjangoTestCase):
	def test_requires_authentication(self):
		response = self.client.get('/orders/events/')

		self.assertEqual(response.status_code, 401)

	def test_authenticated_user_receives_event_stream(self):
		user = User.objects.create_user(
			username=f'events_admin_{uuid4().hex}',
			password='testpass123',
			is_staff=True,
			is_superuser=True,
		)
		client = APIClient()
		client.force_authenticate(user=user)

		response = client.get('/orders/events/')

		self.assertEqual(response.status_code, 200)
		self.assertTrue(response.streaming)
		self.assertEqual(response['Content-Type'], 'text/event-stream')
		self.assertEqual(response['Cache-Control'], 'no-cache')
		self.assertEqual(response['X-Accel-Buffering'], 'no')
		response.close()


class OrderLaundryAssignmentTests(TestCase):
	def setUp(self):
		suffix = uuid4().hex
		self.location = Location.objects.create(name=f'Laundry {suffix}', region='Nairobi')
		self.order = Order.objects.create(
			code=f'WW-ASSIGN-{suffix[:20]}',
			pickup_address='Customer pickup',
			dropoff_address='Customer dropoff',
		)
		self.admin = User.objects.create_user(
			username=f'location_admin_{suffix}',
			password='testpass123',
			is_staff=True,
			is_superuser=True,
		)
		self.client = APIClient()

	def test_superuser_can_assign_order_to_active_laundry(self):
		self.client.force_authenticate(user=self.admin)

		response = self.client.post('/orders/assign-location/', {
			'order_id': self.order.id,
			'service_location_id': self.location.id,
		}, format='json')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['service_location']['id'], self.location.id)
		self.order.refresh_from_db()
		self.assertEqual(self.order.service_location, self.location)

	def test_non_superuser_cannot_assign_laundry(self):
		staff = User.objects.create_user(
			username=f'regular_staff_{uuid4().hex}',
			password='testpass123',
			is_staff=True,
			service_location=self.location,
		)
		self.client.force_authenticate(user=staff)

		response = self.client.post('/orders/assign-location/', {
			'order_id': self.order.id,
			'service_location_id': self.location.id,
		}, format='json')

		self.assertEqual(response.status_code, 403)
		self.order.refresh_from_db()
		self.assertIsNone(self.order.service_location)

	def test_inactive_laundry_cannot_be_assigned(self):
		self.location.is_active = False
		self.location.save(update_fields=['is_active'])
		self.client.force_authenticate(user=self.admin)

		response = self.client.post('/orders/assign-location/', {
			'order_id': self.order.id,
			'service_location_id': self.location.id,
		}, format='json')

		self.assertEqual(response.status_code, 404)
		self.order.refresh_from_db()
		self.assertIsNone(self.order.service_location)


class OrderCodeSecurityTest(TestCase):
	def test_new_orders_receive_short_grouped_alphanumeric_codes(self):
		first_order = Order.objects.create(
			pickup_address='Pickup',
			dropoff_address='Dropoff',
		)
		second_order = Order.objects.create(
			pickup_address='Pickup',
			dropoff_address='Dropoff',
		)

		self.assertRegex(first_order.code, r'^WW-[A-Z0-9]{3}-[A-Z0-9]{3}-[A-Z0-9]{3}$')
		self.assertRegex(second_order.code, r'^WW-[A-Z0-9]{3}-[A-Z0-9]{3}-[A-Z0-9]{3}$')
		self.assertNotEqual(first_order.code, second_order.code)
		from .serializers import OrderCreateSerializer
		self.assertEqual(OrderCreateSerializer(first_order).data['code'], first_order.code)

	def test_customer_cannot_look_up_another_customers_order_by_code(self):
		suffix = uuid4().hex
		owner = User.objects.create_user(username=f'order_owner_{suffix}', password='testpass123')
		other_customer = User.objects.create_user(username=f'other_customer_{suffix}', password='testpass123')
		order = Order.objects.create(
			user=owner,
			code=f'WW-PRIVATE-{suffix[:16]}',
			pickup_address='Pickup',
			dropoff_address='Dropoff',
		)

		client = APIClient()
		client.force_authenticate(user=other_customer)
		response = client.get(f'/orders/?code={order.code}')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['count'], 0)


class OrderReviewTests(DjangoTestCase):
	def setUp(self):
		suffix = uuid4().hex
		self.customer = User.objects.create_user(username=f'review_customer_{suffix}', password='testpass123')
		self.other_customer = User.objects.create_user(username=f'other_reviewer_{suffix}', password='testpass123')
		self.order = Order.objects.create(
			user=self.customer,
			code=f'WW-REVIEW-{suffix[:16]}',
			status='delivered',
			pickup_address='Pickup',
			dropoff_address='Dropoff',
		)
		self.client = APIClient()
		self.client.force_authenticate(user=self.customer)

	def test_customer_can_create_and_update_delivered_order_review(self):
		url = f'/orders/{self.order.code}/review/'
		response = self.client.post(url, {'rating': 5, 'feedback': 'Great service'}, format='json')
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['rating'], 5)
		self.assertEqual(OrderReview.objects.get(order=self.order).customer, self.customer)

		response = self.client.post(url, {'rating': 4, 'feedback': ''}, format='json')
		self.assertEqual(response.status_code, 200)
		self.assertEqual(OrderReview.objects.filter(order=self.order).count(), 1)
		self.assertEqual(response.data['rating'], 4)

	def test_customer_can_load_existing_review(self):
		OrderReview.objects.create(order=self.order, customer=self.customer, rating=3)
		response = self.client.get(f'/orders/{self.order.code}/review/')
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['rating'], 3)

	def test_review_requires_delivered_order_and_valid_rating(self):
		self.order.status = 'ready'
		self.order.save(update_fields=['status'])
		url = f'/orders/{self.order.code}/review/'
		self.assertEqual(self.client.get(url).status_code, 400)

		self.order.status = 'delivered'
		self.order.save(update_fields=['status'])
		response = self.client.post(url, {'rating': 6}, format='json')
		self.assertEqual(response.status_code, 400)

	def test_other_customer_cannot_read_or_submit_review(self):
		self.client.force_authenticate(user=self.other_customer)
		url = f'/orders/{self.order.code}/review/'
		self.assertEqual(self.client.get(url).status_code, 404)
		self.assertEqual(self.client.post(url, {'rating': 5}, format='json').status_code, 404)


class PartnerOrderOnboardingTests(DjangoTestCase):
	def setUp(self):
		user_count_signal = patch('users.signals.transaction.on_commit')
		user_count_signal.start()
		self.addCleanup(user_count_signal.stop)
		suffix = uuid4().hex
		self.location = Location.objects.create(name=f'Partner location {suffix}')
		self.partner = User.objects.create_user(
			username=f'partner_{suffix}',
			password='testpass123',
			role='washer',
			staff_type='washer',
			service_location=self.location,
			business_name='Partner Laundry',
		)
		self.service = Service.objects.create(name=f'Partner wash {suffix}', price='100.00')
		self.client = APIClient()
		self.payload = {
			'customer_name': 'Guest Customer',
			'customer_phone': '0712345678',
			'services': [self.service.id],
			'service_quantities': [{'service_id': self.service.id, 'quantity': 1}],
			'items': 1,
			'price': '100.00',
			'pickup_address': 'Partner Laundry',
			'dropoff_address': 'Customer collection',
		}

	def test_partner_creation_requires_an_approved_partner_account(self):
		self.assertEqual(
			self.client.post('/orders/partner-create/', self.payload, format='json').status_code,
			401,
		)

		customer = User.objects.create_user(
			username=f'customer_{uuid4().hex}',
			password='testpass123',
			service_location=self.location,
		)
		self.client.force_authenticate(user=customer)
		self.assertEqual(
			self.client.post('/orders/partner-create/', self.payload, format='json').status_code,
			403,
		)

	def test_partner_order_is_guest_owned_and_sms_contains_tracking_url(self):
		send_sms = Mock(return_value={
			'status': 'success',
			'message': 'SMS sent successfully',
		})
		sms_service_stub = SimpleNamespace(
			AfricasTalkingSMSService=Mock(return_value=SimpleNamespace(send_sms=send_sms))
		)
		self.client.force_authenticate(user=self.partner)

		with patch.dict('sys.modules', {'services.sms_service': sms_service_stub}):
			response = self.client.post('/orders/partner-create/', self.payload, format='json')

		self.assertEqual(response.status_code, 201)
		order = Order.objects.get(code=response.data['order']['code'])
		self.assertEqual(order.order_type, 'partner')
		self.assertIsNone(order.user)
		self.assertEqual(order.created_by, self.partner)
		self.assertEqual(order.service_location, self.location)
		self.assertEqual(order.status, 'pending_assignment')
		self.assertTrue(response.data['sms']['success'])
		self.assertIn(order.code, response.data['tracking_url'])
		send_sms.assert_called_once()
		message = send_sms.call_args.args[1]
		self.assertIn('Wildwash Home Services', message)
		self.assertIn(f'Customer: {order.customer_name}', message)
		self.assertIn(f'Phone: {order.customer_phone}', message)
		self.assertIn('Address: Partner Laundry', message)
		self.assertIn(response.data['tracking_url'], message)

		order_list = self.client.get('/orders/')
		self.assertEqual(order_list.status_code, 200)
		listed_order = next(item for item in order_list.data['results'] if item['code'] == order.code)
		self.assertEqual(listed_order['created_by']['username'], self.partner.username)

	def test_guest_tracking_includes_customer_details_and_location(self):
		order = Order.objects.create(
			code=f'WW-TRACK-{uuid4().hex[:16]}',
			order_type='partner',
			customer_name='Guest Customer',
			customer_phone='0712345678',
			service_location=self.location,
			pickup_address='Partner Laundry',
			dropoff_address='Customer collection',
		)

		response = self.client.get(f'/orders/{order.code}/track/')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['code'], order.code)
		self.assertEqual(response.data['customer_name'], order.customer_name)
		self.assertEqual(response.data['customer_phone'], order.customer_phone)
		self.assertEqual(response.data['address'], 'Partner Laundry')
		self.assertEqual(response.data['service_location'], self.location.name)
		self.assertNotIn('pickup_address', response.data)

	def test_order_tracking_requires_owner_and_returns_normal_order_details(self):
		customer = User.objects.create_user(
			username=f'tracking_customer_{uuid4().hex}',
			password='testpass123',
		)
		order = Order.objects.create(
			code=f'WW-TRACK-{uuid4().hex[:16]}',
			user=customer,
			service_location=self.location,
			pickup_address='Customer address',
			dropoff_address='Laundry address',
		)

		anonymous_response = self.client.get(f'/orders/{order.code}/track/')
		self.client.force_authenticate(user=customer)
		owner_response = self.client.get(f'/orders/{order.code}/track/')

		self.assertEqual(anonymous_response.status_code, 404)
		self.assertEqual(owner_response.status_code, 200)
		self.assertEqual(owner_response.data['code'], order.code)
		self.assertEqual(owner_response.data['service_location']['name'], self.location.name)

	def test_guest_can_check_partner_payment_status(self):
		order = Order.objects.create(
			code=f'WW-STATUS-{uuid4().hex[:16]}',
			order_type='partner',
			customer_name='Guest Customer',
			customer_phone='0712345678',
			pickup_address='Partner Laundry',
			dropoff_address='Customer collection',
			price='100.00',
		)

		response = self.client.get(f'/orders/{order.code}/payment-status/')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['status'], 'pending')
		self.assertEqual(response.data['payment_summary']['payable_amount'], 100.0)

	def test_guest_can_start_mpesa_payment_for_customer_order(self):
		customer = User.objects.create_user(
			username=f'customer_{uuid4().hex}',
			password='testpass123',
		)
		order = Order.objects.create(
			code=f'WW-GUEST-PAY-{uuid4().hex[:16]}',
			user=customer,
			pickup_address='Customer pickup',
			dropoff_address='Customer dropoff',
			price='100.00',
		)
		payload = {
			'amount': 100,
			'phone': '0711111111',
			'order_id': order.code,
		}
		summary_response = self.client.get(f'/orders/{order.code}/checkout-summary/')
		self.assertEqual(summary_response.status_code, 200)
		self.assertEqual(summary_response.data['payment_summary']['payable_amount'], 100.0)
		self.assertEqual(set(summary_response.data.keys()), {'payment_summary'})

		with (
			patch('payments.views.settings.MPESA_CONSUMER_KEY', 'consumer-key'),
			patch('payments.views.settings.MPESA_CONSUMER_SECRET', 'consumer-secret'),
			patch('payments.views.MpesaSTKPushView._get_access_token', return_value='access-token'),
			patch(
				'payments.views.MpesaSTKPushView._initiate_stk_push',
				return_value={'CheckoutRequestID': 'guest-checkout-request'},
			),
		):
			response = self.client.post('/payments/mpesa/stk-push/', payload, format='json')

		self.assertEqual(response.status_code, 200)
		payment = Payment.objects.get(order=order)
		self.assertEqual(payment.phone_number, payload['phone'])

		status_response = self.client.get(f'/orders/{order.code}/payment-status/')
		self.assertEqual(status_response.status_code, 200)
		self.assertEqual(status_response.data['order_id'], order.code)

	def test_guest_can_start_mpesa_payment_with_an_unregistered_partner_phone(self):
		order = Order.objects.create(
			code=f'WW-PAY-{uuid4().hex[:16]}',
			order_type='partner',
			customer_name='Guest Customer',
			customer_phone='0712345678',
			pickup_address='Partner Laundry',
			dropoff_address='Customer collection',
			price='100.00',
		)
		payload = {
			'amount': 100,
			'phone': '0711111111',
			'order_id': order.code,
		}

		with (
			patch('payments.views.settings.MPESA_CONSUMER_KEY', 'consumer-key'),
			patch('payments.views.settings.MPESA_CONSUMER_SECRET', 'consumer-secret'),
			patch('payments.views.MpesaSTKPushView._get_access_token', return_value='access-token'),
			patch(
				'payments.views.MpesaSTKPushView._initiate_stk_push',
				return_value={'CheckoutRequestID': 'checkout-request'},
			),
		):
			response = self.client.post('/payments/mpesa/stk-push/', payload, format='json')

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.data['order_id'], order.code)
		self.assertEqual(Payment.objects.filter(order=order).get().phone_number, payload['phone'])

	def test_paid_partner_order_sends_one_rating_sms_and_allows_guest_review(self):
		send_sms = Mock(return_value={
			'status': 'success',
			'message': 'SMS sent successfully',
		})
		sms_service_stub = SimpleNamespace(
			AfricasTalkingSMSService=Mock(return_value=SimpleNamespace(send_sms=send_sms))
		)
		order = Order.objects.create(
			code=f'WW-PAID-{uuid4().hex[:16]}',
			order_type='partner',
			customer_name='Guest Customer',
			customer_phone='0712345678',
			pickup_address='Partner Laundry',
			dropoff_address='Customer collection',
			washer_price='100.00',
			washed_at=timezone.now(),
		)
		with patch.dict('sys.modules', {'services.sms_service': sms_service_stub}):
			payment = Payment.objects.create(
				order=order,
				amount='100.00',
				phone_number='0712345678',
				status=Payment.STATUS_SUCCESS,
			)

		order.refresh_from_db()
		self.assertIsNotNone(order.partner_paid_sms_sent_at)
		self.assertIn('/rating', send_sms.call_args.args[1])
		payment.save()
		self.assertEqual(send_sms.call_count, 1)

		response = self.client.post(
			f'/orders/{order.code}/rating/',
			{'rating': 5, 'feedback': 'Great service'},
			format='json',
		)
		self.assertEqual(response.status_code, 200)
		self.assertIsNone(OrderReview.objects.get(order=order).customer)

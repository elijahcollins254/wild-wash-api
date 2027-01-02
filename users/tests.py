import io
import tempfile
from types import ModuleType
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.test import TestCase
from django.contrib.auth import get_user_model
from django.db import transaction
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image
from typing import Any, cast
from unittest.mock import patch
from rest_framework.test import APIClient, APITestCase
from rest_framework import status
from rest_framework.reverse import reverse
from rest_framework.authtoken.models import Token
from django.test import override_settings
from orders.models import Order, OrderReview

from .models import (
	CartAddEvent,
	DataDeletionRequest,
	EmployeeHandbookAcknowledgement,
	HandbookEntry,
	KycSubmission,
	PartnerApplication,
	ActivityLog,
	UserRoleGrant,
)
from services.models import Service, ServiceCategory
from .events import USER_COUNT_GROUP
from .storage import kyc_storage
from notifications.models import PushDevice


User = get_user_model()


class EmployeeHandbookAcknowledgementApiTests(APITestCase):
	def setUp(self):
		original_on_commit = transaction.on_commit
		on_commit_patcher = patch(
			"django.db.transaction.on_commit",
			side_effect=lambda callback, using=None, robust=False: original_on_commit(
				callback,
				using=using,
			),
		)
		on_commit_patcher.start()
		self.addCleanup(on_commit_patcher.stop)
		self.staff = User.objects.create_user(
			username="handbook_staff",
			password="StrongPass123",
			role="washer",
			is_staff=True,
		)
		self.url = reverse("employee-handbook-acknowledgement")
		self.client.force_authenticate(user=self.staff)
		self.handbook_version = self.client.get(self.url).data["handbook_version"]

	def test_staff_can_sign_once_and_read_the_saved_acknowledgement(self):
		response = cast(Any, self.client.post(
			self.url,
			{
				"signature_name": "  Alex Employee  ",
				"handbook_version": self.handbook_version,
			},
			format="json",
		))

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(response.data["signature_name"], "Alex Employee")
		self.assertEqual(
			response.data["handbook_version"],
			EmployeeHandbookAcknowledgement.objects.get(user=self.staff).handbook_version,
		)
		self.assertTrue(EmployeeHandbookAcknowledgement.objects.filter(user=self.staff).exists())

		repeated_response = cast(Any, self.client.post(
			self.url,
			{
				"signature_name": "Changed Name",
				"handbook_version": self.handbook_version,
			},
			format="json",
		))
		self.assertEqual(repeated_response.status_code, status.HTTP_200_OK)
		self.assertEqual(repeated_response.data["signature_name"], "Alex Employee")

		read_response = cast(Any, self.client.get(self.url))
		self.assertEqual(read_response.status_code, status.HTTP_200_OK)
		self.assertTrue(read_response.data["acknowledged"])
		self.assertEqual(read_response.data["signed_at"], response.data["signed_at"])
		self.assertTrue(
			EmployeeHandbookAcknowledgement.objects.get(user=self.staff).handbook_snapshot
		)

	def test_non_staff_cannot_read_or_submit_an_acknowledgement(self):
		customer = User.objects.create_user(username="handbook_customer", password="StrongPass123")
		self.client.force_authenticate(user=customer)

		self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)
		self.assertEqual(
			self.client.post(self.url, {"signature_name": "Customer"}, format="json").status_code,
			status.HTTP_403_FORBIDDEN,
		)

	def test_signature_name_must_not_be_blank(self):
		response = cast(Any, self.client.post(
			self.url,
			{
				"signature_name": "  ",
				"handbook_version": self.handbook_version,
			},
			format="json",
		))

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertFalse(EmployeeHandbookAcknowledgement.objects.filter(user=self.staff).exists())

	def test_stale_handbook_version_cannot_be_signed(self):
		from .models import HandbookEntry

		HandbookEntry.objects.create(
			category="Safety",
			title="New procedure",
			content="This is a new published version.",
			is_published=True,
		)
		response = cast(Any, self.client.post(
			self.url,
			{
				"signature_name": "Alex Employee",
				"handbook_version": self.handbook_version,
			},
			format="json",
		))

		self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
		self.assertFalse(EmployeeHandbookAcknowledgement.objects.filter(user=self.staff).exists())

	def test_endpoint_requires_authentication(self):
		self.client.force_authenticate(user=None)

		self.assertEqual(self.client.get(self.url).status_code, status.HTTP_401_UNAUTHORIZED)

	def test_staff_only_sees_published_handbook_entries(self):
		HandbookEntry.objects.create(
			category="Customer care",
			title="Published procedure",
			content="Follow the approved process.",
			is_published=True,
		)
		HandbookEntry.objects.create(
			category="Customer care",
			title="Draft procedure",
			content="This is still being reviewed.",
			is_published=False,
		)

		response = cast(Any, self.client.get(reverse("handbook-entry-list")))

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		titles = [entry["title"] for entry in response.data]
		self.assertIn("Published procedure", titles)
		self.assertNotIn("Draft procedure", titles)

	def test_admin_can_create_a_draft_and_regular_staff_cannot_edit_handbook(self):
		admin = User.objects.create_user(username="handbook_admin", password="StrongPass123", role="admin")
		self.client.force_authenticate(user=admin)
		url = reverse("handbook-entry-list")
		response = cast(Any, self.client.post(
			url,
			{
				"category": "Safety",
				"title": "New procedure",
				"summary": "",
				"content": "Review this draft.",
				"display_order": 1,
				"is_published": False,
			},
			format="json",
		))
		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		self.assertFalse(response.data["is_published"])

		self.client.force_authenticate(user=self.staff)
		self.assertEqual(
			self.client.post(url, {"category": "Safety", "title": "Forbidden", "content": "x"}, format="json").status_code,
			status.HTTP_403_FORBIDDEN,
		)

	def test_published_changes_require_a_new_acknowledgement(self):
		entry = HandbookEntry.objects.create(
			category="Safety",
			title="Published procedure",
			content="First version.",
			is_published=True,
		)
		first_signature = cast(Any, self.client.post(
			self.url,
			{
				"signature_name": "Alex Employee",
				"handbook_version": self.client.get(self.url).data["handbook_version"],
			},
			format="json",
		))
		self.assertEqual(first_signature.status_code, status.HTTP_201_CREATED)

		entry.content = "Updated version."
		entry.save()
		status_response = cast(Any, self.client.get(self.url))

		self.assertEqual(status_response.status_code, status.HTTP_200_OK)
		self.assertFalse(status_response.data["acknowledged"])
		self.assertNotEqual(
			status_response.data["handbook_version"],
			first_signature.data["handbook_version"],
		)


def id_image_upload(name="id.jpg", image_format="JPEG"):
	buffer = io.BytesIO()
	Image.new("RGB", (4, 4), (32, 64, 96)).save(buffer, format=image_format)
	mime_type = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "BMP": "image/bmp"}[image_format]
	return SimpleUploadedFile(name, buffer.getvalue(), content_type=mime_type)


class LogoutAllDevicesApiTests(APITestCase):
	def setUp(self):
		original_on_commit = transaction.on_commit
		on_commit_patcher = patch(
			"django.db.transaction.on_commit",
			side_effect=lambda callback, using=None, robust=False: original_on_commit(
				callback,
				using=using,
			),
		)
		on_commit_patcher.start()
		self.addCleanup(on_commit_patcher.stop)
		self.user = User.objects.create_user(username='logout_all_user', password='StrongPass123')
		self.token = Token.objects.create(user=self.user)
		self.url = reverse('logout-all')
		self.api_client = APIClient()
		self.api_client.credentials(HTTP_AUTHORIZATION=f'Token {self.token.key}')

	def test_logout_all_revokes_the_api_token_and_push_devices(self):
		push_device = PushDevice.objects.create(
			user=self.user,
			token='ExpoPushToken[logout_all_test_device]',
			platform='android',
		)

		response = cast(Any, self.api_client.post(self.url, {}, format='json'))

		self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
		self.assertFalse(Token.objects.filter(user=self.user).exists())
		push_device.refresh_from_db()
		self.assertFalse(push_device.is_active)
		self.assertTrue(ActivityLog.objects.filter(
			user=self.user,
			action='logout',
			description='User logged out of all devices',
		).exists())

		protected_response = cast(Any, self.api_client.get(reverse('user-profile')))
		self.assertEqual(protected_response.status_code, status.HTTP_401_UNAUTHORIZED)

	def test_logout_all_requires_authentication(self):
		response = cast(Any, APIClient().post(self.url, {}, format='json'))

		self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
		self.assertTrue(Token.objects.filter(user=self.user).exists())

	def test_user_can_sign_in_again_after_logout_all(self):
		self.api_client.post(self.url, {}, format='json')

		sms_service = ModuleType('services.sms_service')
		setattr(sms_service, 'format_phone_number', lambda phone: phone)
		with patch.dict('sys.modules', {'services.sms_service': sms_service}):
			login_response = cast(Any, APIClient().post(
				reverse('login'),
				{'username': self.user.username, 'password': 'StrongPass123'},
				format='json',
			))

		self.assertEqual(login_response.status_code, status.HTTP_200_OK)
		self.assertNotEqual(login_response.data['token'], self.token.key)
		new_client = APIClient()
		new_client.credentials(HTTP_AUTHORIZATION=f"Token {login_response.data['token']}")
		profile_response = cast(Any, new_client.get(reverse('user-profile')))
		self.assertEqual(profile_response.status_code, status.HTTP_200_OK)


class PublicUserCountApiTests(APITestCase):
	def test_public_count_returns_the_backend_user_count(self):
		User.objects.create_user(username='trusted_count_user', password='StrongPass123')

		response = self.client.get('/users/count/')

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data['count'], User.objects.count())

	def test_count_events_endpoint_returns_a_public_sse_stream(self):
		response = self.client.get('/users/count/events/')

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response['Content-Type'], 'text/event-stream')
		self.assertEqual(response['Cache-Control'], 'no-cache, no-transform')
		self.assertEqual(response['X-Accel-Buffering'], 'no')
		response.close()

	def test_new_user_creation_broadcasts_an_updated_count(self):
		channel_layer = get_channel_layer()
		channel_name = async_to_sync(channel_layer.new_channel)('test-user-count')
		async_to_sync(channel_layer.group_add)(USER_COUNT_GROUP, channel_name)

		try:
			with self.captureOnCommitCallbacks(execute=True):
				User.objects.create_user(
					username='trusted_count_signup',
					password='StrongPass123',
				)

			event = async_to_sync(channel_layer.receive)(channel_name)

			self.assertEqual(event['type'], 'users.count_changed')
			self.assertEqual(event['user_count'], User.objects.count())
		finally:
			async_to_sync(channel_layer.group_discard)(USER_COUNT_GROUP, channel_name)


class CartAddEventsApiTests(APITestCase):
	def setUp(self):
		original_on_commit = transaction.on_commit
		on_commit_patcher = patch(
			"django.db.transaction.on_commit",
			side_effect=lambda callback, using=None, robust=False: original_on_commit(
				callback,
				using=using,
			),
		)
		on_commit_patcher.start()
		self.addCleanup(on_commit_patcher.stop)
		self.user = User.objects.create_user(username="cart_customer", password="StrongPass123")
		self.category, _ = ServiceCategory.objects.get_or_create(
			slug="laundry",
			defaults={"name": "Laundry"},
		)
		self.service = Service.objects.create(
			name="Standard Wash",
			category=self.category,
			price="500.00",
		)
		self.url = reverse("cart-add-events")

	def test_cart_add_events_require_authentication(self):
		response = cast(Any, self.client.post(self.url, {
			"events": [{"event_id": "event-1", "service_id": self.service.id}],
		}, format="json"))

		self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
		self.assertFalse(CartAddEvent.objects.exists())

	def test_authenticated_cart_add_event_is_saved_with_server_service_name(self):
		self.client.force_authenticate(user=self.user)

		response = cast(Any, self.client.post(self.url, {
			"events": [{"event_id": "event-1", "service_id": self.service.id}],
		}, format="json"))

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		event = CartAddEvent.objects.get()
		self.assertEqual(event.user, self.user)
		self.assertEqual(event.service_id, self.service.id)
		self.assertEqual(event.service_name, self.service.name)

	def test_retried_event_is_not_saved_twice(self):
		self.client.force_authenticate(user=self.user)
		payload = {"events": [{"event_id": "event-1", "service_id": self.service.id}]}

		first_response = cast(Any, self.client.post(self.url, payload, format="json"))
		second_response = cast(Any, self.client.post(self.url, payload, format="json"))

		self.assertEqual(first_response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(second_response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(CartAddEvent.objects.count(), 1)

	def test_same_event_id_is_scoped_to_the_authenticated_user(self):
		other_user = User.objects.create_user(username="other_cart_customer", password="StrongPass123")
		self.client.force_authenticate(user=self.user)
		payload = {"events": [{"event_id": "event-1", "service_id": self.service.id}]}
		first_response = cast(Any, self.client.post(self.url, payload, format="json"))

		self.client.force_authenticate(user=other_user)
		second_response = cast(Any, self.client.post(self.url, payload, format="json"))

		self.assertEqual(first_response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(second_response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(CartAddEvent.objects.count(), 2)

	def test_unknown_service_is_rejected(self):
		self.client.force_authenticate(user=self.user)

		response = cast(Any, self.client.post(self.url, {
			"events": [{"event_id": "event-1", "service_id": self.service.id + 100}],
		}, format="json"))

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertFalse(CartAddEvent.objects.exists())


class DataDeletionRequestApiTests(APITestCase):
	def setUp(self):
		self.user = User.objects.create_user(
			username='requester',
			email='requester@example.com',
			phone='0712345678',
			password='StrongPass123',
		)
		self.api_client = APIClient()
		self.url = reverse('deletion-request-create')

	def test_request_requires_authentication(self):
		response = cast(Any, self.api_client.post(self.url, {'request_type': 'account'}, format='json'))

		self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
		self.assertEqual(DataDeletionRequest.objects.count(), 0)

	def test_authenticated_account_deletion_request_is_recorded(self):
		self.api_client.force_authenticate(user=self.user)

		response = cast(Any, self.api_client.post(self.url, {'request_type': 'account'}, format='json'))

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		request_record = DataDeletionRequest.objects.get()
		self.assertEqual(request_record.user, self.user)
		self.assertEqual(request_record.account_email, self.user.email)
		self.assertEqual(request_record.account_phone, getattr(self.user, 'phone'))
		self.assertEqual(request_record.status, 'pending')

	def test_selected_data_request_requires_details(self):
		self.api_client.force_authenticate(user=self.user)

		response = cast(Any, self.api_client.post(self.url, {'request_type': 'data'}, format='json'))

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertFalse(DataDeletionRequest.objects.exists())

	def test_regular_user_cannot_use_generic_user_delete_endpoint(self):
		target_user = User.objects.create_user(username='target', password='StrongPass123')
		self.api_client.force_authenticate(user=self.user)

		response = cast(Any, self.api_client.delete(reverse('user-detail', kwargs={'pk': target_user.pk})))

		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
		self.assertTrue(User.objects.filter(pk=target_user.pk).exists())


class MobileGoogleAuthApiTests(APITestCase):
	def setUp(self):
		self.api_client = APIClient()
		self.url = reverse('google-auth-mobile')

	@override_settings(GOOGLE_OAUTH_CLIENT_IDS=('wildwash-mobile-client',))
	@patch('users.views.google_id_token.verify_oauth2_token')
	def test_valid_google_token_creates_user_and_returns_api_token(self, mock_verify):
		mock_verify.return_value = {
			'aud': 'wildwash-mobile-client',
			'email_verified': 'true',
			'email': 'newuser@example.com',
			'name': 'New User',
			'sub': 'google-subject',
		}

		response = cast(Any, self.api_client.post(self.url, {'id_token': 'signed-id-token'}, format='json'))

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertEqual(response.data['user']['email'], 'newuser@example.com')
		self.assertTrue(response.data['token'])
		self.assertTrue(User.objects.filter(email='newuser@example.com').exists())
		mock_verify.assert_called_once()

	@override_settings(GOOGLE_OAUTH_CLIENT_IDS=('wildwash-mobile-client',))
	@patch('users.views.google_id_token.verify_oauth2_token')
	def test_token_for_another_client_is_rejected(self, mock_verify):
		mock_verify.return_value = {
			'aud': 'another-client',
			'email_verified': 'true',
			'email': 'attacker@example.com',
			'sub': 'google-subject',
		}

		response = cast(Any, self.api_client.post(self.url, {'id_token': 'signed-id-token'}, format='json'))

		self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
		self.assertFalse(User.objects.filter(email='attacker@example.com').exists())

	def test_missing_id_token_is_rejected(self):
		response = cast(Any, self.api_client.post(self.url, {}, format='json'))

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class RegistrationPhoneValidationTests(APITestCase):
	def test_registration_accepts_kenyan_01_number_and_normalizes_it(self):
		response = self.client.post('/users/register/', {
			'username': 'kenya_phone_user',
			'phone': '0116629591',
			'password': 'StrongPass123',
		}, format='json')

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(response.data['phone'], '+254116629591')
		self.assertEqual(User.objects.get(username='kenya_phone_user').phone, '+254116629591')

	def test_registration_rejects_an_existing_phone_in_another_format(self):
		User.objects.create_user(
			username='existing_phone_user',
			phone='+254116629591',
			password='StrongPass123',
		)

		response = self.client.post('/users/register/', {
			'username': 'duplicate_phone_user',
			'phone': '0116629591',
			'password': 'StrongPass123',
		}, format='json')

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn('phone', response.data)
		self.assertFalse(User.objects.filter(username='duplicate_phone_user').exists())


class UserProfilePatchTests(APITestCase):
	def test_profile_returns_primary_and_additional_roles(self):
		user = User.objects.create_user(
			username='multi_role_profile',
			password='StrongPass123',
			role='admin',
		)
		UserRoleGrant.objects.create(user=user, role='rider')
		self.client.force_authenticate(user=user)

		response = self.client.get('/users/me/')

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		self.assertCountEqual(response.data['roles'], ['admin', 'rider'])

	def test_partial_update_handles_null_profile_fields(self):
		user = User.objects.create_user(username='profile_patch_user', password='StrongPass123')
		self.client.force_authenticate(user=user)

		response = self.client.patch('/users/me/', {'first_name': 'Alex'}, format='json')

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		user.refresh_from_db()
		self.assertEqual(user.first_name, 'Alex')
		self.assertFalse(user.profile_complete)

	def test_profile_update_rejects_another_users_phone(self):
		user = User.objects.create_user(username='profile_patch_user', password='StrongPass123')
		User.objects.create_user(
			username='phone_owner',
			phone='0712345678',
			password='StrongPass123',
		)
		self.client.force_authenticate(user=user)

		response = self.client.patch('/users/me/', {'phone': '0712345678'}, format='json')

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn('phone', response.data)
		user.refresh_from_db()
		self.assertIsNone(user.phone)

	def test_profile_patch_cannot_grant_staff_role(self):
		user = User.objects.create_user(username='partner_applicant', password='StrongPass123')
		self.client.force_authenticate(user=user)

		response = self.client.patch(
			'/users/me/',
			{'role': 'washer', 'roles': ['customer', 'washer'], 'staff_type': 'washer'},
			format='json',
		)

		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
		user.refresh_from_db()
		self.assertEqual(user.role, 'customer')
		self.assertEqual(user.staff_type, 'general')

	def test_profile_patch_accepts_unchanged_access_fields(self):
		user = User.objects.create_user(
			username='profile_access_fields',
			password='StrongPass123',
			role='admin',
		)
		UserRoleGrant.objects.create(user=user, role='rider')
		self.client.force_authenticate(user=user)

		response = self.client.patch(
			'/users/me/',
			{
				'first_name': 'Alex',
				'role': user.role,
				'roles': user.roles,
				'staff_type': user.staff_type,
				'is_staff': user.is_staff,
				'is_superuser': user.is_superuser,
			},
			format='json',
		)

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		user.refresh_from_db()
		self.assertEqual(user.first_name, 'Alex')
		self.assertCountEqual(user.roles, ['admin', 'rider'])

	def test_user_endpoint_does_not_allow_applicant_to_change_own_role(self):
		user = User.objects.create_user(username='partner_user_update', password='StrongPass123')
		self.client.force_authenticate(user=user)

		response = self.client.patch(
			f'/users/users/{user.id}/',
			{'role': 'washer', 'staff_type': 'washer'},
			format='json',
		)

		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
		user.refresh_from_db()
		self.assertEqual(user.role, 'customer')


class KycStorageTests(TestCase):
	@override_settings(KYC_S3_BUCKET_NAME="private-kyc-test", KYC_S3_REGION_NAME="eu-north-1")
	@patch("storages.backends.s3.S3Storage")
	def test_configures_private_encrypted_s3_storage(self, s3_storage):
		kyc_storage()

		s3_storage.assert_called_once_with(
			bucket_name="private-kyc-test",
			region_name="eu-north-1",
			default_acl=None,
			file_overwrite=False,
			object_parameters={"ServerSideEncryption": "AES256"},
			querystring_auth=True,
			querystring_expire=300,
		)


class PartnerApplicationApiTests(APITestCase):
	def setUp(self):
		self._storage_directory = tempfile.TemporaryDirectory()
		self._original_image_storages = (
			KycSubmission._meta.get_field("front_image").storage,
			KycSubmission._meta.get_field("back_image").storage,
		)
		test_storage = FileSystemStorage(location=self._storage_directory.name)
		KycSubmission._meta.get_field("front_image").storage = test_storage
		KycSubmission._meta.get_field("back_image").storage = test_storage
		self.user = User.objects.create_user(username='partner_applicant', password='StrongPass123')
		self.client.force_authenticate(user=self.user)
		self.application_data = {
			'first_name': 'Alex',
			'last_name': 'Kimani',
			'phone': '0712345678',
			'email': 'alex@example.com',
			'business_name': 'Fresh Fold',
			'business_type': 'Laundry shop',
			'location': 'Westlands',
			'pickup_address': 'Market Street',
			'service_area': 'Westlands and Parklands',
			'machine_count': 3,
			'pickup_latitude': '-1.267000',
			'pickup_longitude': '36.810000',
		}

	def tearDown(self):
		KycSubmission._meta.get_field("front_image").storage = self._original_image_storages[0]
		KycSubmission._meta.get_field("back_image").storage = self._original_image_storages[1]
		self._storage_directory.cleanup()
		super().tearDown()

	def submit_application(self, data=None):
		payload = {
			**self.application_data,
			"id_front_image": id_image_upload(),
			"id_back_image": id_image_upload("id-back.jpg"),
		}
		if data:
			payload.update(data)
		return self.client.post('/users/partner-applications/', payload, format='multipart')

	def test_authenticated_user_can_submit_one_application(self):
		response = self.submit_application()

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(response.data['status'], 'pending')
		self.assertEqual(response.data['business_name'], 'Fresh Fold')
		self.assertEqual(response.data['user'], self.user.id)
		self.assertEqual(response.data['kyc_status'], 'pending')
		self.assertNotIn('id_front_image', response.data)
		submission = KycSubmission.objects.get(partner_application_id=response.data['id'])
		self.assertTrue(submission.front_image.name.startswith(f'kyc/partner/{self.user.id}/'))
		self.assertTrue(submission.back_image.name.startswith(f'kyc/partner/{self.user.id}/'))
		self.user.refresh_from_db()
		self.assertEqual(self.user.role, 'customer')

		duplicate_response = self.submit_application()
		self.assertEqual(duplicate_response.status_code, status.HTTP_400_BAD_REQUEST)

	def test_partner_application_requires_valid_front_and_back_id_images(self):
		missing_images = self.client.post('/users/partner-applications/', self.application_data, format='json')
		self.assertEqual(missing_images.status_code, status.HTTP_400_BAD_REQUEST)

		invalid_back = self.submit_application({"id_back_image": id_image_upload("id-back.bmp", "BMP")})
		self.assertEqual(invalid_back.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertFalse(PartnerApplication.objects.exists())

	def test_non_laundry_partner_can_apply_without_washing_machines(self):
		response = self.submit_application({
			"business_type": "Moving and relocation",
			"machine_count": 0,
		})

		self.assertEqual(response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(response.data["machine_count"], 0)

	def test_laundry_partner_must_have_a_washing_machine(self):
		response = self.submit_application({"machine_count": 0})

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn("machine_count", response.data)

	def test_deleting_kyc_submission_removes_both_private_files_after_commit(self):
		response = self.submit_application()
		submission = KycSubmission.objects.get(partner_application_id=response.data['id'])
		storage = submission.front_image.storage
		front_name = submission.front_image.name
		back_name = submission.back_image.name
		self.assertTrue(storage.exists(front_name))
		self.assertTrue(storage.exists(back_name))

		with self.captureOnCommitCallbacks(execute=True):
			submission.delete()

		self.assertFalse(storage.exists(front_name))
		self.assertFalse(storage.exists(back_name))

	def test_only_admin_can_approve_and_approval_populates_partner_profile(self):
		create_response = self.submit_application()
		application_id = create_response.data['id']

		self.assertEqual(
			self.client.post(f'/users/partner-applications/{application_id}/approve/', {}, format='json').status_code,
			status.HTTP_403_FORBIDDEN,
		)

		admin = User.objects.create_user(username='partner_admin', password='StrongPass123', is_staff=True)
		self.client.force_authenticate(user=admin)
		unverified_response = self.client.post(
			f'/users/partner-applications/{application_id}/approve/',
			{},
			format='json',
		)
		self.assertEqual(unverified_response.status_code, status.HTTP_400_BAD_REQUEST)
		self.assertIn('Verify the applicant', unverified_response.data['detail'])
		KycSubmission.objects.filter(partner_application_id=application_id).update(status='verified')
		approve_response = self.client.post(
			f'/users/partner-applications/{application_id}/approve/',
			{'notes': 'Approved'},
			format='json',
		)

		self.assertEqual(approve_response.status_code, status.HTTP_200_OK)
		self.user.refresh_from_db()
		self.assertEqual(self.user.role, 'washer')
		self.assertEqual(self.user.staff_type, 'washer')
		self.assertEqual(self.user.business_name, 'Fresh Fold')
		self.assertEqual(self.user.service_area, 'Westlands and Parklands')
		self.assertEqual(self.user.machine_count, 3)

	def test_applicant_cannot_approve_another_application(self):
		other_user = User.objects.create_user(username='other_applicant', password='StrongPass123')
		application = PartnerApplication.objects.create(
			user=other_user,
			first_name='Sam',
			last_name='Wanjiku',
			phone='0712345679',
			email='sam@example.com',
			business_name='Clean Clothes',
			business_type='Laundry shop',
			location='Kilimani',
			pickup_address='Kilimani Road',
			service_area='Kilimani',
			machine_count=2,
		)
		self.client.force_authenticate(user=self.user)

		response = self.client.post(f'/users/partner-applications/{application.id}/approve/', {}, format='json')

		self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
		other_user.refresh_from_db()
		self.assertEqual(other_user.role, 'customer')

	def test_admin_list_includes_partner_activity_and_ratings(self):
		application_response = self.submit_application()
		customer = User.objects.create_user(username='partner_customer', password='StrongPass123')
		active_order = Order.objects.create(
			user=customer,
			washer=self.user,
			pickup_address='Customer address',
			dropoff_address='Customer address',
			status='in_progress',
		)
		delivered_order = Order.objects.create(
			user=customer,
			washer=self.user,
			pickup_address='Customer address',
			dropoff_address='Customer address',
			status='delivered',
		)
		OrderReview.objects.create(order=delivered_order, customer=customer, rating=4)
		admin = User.objects.create_user(username='partner_admin', password='StrongPass123', is_staff=True)
		self.client.force_authenticate(user=admin)

		response = self.client.get('/users/partner-applications/')

		self.assertEqual(response.status_code, status.HTTP_200_OK)
		application_data = response.data['results'][0]
		self.assertEqual(application_data['id'], application_response.data['id'])
		self.assertEqual(application_data['active_order_count'], 1)
		self.assertEqual(application_data['completed_order_count'], 1)
		self.assertEqual(float(application_data['average_rating']), 4.0)
		self.assertEqual(application_data['rating_count'], 1)

	def test_admin_can_bulk_disable_and_activate_approved_partners(self):
		application_response = self.submit_application()
		KycSubmission.objects.filter(partner_application_id=application_response.data['id']).update(status='verified')
		admin = User.objects.create_user(username='partner_admin', password='StrongPass123', is_staff=True)
		self.client.force_authenticate(user=admin)
		self.client.post(
			f"/users/partner-applications/{application_response.data['id']}/approve/",
			{},
			format='json',
		)
		bulk_url = '/users/partner-applications/bulk-account-status/'
		payload = {'application_ids': [application_response.data['id']], 'is_active': False}

		disable_response = self.client.post(bulk_url, payload, format='json')

		self.assertEqual(disable_response.status_code, status.HTTP_200_OK)
		self.assertEqual(disable_response.data['updated_count'], 1)
		self.user.refresh_from_db()
		self.assertFalse(self.user.is_active)

		payload['is_active'] = True
		activate_response = self.client.post(bulk_url, payload, format='json')
		self.assertEqual(activate_response.status_code, status.HTTP_200_OK)
		self.user.refresh_from_db()
		self.assertTrue(self.user.is_active)

	def test_bulk_account_status_cannot_include_pending_application(self):
		application_response = self.submit_application()
		admin = User.objects.create_user(username='partner_admin', password='StrongPass123', is_staff=True)
		self.client.force_authenticate(user=admin)

		response = self.client.post(
			'/users/partner-applications/bulk-account-status/',
			{'application_ids': [application_response.data['id']], 'is_active': False},
			format='json',
		)

		self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
		self.user.refresh_from_db()
		self.assertTrue(self.user.is_active)

	def test_rejected_application_can_be_resubmitted_without_activating_role(self):
		create_response = self.submit_application()
		admin = User.objects.create_user(username='partner_admin', password='StrongPass123', is_staff=True)
		self.client.force_authenticate(user=admin)

		reject_response = self.client.post(
			f"/users/partner-applications/{create_response.data['id']}/reject/",
			{'notes': 'Please clarify your service area.'},
			format='json',
		)

		self.assertEqual(reject_response.status_code, status.HTTP_200_OK)
		self.assertEqual(reject_response.data['reviewer_notes'], 'Please clarify your service area.')
		self.user.refresh_from_db()
		self.assertEqual(self.user.role, 'customer')

		self.client.force_authenticate(user=self.user)
		resubmit_response = self.submit_application()
		self.assertEqual(resubmit_response.status_code, status.HTTP_201_CREATED)
		self.assertEqual(resubmit_response.data['status'], 'pending')

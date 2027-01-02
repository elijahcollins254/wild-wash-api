from channels.layers import get_channel_layer
import hashlib
import json

from rest_framework import serializers, viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView
from django.core.exceptions import ValidationError
from django.contrib.auth import get_user_model, authenticate
from rest_framework.authtoken.models import Token
from rest_framework.authentication import TokenAuthentication
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.db import transaction
from django.db.models import Avg, Count, Q
from django.conf import settings
from django.http import JsonResponse, StreamingHttpResponse
from django.utils import timezone
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token as google_id_token

from .serializers import (
    UserSerializer, UserCreateSerializer, ChangePasswordSerializer,
    LocationSerializer, StaffCreateSerializer, ActivityLogSerializer,
    PartnerApplicationSerializer
)
from .models import (
    Location,
    ActivityLog,
    CartAddEvent,
    EmployeeHandbookAcknowledgement,
    HandbookEntry,
    PartnerApplication,
)
from .serializers import (
    CartAddEventsRequestSerializer,
    DataDeletionRequestSerializer,
    HandbookEntrySerializer,
)
from .permissions import LocationBasedPermission
from .events import trusted_user_count_stream
from .partner_applications import approve_partner_application
from notifications.models import PushDevice
from services.models import Service

from http.client import HTTPException

User = get_user_model()


def current_handbook_snapshot():
    entries = list(
        HandbookEntry.objects.filter(is_published=True)
        .order_by("category", "display_order", "title", "id")
        .values("id", "category", "title", "summary", "content", "display_order")
    )
    content = json.dumps(entries, ensure_ascii=False, separators=(",", ":"))
    version = hashlib.sha256(content.encode("utf-8")).hexdigest()[:32]
    return version, entries


def is_handbook_employee(user):
    return (
        user.is_authenticated
        and (
            user.is_staff
            or user.is_superuser
            or user.has_any_role(["admin", "staff", "washer", "folder", "fumigator", "rider"])
        )
    )


def is_handbook_admin(user):
    return (
        user.is_authenticated
        and (
            user.is_superuser
            or user.has_any_role(["admin"])
        )
    )


class IsHandbookEmployee(permissions.BasePermission):
    def has_permission(self, request, view):
        return is_handbook_employee(request.user)


class IsHandbookAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        return is_handbook_admin(request.user)


class HandbookEntryViewSet(viewsets.ModelViewSet):
    serializer_class = HandbookEntrySerializer
    pagination_class = None

    def get_queryset(self):
        entries = HandbookEntry.objects.all()
        if is_handbook_admin(self.request.user):
            return entries
        return entries.filter(is_published=True)

    def get_permissions(self):
        permission_classes = [permissions.IsAuthenticated, IsHandbookEmployee]
        if self.action not in ["list", "retrieve"]:
            permission_classes.append(IsHandbookAdmin)
        return [permission() for permission in permission_classes]

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user, updated_by=self.request.user)

    def perform_update(self, serializer):
        serializer.save(updated_by=self.request.user)


def log_activity(user, action, description='', request=None, admin_user=None, changes=None):
    """
    Helper function to log user activity
    """
    try:
        ip_address = None
        user_agent = ''
        
        if request:
            # Get client IP address
            x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
            if x_forwarded_for:
                ip_address = x_forwarded_for.split(',')[0]
            else:
                ip_address = request.META.get('REMOTE_ADDR')
            
            # Get user agent
            user_agent = request.META.get('HTTP_USER_AGENT', '')
        
        ActivityLog.objects.create(
            user=user,
            action=action,
            description=description,
            ip_address=ip_address,
            user_agent=user_agent,
            admin_user=admin_user,
            changes=changes or {}
        )
    except Exception as e:
        # Don't fail the main operation if logging fails
        print(f"Failed to log activity: {str(e)}")


from django.views.decorators.csrf import ensure_csrf_cookie

@ensure_csrf_cookie
def get_csrf(request):
    # ensure_csrf_cookie will set the csrftoken cookie in the response headers
    return JsonResponse({"detail": "csrf cookie set"})


class UserProfileView(APIView):
    """
    View for handling the current user's profile
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = UserSerializer

    def get(self, request):
        """Get the current user's profile"""
        serializer = self.serializer_class(request.user)
        return Response(serializer.data)

    def patch(self, request):
        """Update the current user's profile"""
        protected_fields = {
            "role": request.user.role,
            "roles": request.user.roles,
            "staff_type": request.user.staff_type,
            "is_staff": request.user.is_staff,
            "is_superuser": request.user.is_superuser,
        }
        changed_protected_fields = []
        for field, current_value in protected_fields.items():
            if field not in request.data:
                continue
            submitted_value = request.data[field]
            if field == "roles":
                unchanged = (
                    isinstance(submitted_value, list)
                    and set(submitted_value) == set(current_value)
                )
            else:
                unchanged = submitted_value == current_value
            if not unchanged:
                changed_protected_fields.append(field)

        if changed_protected_fields:
            return Response(
                {"detail": "Staff roles and access can only be changed by an administrator."},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = self.serializer_class(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        
        # Auto-set profile_complete to true if all required fields are now filled
        user = request.user
        required_fields = ['first_name', 'last_name', 'phone', 'location', 'pickup_address']
        
        # Check if all required fields have values (not empty strings or None)
        all_fields_filled = all(
            (getattr(user, field, None) or '').strip()
            for field in required_fields
        )
        
        if all_fields_filled and not user.profile_complete:
            user.profile_complete = True
            user.save(update_fields=['profile_complete'])
        
        return Response(self.serializer_class(user).data)


class EmployeeHandbookAcknowledgementView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def response_data(acknowledgement):
        return {
            "acknowledged": True,
            "signature_name": acknowledgement.signature_name,
            "handbook_version": acknowledgement.handbook_version,
            "signed_at": acknowledgement.signed_at,
        }

    def get(self, request):
        if not is_handbook_employee(request.user):
            return Response(
                {"detail": "This acknowledgement is available to staff only."},
                status=status.HTTP_403_FORBIDDEN,
            )

        version, _snapshot = current_handbook_snapshot()
        acknowledgement = EmployeeHandbookAcknowledgement.objects.filter(
            user=request.user,
            handbook_version=version,
        ).first()
        if acknowledgement is None:
            return Response({"acknowledged": False, "handbook_version": version})
        return Response(self.response_data(acknowledgement))

    def post(self, request):
        if not is_handbook_employee(request.user):
            return Response(
                {"detail": "This acknowledgement is available to staff only."},
                status=status.HTTP_403_FORBIDDEN,
            )

        signature_name = request.data.get("signature_name")
        if not isinstance(signature_name, str):
            return Response(
                {"signature_name": ["Enter your full name to sign."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        signature_name = signature_name.strip()
        if not signature_name or len(signature_name) > 150:
            return Response(
                {"signature_name": ["Enter a name between 1 and 150 characters."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        version, snapshot = current_handbook_snapshot()
        submitted_version = request.data.get("handbook_version")
        if submitted_version != version:
            return Response(
                {"detail": "The published handbook changed. Review the current version before signing."},
                status=status.HTTP_409_CONFLICT,
            )
        acknowledgement, created = EmployeeHandbookAcknowledgement.objects.get_or_create(
            user=request.user,
            handbook_version=version,
            defaults={
                "signature_name": signature_name,
                "handbook_snapshot": snapshot,
            },
        )
        return Response(
            self.response_data(acknowledgement),
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class ProfileSetupView(APIView):
    """
    View for completing user profile setup (required for Google OAuth users)
    Requires: first_name, last_name, phone, location, pickup_address
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        """Complete the user's profile setup"""
        user = request.user
        
        # Required fields for profile completion
        required_fields = ['first_name', 'last_name', 'phone', 'location', 'pickup_address']
        missing_fields = [field for field in required_fields if not request.data.get(field)]
        
        if missing_fields:
            return Response(
                {'detail': f'Missing required fields: {", ".join(missing_fields)}'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        serializer = UserSerializer(user, data={
            'first_name': request.data.get('first_name', '').strip(),
            'last_name': request.data.get('last_name', '').strip(),
            'phone': request.data.get('phone', '').strip(),
            'location': request.data.get('location', '').strip(),
            'pickup_address': request.data.get('pickup_address', '').strip(),
            'profile_complete': True,
        }, partial=True)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        
        # Log the activity
        log_activity(
            user=user,
            action='profile_update',
            description='User completed profile setup',
            request=request,
            changes={'fields_updated': required_fields}
        )
        
        return Response({
            'detail': 'Profile setup completed successfully',
            'user': UserSerializer(user).data
        }, status=status.HTTP_200_OK)


class UserViewSet(viewsets.ModelViewSet):
    """
    Admin-friendly user viewset for managing all users.
    """
    queryset = User.objects.all().prefetch_related('role_grants').order_by('-id')
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_permissions(self):
        # Allow anyone to create (signup) via create()
        if self.action == 'create':
            return [permissions.AllowAny()]
        if self.action == 'destroy':
            return [permissions.IsAdminUser()]
        if self.action in ['update', 'partial_update']:
            return [permissions.IsAdminUser()]
        return super().get_permissions()

    def get_serializer_class(self):
        if self.action == 'create':
            return UserCreateSerializer
        return UserSerializer
    
    def partial_update(self, request, *args, **kwargs):
        """
        Override partial_update to log changes
        """
        user = self.get_object()
        
        # Track what changed
        changes = {}
        for field in ['first_name', 'last_name', 'email', 'phone_number', 'role', 'is_staff', 'is_superuser', 'is_active']:
            if field in request.data:
                old_value = getattr(user, field, None)
                new_value = request.data.get(field)
                if old_value != new_value:
                    changes[field] = {'old': str(old_value), 'new': str(new_value)}
        
        # Call parent partial_update
        response = super().partial_update(request, *args, **kwargs)
        
        # Log the activity
        if changes:
            description = f"User details updated: {', '.join(changes.keys())}"
            log_activity(
                user=user,
                action='details_edit',
                description=description,
                request=request,
                admin_user=request.user if request.user.is_staff or request.user.is_superuser else None,
                changes=changes
            )
        
        return response


class PartnerApplicationViewSet(viewsets.ModelViewSet):
    serializer_class = PartnerApplicationSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        queryset = PartnerApplication.objects.select_related("user", "reviewed_by").annotate(
            active_order_count=Count(
                "user__washed_orders",
                filter=~Q(user__washed_orders__status__in=["delivered", "cancelled"]),
                distinct=True,
            ),
            completed_order_count=Count(
                "user__washed_orders",
                filter=Q(user__washed_orders__status="delivered"),
                distinct=True,
            ),
            average_rating=Avg("user__washed_orders__review__rating"),
            rating_count=Count("user__washed_orders__review", distinct=True),
        )
        if self.request.user.is_staff or self.request.user.is_superuser:
            return queryset.all()
        return queryset.filter(user=self.request.user)

    def get_permissions(self):
        if self.action in ["approve", "reject"]:
            return [permissions.IsAdminUser()]
        return super().get_permissions()

    @action(detail=True, methods=["post"], permission_classes=[permissions.IsAdminUser])
    @transaction.atomic
    def approve(self, request, pk=None):
        application = self.get_object()
        try:
            application = approve_partner_application(application, request.user, request.data.get("notes", ""))
        except ValidationError as error:
            return Response(
                {"detail": str(error)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(self.get_serializer(application).data)

    @action(detail=False, methods=["post"], permission_classes=[permissions.IsAdminUser], url_path="bulk-account-status")
    def bulk_account_status(self, request):
        application_ids = request.data.get("application_ids")
        is_active = request.data.get("is_active")
        if (
            not isinstance(application_ids, list)
            or not application_ids
            or any(not isinstance(application_id, int) or isinstance(application_id, bool) for application_id in application_ids)
            or not isinstance(is_active, bool)
        ):
            return Response(
                {"detail": "Provide application_ids as a non-empty list of IDs and is_active as a boolean."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        application_ids = set(application_ids)
        with transaction.atomic():
            applications = list(
                PartnerApplication.objects.select_for_update()
                .filter(pk__in=application_ids)
                .values("id", "status", "user_id")
            )
            if len(applications) != len(application_ids):
                return Response({"detail": "One or more selected applications were not found."}, status=status.HTTP_404_NOT_FOUND)
            if any(application["status"] != "approved" for application in applications):
                return Response(
                    {"detail": "Only approved partner applications can be activated or disabled."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            user_ids = [application["user_id"] for application in applications]
            updated_count = User.objects.filter(
                pk__in=user_ids,
                role="washer",
                staff_type="washer",
            ).update(is_active=is_active)

        return Response({"updated_count": updated_count, "is_active": is_active})

    @action(detail=True, methods=["post"], permission_classes=[permissions.IsAdminUser])
    @transaction.atomic
    def reject(self, request, pk=None):
        application = self.get_object()
        if application.status != "pending":
            return Response(
                {"detail": f"Cannot reject an application with status {application.status}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        application.status = "rejected"
        application.reviewed_by = request.user
        application.reviewed_at = timezone.now()
        application.reviewer_notes = str(request.data.get("notes", "")).strip()
        application.save(update_fields=["status", "reviewed_by", "reviewed_at", "reviewer_notes", "updated_at"])
        return Response(self.get_serializer(application).data)


class LoginView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        """
        Login with phone number, email, or username and password
        Supports multiple phone formats: 0718693484, +254718693484, 254718693484
        """
        from services.sms_service import format_phone_number
        
        # Try to get user identifier (could be phone, email, or username)
        phone = request.data.get('phoneNumber') or request.data.get('phone')
        email = request.data.get('email')
        username = request.data.get('username')
        password = request.data.get('password')
        
        if not password:
            return Response({'detail': 'Password is required.'}, status=status.HTTP_400_BAD_REQUEST)
        
        user = None
        
        # Try phone number authentication first
        if phone:
            try:
                # Format the phone number to match stored format
                formatted_phone = format_phone_number(phone)
                # Try exact match first
                user = User.objects.get(phone=formatted_phone, is_active=True)
            except User.DoesNotExist:
                # Try without formatting in case it's already formatted
                try:
                    user = User.objects.get(phone=phone, is_active=True)
                except User.DoesNotExist:
                    pass
                except User.MultipleObjectsReturned:
                    pass
            except User.MultipleObjectsReturned:
                # Do not authenticate an arbitrary account while duplicates are being resolved.
                user = None
        
        # Try email authentication if phone didn't work
        if not user and email:
            try:
                user = User.objects.get(email__iexact=email)
            except User.DoesNotExist:
                pass
        
        # Try username authentication if phone and email didn't work
        if not user and username:
            try:
                user = User.objects.get(username__iexact=username)
            except User.DoesNotExist:
                pass
        
        # If user not found
        if not user:
            return Response(
                {'detail': 'Invalid credentials. Please check your phone/email/username and try again.'}, 
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        # Verify password
        if not user.check_password(password):
            return Response({'detail': 'Invalid password.'}, status=status.HTTP_401_UNAUTHORIZED)
        
        # Check if user is active
        if not user.is_active:
            return Response({'detail': 'This account is inactive.'}, status=status.HTTP_401_UNAUTHORIZED)
        
        token, _ = Token.objects.get_or_create(user=user)
        
        # Log the successful login
        log_activity(
            user=user,
            action='login',
            description='User logged in successfully',
            request=request
        )
        
        return Response({
            'token': token.key, 
            'user': UserSerializer(user).data
        })


class LogoutAllDevicesView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        with transaction.atomic():
            Token.objects.filter(user=request.user).delete()
            PushDevice.objects.filter(user=request.user, is_active=True).update(is_active=False)
            log_activity(
                user=request.user,
                action='logout',
                description='User logged out of all devices',
                request=request,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)


class ChangePasswordView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = request.user
        if not user.check_password(serializer.validated_data['old_password']):
            return Response({'old_password': 'Wrong password.'}, status=status.HTTP_400_BAD_REQUEST)
        user.set_password(serializer.validated_data['new_password'])
        user.save()
        
        # Log the password change
        log_activity(
            user=user,
            action='password_change',
            description='User changed their password',
            request=request
        )
        
        return Response({'status': 'password set'})


@method_decorator(csrf_exempt, name='dispatch')
class DataDeletionRequestView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = DataDeletionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(
            user=request.user,
            account_email=request.user.email or '',
            account_phone=request.user.phone or '',
        )
        return Response(
            {
                'detail': 'Your deletion request has been submitted for review.',
            },
            status=status.HTTP_201_CREATED,
        )


class RegisterView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = UserCreateSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            return Response(UserSerializer(user).data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class CartAddEventsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = CartAddEventsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        events = serializer.validated_data["events"]

        services = Service.objects.in_bulk({event["service_id"] for event in events})
        missing_service_ids = sorted({
            event["service_id"] for event in events
            if event["service_id"] not in services
        })
        if missing_service_ids:
            raise serializers.ValidationError({
                "service_ids": f"Unknown service IDs: {missing_service_ids}"
            })

        existing_ids = set(
            CartAddEvent.objects.filter(
                user=request.user,
                event_id__in=[event["event_id"] for event in events],
            )
            .values_list("event_id", flat=True)
        )
        new_events = []
        for event in events:
            if event["event_id"] in existing_ids:
                continue
            existing_ids.add(event["event_id"])
            new_events.append(
                CartAddEvent(
                    event_id=event["event_id"],
                    user=request.user,
                    service_id=event["service_id"],
                    service_name=services[event["service_id"]].name,
                )
            )
        CartAddEvent.objects.bulk_create(new_events, ignore_conflicts=True)

        return Response({"accepted": len(events)}, status=status.HTTP_201_CREATED)


class PublicUserCountView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        return Response({'count': User.objects.count()})


class PublicUserCountEventsView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        if get_channel_layer() is None:
            return Response(
                {'detail': 'Live user count updates are temporarily unavailable.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        response = StreamingHttpResponse(
            trusted_user_count_stream(),
            content_type='text/event-stream',
        )
        response['Cache-Control'] = 'no-cache, no-transform'
        response['X-Accel-Buffering'] = 'no'
        return response


class LocationViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing service locations.
    Only superusers can create/update/delete locations.
    Staff can view their assigned location.
    """
    queryset = Location.objects.all()
    serializer_class = LocationSerializer
    permission_classes = [LocationBasedPermission]

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [permissions.IsAdminUser()]
        return super().get_permissions()


class AdminLoginView(APIView):
    """
    Special login view for admin users that verifies superuser status
    Supports phone, email, or username with multiple phone formats
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from services.sms_service import format_phone_number
        
        phone = request.data.get('phoneNumber') or request.data.get('phone')
        email = request.data.get('email')
        username = request.data.get('username')
        password = request.data.get('password')
        
        if not password:
            return Response({'detail': 'Password is required.'}, status=status.HTTP_400_BAD_REQUEST)
        
        user = None
        
        # Try phone number authentication
        if phone:
            try:
                formatted_phone = format_phone_number(phone)
                user = User.objects.get(phone=formatted_phone)
            except User.DoesNotExist:
                try:
                    user = User.objects.get(phone=phone)
                except User.DoesNotExist:
                    pass
                except User.MultipleObjectsReturned:
                    pass
            except User.MultipleObjectsReturned:
                pass
        
        # Try email if phone didn't work
        if not user and email:
            try:
                user = User.objects.get(email__iexact=email)
            except User.DoesNotExist:
                pass
        
        # Try username if phone and email didn't work
        if not user and username:
            try:
                user = User.objects.get(username__iexact=username)
            except User.DoesNotExist:
                pass
        
        if not user:
            return Response(
                {'detail': 'Invalid credentials or not an admin'}, 
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        if not user.is_superuser:
            return Response(
                {'detail': 'You do not have admin privileges.'}, 
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        if not user.check_password(password):
            return Response(
                {'detail': 'Invalid password.'}, 
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        if not user.is_active:
            return Response(
                {'detail': 'This account is inactive.'}, 
                status=status.HTTP_401_UNAUTHORIZED
            )

        token, _ = Token.objects.get_or_create(user=user)
        return Response({
            'token': token.key,
            'user': UserSerializer(user).data
        })


class StaffLoginView(APIView):
    """
    Special login view for staff members that checks their location assignment
    Supports phone, email, or username with multiple phone formats
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from services.sms_service import format_phone_number
        
        phone = request.data.get('phoneNumber') or request.data.get('phone')
        email = request.data.get('email')
        username = request.data.get('username')
        password = request.data.get('password')
        
        if not password:
            return Response({'detail': 'Password is required.'}, status=status.HTTP_400_BAD_REQUEST)
        
        user = None
        
        # Try phone number authentication
        if phone:
            try:
                formatted_phone = format_phone_number(phone)
                user = User.objects.get(phone=formatted_phone)
            except User.DoesNotExist:
                try:
                    user = User.objects.get(phone=phone)
                except User.DoesNotExist:
                    pass
                except User.MultipleObjectsReturned:
                    pass
            except User.MultipleObjectsReturned:
                pass
        
        # Try email if phone didn't work
        if not user and email:
            try:
                user = User.objects.get(email__iexact=email)
            except User.DoesNotExist:
                pass
        
        # Try username if phone and email didn't work
        if not user and username:
            try:
                user = User.objects.get(username__iexact=username)
            except User.DoesNotExist:
                pass
        
        if not user:
            return Response(
                {'detail': 'Invalid credentials or not a staff member'}, 
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        if not user.is_staff:
            return Response(
                {'detail': 'You do not have staff privileges.'}, 
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        if not user.check_password(password):
            return Response(
                {'detail': 'Invalid password.'}, 
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        if not user.is_active:
            return Response(
                {'detail': 'This account is inactive.'}, 
                status=status.HTTP_401_UNAUTHORIZED
            )

        token, _ = Token.objects.get_or_create(user=user)
        return Response({
            'token': token.key,
            'user': UserSerializer(user).data
        })


class StaffViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing staff members.
    Only superusers can access this ViewSet.
    """
    queryset = User.objects.filter(is_staff=True)
    serializer_class = StaffCreateSerializer
    permission_classes = [permissions.IsAdminUser]

    def get_queryset(self):
        return User.objects.filter(is_staff=True).exclude(is_superuser=True)

    def perform_create(self, serializer):
        user = serializer.save(is_staff=True)
        return user


class RequestPasswordResetView(APIView):
    """
    Request a password reset code.
    Sends a 4-digit code via SMS to the user's phone number.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from services.sms_service import AfricasTalkingSMSService, format_phone_number
        from .models import PasswordResetCode
        import random
        
        phone = request.data.get('phone')
        
        if not phone:
            return Response(
                {'detail': 'Phone number is required.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            formatted_phone = format_phone_number(phone)
            user = User.objects.filter(phone=formatted_phone, is_active=True).first()
            if not user:
                return Response(
                    {'detail': 'If this phone number exists, you will receive a reset code.'},
                    status=status.HTTP_200_OK
                )
        except Exception:
            return Response(
                {'detail': 'Invalid phone number.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        code = str(random.randint(1000, 9999))
        PasswordResetCode.objects.create(user=user, phone=formatted_phone, code=code)
        
        try:
            sms_service = AfricasTalkingSMSService()
            message = f"Your Wildwash password reset code is: {code}. This code expires in 15 minutes."
            sms_service.send_sms(phone_number=formatted_phone, message=message)
        except Exception as e:
            print(f"Failed to send SMS: {str(e)}")
            PasswordResetCode.objects.filter(user=user, code=code).delete()
            return Response(
                {'detail': 'Failed to send reset code. Please try again later.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        
        return Response(
            {'detail': 'Reset code sent to your phone number.'},
            status=status.HTTP_200_OK
        )


class VerifyPasswordResetCodeView(APIView):
    """
    Verify the password reset code.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from services.sms_service import format_phone_number
        from .models import PasswordResetCode
        
        phone = request.data.get('phone')
        code = request.data.get('code')
        
        if not phone or not code:
            return Response(
                {'detail': 'Phone number and code are required.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            formatted_phone = format_phone_number(phone)
            user = User.objects.filter(phone=formatted_phone, is_active=True).first()
            if not user:
                return Response(
                    {'detail': 'Invalid phone number.'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        except Exception:
            return Response(
                {'detail': 'Invalid phone number.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            reset_code = PasswordResetCode.objects.get(
                user=user, phone=formatted_phone, code=code, is_used=False
            )
        except PasswordResetCode.DoesNotExist:
            return Response(
                {'detail': 'Invalid reset code.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if reset_code.is_expired:
            return Response(
                {'detail': 'Reset code has expired.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        return Response(
            {'detail': 'Code verified successfully.'},
            status=status.HTTP_200_OK
        )


class ConfirmPasswordResetView(APIView):
    """
    Confirm password reset with code and new password.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from services.sms_service import format_phone_number
        from .models import PasswordResetCode
        
        phone = request.data.get('phone')
        code = request.data.get('code')
        password = request.data.get('password')
        
        if not all([phone, code, password]):
            return Response(
                {'detail': 'Phone number, code, and password are required.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if len(password) < 8:
            return Response(
                {'detail': 'Password must be at least 8 characters long.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            formatted_phone = format_phone_number(phone)
            user = User.objects.filter(phone=formatted_phone, is_active=True).first()
            if not user:
                return Response(
                    {'detail': 'Invalid phone number.'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        except Exception:
            return Response(
                {'detail': 'Invalid phone number.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            reset_code = PasswordResetCode.objects.get(
                user=user, phone=formatted_phone, code=code, is_used=False
            )
        except PasswordResetCode.DoesNotExist:
            return Response(
                {'detail': 'Invalid reset code.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if reset_code.is_expired:
            return Response(
                {'detail': 'Reset code has expired.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        user.set_password(password)
        user.save()
        reset_code.is_used = True
        reset_code.save()
        PasswordResetCode.objects.filter(user=user, is_used=False).delete()
        
        # Log the password reset
        log_activity(
            user=user,
            action='password_reset',
            description='User reset their password via SMS code',
            request=request
        )
        
        return Response(
            {'detail': 'Password reset successful.'},
            status=status.HTTP_200_OK
        )


class MobileGoogleAuthView(APIView):
    """Verify a Google ID token and issue an API token for web and mobile clients."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        id_token = request.data.get('id_token')
        if not isinstance(id_token, str) or not id_token:
            return Response(
                {'detail': 'Google ID token is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed_client_ids = getattr(settings, 'GOOGLE_OAUTH_CLIENT_IDS', ())
        if not allowed_client_ids:
            return Response(
                {'detail': 'Google sign-in is not configured on the server.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            claims = google_id_token.verify_oauth2_token(
                id_token,
                GoogleAuthRequest(),
                audience=list(allowed_client_ids),
            )
        except ValueError:
            return Response(
                {'detail': 'Google ID token is invalid or expired.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        except google_auth_exceptions.TransportError:
            return Response(
                {'detail': 'Google token verification is temporarily unavailable.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        audience = claims.get('aud')
        authorized_party = claims.get('azp')
        email_claim = claims.get('email')
        subject = claims.get('sub')
        if (
            audience not in allowed_client_ids
            or (authorized_party and authorized_party not in allowed_client_ids)
            or claims.get('email_verified') not in (True, 'true')
            or not isinstance(email_claim, str)
            or not email_claim.strip()
            or not isinstance(subject, str)
            or not subject
        ):
            return Response(
                {'detail': 'Google ID token is not valid for this app.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        email = email_claim.strip().lower()
        name = claims.get('name')
        if not isinstance(name, str) or not name.strip():
            name = email.split('@', 1)[0]

        user = User.objects.filter(email__iexact=email).first()
        user_created = user is None
        if user is None:
            username_base = email.split('@', 1)[0][:140] or 'google-user'
            username = username_base
            suffix = 1
            while User.objects.filter(username=username).exists():
                suffix_text = str(suffix)
                username = f'{username_base[:150 - len(suffix_text)]}{suffix_text}'
                suffix += 1

            name_parts = name.split()
            user = User.objects.create(
                email=email,
                username=username,
                first_name=name_parts[0] if name_parts else '',
                last_name=' '.join(name_parts[1:]),
                role='customer',
                staff_type='general',
            )

        token, _ = Token.objects.get_or_create(user=user)
        log_activity(
            user=user,
            action='google_oauth_signup' if user_created else 'google_oauth_login',
            description='User signed up via Google OAuth' if user_created else 'User logged in via Google OAuth',
            request=request,
        )

        return Response({
            'user': {
                'id': user.id,
                'email': user.email,
                'username': user.username,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'phone': getattr(user, 'phone', ''),
                'role': user.role,
                'roles': user.roles,
                'staff_type': user.staff_type,
                'is_staff': user.is_staff,
                'is_superuser': user.is_superuser,
                'profile_complete': user.profile_complete,
            },
            'token': token.key,
        })


class ActivityLogViewSet(viewsets.ReadOnlyModelViewSet):
    """
    ViewSet for viewing activity logs.
    Only authenticated admin/staff users can view activity logs.
    """
    serializer_class = ActivityLogSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get_queryset(self):
        """
        Return activity logs for the requested user.
        Users can only see their own logs unless they're admin/staff.
        """
        user_id = self.kwargs.get('user_id')
        
        if not user_id:
            return ActivityLog.objects.none()
        
        # Get the target user
        try:
            target_user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return ActivityLog.objects.none()
        
        # Admins and staff can view any user's logs
        if self.request.user.is_staff or self.request.user.is_superuser:
            return ActivityLog.objects.filter(user=target_user).order_by('-timestamp')
        
        # Regular users can only see their own logs
        if self.request.user.id == target_user.id:
            return ActivityLog.objects.filter(user=target_user).order_by('-timestamp')
        
        return ActivityLog.objects.none()

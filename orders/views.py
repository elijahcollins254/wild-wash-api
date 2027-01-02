# orders/views.py
from django.db import models
from django.db import transaction
from django.db.models import Prefetch, Q, Sum
from django.contrib.auth import get_user_model
from django.conf import settings
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from django.utils import timezone
from decimal import Decimal
from datetime import datetime, timedelta
from urllib.parse import quote
from uuid import uuid4
from rest_framework import generics, permissions, status
from rest_framework.throttling import AnonRateThrottle
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from .models import (
    Order,
    OrderEvent,
    OrderReview,
    ScheduleEntry,
    ScheduleEntryRating,
    ScheduleMessageTemplate,
    ScheduleSource,
    ScheduleTeam,
)
from .serializers import (
    OrderListSerializer,
    OrderCreateSerializer,
    LaundryCashPaymentSerializer,
    LaundryOrderUpdateSerializer,
    LaundryRiderOrderSerializer,
    laundry_location_address_for_order,
    OrderReviewSerializer,
    PublicScheduleBookingSerializer,
    ScheduleEntrySerializer,
    ScheduleEntryRatingSerializer,
    ScheduleLocationConfirmationSerializer,
    ScheduleMessageTemplateSerializer,
    ScheduleSourceSerializer,
    ScheduleStaffOptionSerializer,
    ScheduleTeamSerializer,
    StaffScheduleEntrySerializer,
)
from .events import order_event_stream, user_order_event_groups
from .schedule_reminders import (
    get_entry_for_location_token,
    send_schedule_sms,
    send_schedule_sms_with_location_link,
)
from .schedule_feedback import (
    get_entry_for_rating_token,
    send_schedule_rating_invitation,
)
from users.permissions import LocationBasedPermission
from users.models import Location, format_phone_number

import logging

logger = logging.getLogger(__name__)
User = get_user_model()
SCHEDULE_STAFF_ROLES = ('staff', 'washer', 'folder', 'fumigator', 'rider')


class IsScheduleAdmin(permissions.BasePermission):
    message = 'Administrator access is required.'

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and (user.is_superuser or (user.is_staff and user.has_role('admin')))
        )


class AdminOrderStatsView(APIView):
    permission_classes = [IsScheduleAdmin]

    def get(self, request):
        order_stats = {
            'total': Order.objects.count(),
            'completed': Order.objects.filter(status='delivered').count(),
            'in_progress': Order.objects.exclude(
                status__in=['delivered', 'cancelled'],
            ).count(),
            'revenue': Order.objects.aggregate(revenue=Sum('price'))['revenue'],
        }
        scheduled_stats = {
            'total': ScheduleEntry.objects.count(),
            'completed': ScheduleEntry.objects.filter(completed=True).count(),
            'in_progress': ScheduleEntry.objects.filter(completed=False).count(),
        }
        scheduled_revenue = Decimal('0.00')
        for entry in ScheduleEntry.objects.prefetch_related('services').only('rider_amount_paid'):
            if entry.rider_amount_paid is not None:
                scheduled_revenue += entry.rider_amount_paid
            else:
                scheduled_revenue += sum(
                    (service.price for service in entry.services.all()),
                    Decimal('0.00'),
                )
        active_riders = User.objects.filter(is_active=True).filter(
            Q(role='rider') | Q(role_grants__role='rider'),
        ).distinct().count()

        return Response({
            'total_orders': order_stats['total'] + scheduled_stats['total'],
            'in_progress': order_stats['in_progress'] + scheduled_stats['in_progress'],
            'completed': order_stats['completed'] + scheduled_stats['completed'],
            'revenue': float((order_stats['revenue'] or Decimal('0.00'))
                             + scheduled_revenue),
            'active_riders': active_riders,
            'total_users': User.objects.count(),
        })


def is_schedule_admin(user):
    return bool(
        user
        and user.is_authenticated
        and (user.is_superuser or (user.is_staff and user.has_role('admin')))
    )


def is_schedule_staff(user):
    return bool(
        user
        and user.is_authenticated
        and (
            user.is_staff
            or user.has_any_role(SCHEDULE_STAFF_ROLES)
        )
    )


class IsScheduleAdminOrAssignedStaff(permissions.BasePermission):
    message = 'Administrator or assigned staff access is required.'

    def has_permission(self, request, view):
        if is_schedule_admin(request.user):
            return True
        return request.method in permissions.SAFE_METHODS and is_schedule_staff(request.user)


class ScheduleEntryListView(generics.ListCreateAPIView):
    queryset = ScheduleEntry.objects.all()
    serializer_class = ScheduleEntrySerializer
    permission_classes = [IsScheduleAdminOrAssignedStaff]
    pagination_class = None

    def get_queryset(self):
        queryset = ScheduleEntry.objects.select_related('created_by').prefetch_related(
            'assigned_staff',
            'assigned_teams',
            'services',
        )
        if is_schedule_admin(self.request.user):
            return queryset
        return queryset.filter(
            Q(assigned_staff=self.request.user)
            | Q(assigned_teams__members=self.request.user)
        ).distinct()

    def get_serializer_class(self):
        if is_schedule_admin(self.request.user):
            return ScheduleEntrySerializer
        return StaffScheduleEntrySerializer

    def perform_create(self, serializer):
        entry = serializer.save(
            created_by=self.request.user,
            order_code=ScheduleEntry.generate_order_code(),
        )
        entry._rider_sms_sent = notify_newly_assigned_schedule_riders(entry, set())


class ScheduleBookingThrottle(AnonRateThrottle):
    rate = '10/hour'


class PublicScheduleBookingView(APIView):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScheduleBookingThrottle]

    def post(self, request):
        serializer = PublicScheduleBookingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        entry = serializer.save(location_confirmed_at=timezone.now())
        booking_date = f'{entry.date:%A}, {entry.date.day} {entry.date:%B} {entry.date.year}'
        booking_time = entry.time.strftime('%I:%M %p').lstrip('0')
        message = (
            f'WildWash order ID: {entry.order_code}. Your {entry.title} is booked for '
            f'{booking_date} at {booking_time} EAT. '
            f'Building: {entry.building}. Street: {entry.street}.'
        )
        try:
            sms_result = send_schedule_sms(entry.phone, message, entry.order_code)
        except Exception:
            logger.exception('Unable to send booking confirmation for schedule entry %s.', entry.pk)
            sms_sent = False
        else:
            sms_sent = bool(sms_result and sms_result.get('status') == 'success')
            if not sms_sent:
                logger.error('Booking confirmation SMS failed for schedule entry %s.', entry.pk)
        return Response(
            {
                'detail': 'Your service has been booked.' if sms_sent else 'Your service has been booked, but we could not send the confirmation SMS.',
                'sms_sent': sms_sent,
            },
            status=status.HTTP_201_CREATED,
        )


class ScheduleEntryDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = ScheduleEntry.objects.prefetch_related(
        'assigned_staff',
        'assigned_teams__members',
        'services',
    )
    serializer_class = ScheduleEntrySerializer
    permission_classes = [IsScheduleAdminOrAssignedStaff]

    def get_queryset(self):
        queryset = ScheduleEntry.objects.all()
        if is_schedule_admin(self.request.user):
            return queryset
        return queryset.filter(
            Q(assigned_staff=self.request.user)
            | Q(assigned_teams__members=self.request.user)
        ).distinct()

    def get_serializer_class(self):
        if is_schedule_admin(self.request.user):
            return ScheduleEntrySerializer
        return StaffScheduleEntrySerializer

    def perform_update(self, serializer):
        previous_rider_ids = get_assigned_schedule_rider_ids(serializer.instance)
        was_completed = serializer.instance.completed
        entry = serializer.save()
        entry._rider_sms_sent = notify_newly_assigned_schedule_riders(entry, previous_rider_ids)
        if not was_completed and entry.completed:
            send_schedule_rating_invitation(entry)
            entry.refresh_from_db()


def get_assigned_schedule_rider_ids(entry):
    assigned_user_ids = set(entry.assigned_staff.values_list('id', flat=True))
    assigned_user_ids.update(
        User.objects.filter(schedule_teams__schedule_entries=entry)
        .values_list('id', flat=True)
    )
    return set(
        User.objects.filter(
            id__in=assigned_user_ids,
            is_active=True,
        ).filter(
            Q(role='rider') | Q(role_grants__role='rider')
        ).values_list('id', flat=True)
    )


def notify_newly_assigned_schedule_riders(entry, previous_rider_ids):
    new_riders = User.objects.filter(
        id__in=get_assigned_schedule_rider_ids(entry) - previous_rider_ids,
    )
    if not new_riders.exists():
        return None

    frontend_url = getattr(
        settings,
        'WILDWASH_FRONTEND_URL',
        'https://www.wildwash.co.ke',
    ).rstrip('/')
    order_url = f'{frontend_url}/schedule/order/{quote(entry.order_code)}'
    if entry.location_latitude is not None and entry.location_longitude is not None:
        location_link = (
            'https://www.google.com/maps/search/?api=1&query='
            f'{entry.location_latitude},{entry.location_longitude}'
        )
    elif entry.location or entry.building or entry.street:
        address = entry.location or ', '.join(
            value for value in (entry.building, entry.street) if value
        )
        location_link = f'https://www.google.com/maps/search/?api=1&query={quote(address)}'
    else:
        location_link = 'Location pin not available.'

    date_text = f'{entry.date:%A}, {entry.date.day} {entry.date:%B} {entry.date.year}'
    time_text = entry.time.strftime('%I:%M %p').lstrip('0')
    services = list(entry.services.all())
    services_text = ', '.join(
        f'{service.name} (KES {service.price:.2f})'
        for service in services
    ) or entry.title
    estimated_total = sum((service.price for service in services), Decimal('0.00'))
    message = (
        f'WildWash order ID: {entry.order_code}. {entry.title}. '
        f'Services: {services_text}. Estimated total: KES {estimated_total:.2f}. '
        f'Customer: {entry.customer or "Not provided"} ({entry.phone or "No customer phone"}). '
        f'Scheduled: {date_text} at {time_text}. '
        f'Location: {location_link} '
        f'Order details: {order_url}'
    )

    sms_sent = True
    for rider in new_riders:
        if not rider.phone:
            logger.error(
                'Cannot notify rider %s for schedule order %s: no phone number is set.',
                rider.pk,
                entry.order_code,
            )
            sms_sent = False
            continue
        try:
            result = send_schedule_sms(rider.phone, message, entry.order_code)
        except Exception:
            logger.exception(
                'Unable to send schedule order assignment SMS to rider %s for order %s.',
                rider.pk,
                entry.order_code,
            )
            sms_sent = False
            continue
        if not result or result.get('status') != 'success':
            logger.error(
                'Schedule order assignment SMS failed for rider %s and order %s: %s',
                rider.pk,
                entry.order_code,
                result.get('message', 'No response from SMS service') if result else 'No response from SMS service',
            )
            sms_sent = False
    return sms_sent


class ScheduleEntryByCodeView(ScheduleEntryDetailView):
    lookup_field = 'order_code'

    def get_queryset(self):
        return super().get_queryset().filter(order_code=self.kwargs['order_code'])


class ScheduleAssigneeListView(APIView):
    permission_classes = [IsScheduleAdmin]

    def get(self, request):
        staff = User.objects.filter(is_active=True).filter(
            Q(is_staff=True)
            | Q(role__in=SCHEDULE_STAFF_ROLES)
            | Q(role_grants__role__in=SCHEDULE_STAFF_ROLES)
        ).exclude(is_superuser=True).distinct().order_by('first_name', 'last_name', 'username')
        return Response(ScheduleStaffOptionSerializer(staff, many=True).data)


class ScheduleTeamListCreateView(generics.ListCreateAPIView):
    queryset = ScheduleTeam.objects.prefetch_related('members').all()
    serializer_class = ScheduleTeamSerializer
    permission_classes = [IsScheduleAdmin]
    pagination_class = None


class ScheduleTeamDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = ScheduleTeam.objects.prefetch_related('members').all()
    serializer_class = ScheduleTeamSerializer
    permission_classes = [IsScheduleAdmin]


class ScheduleSourceListCreateView(generics.ListCreateAPIView):
    queryset = ScheduleSource.objects.all()
    serializer_class = ScheduleSourceSerializer
    permission_classes = [IsScheduleAdmin]
    pagination_class = None


class ScheduleMessageTemplateListCreateView(generics.ListCreateAPIView):
    queryset = ScheduleMessageTemplate.objects.all()
    serializer_class = ScheduleMessageTemplateSerializer
    permission_classes = [IsScheduleAdmin]
    pagination_class = None

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


class ScheduleMessageTemplateDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = ScheduleMessageTemplate.objects.all()
    serializer_class = ScheduleMessageTemplateSerializer
    permission_classes = [IsScheduleAdmin]


class ScheduleEntryRatingRequestView(APIView):
    permission_classes = [IsScheduleAdmin]

    def post(self, request, pk):
        entry = get_object_or_404(ScheduleEntry, pk=pk)
        if not entry.completed:
            return Response(
                {'detail': 'Mark this scheduled order as completed before requesting a rating.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if entry.rating_request_sent_at:
            return Response(ScheduleEntrySerializer(entry).data)
        if not send_schedule_rating_invitation(entry):
            entry.refresh_from_db()
            return Response(
                {
                    'detail': entry.rating_request_last_error or "Africa's Talking could not send the rating request.",
                    'entry': ScheduleEntrySerializer(entry).data,
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )
        entry.refresh_from_db()
        return Response(ScheduleEntrySerializer(entry).data)


class ScheduleEntryRatingView(APIView):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get(self, request, token):
        entry = get_entry_for_rating_token(token)
        if entry is None:
            return Response(
                {'detail': 'This rating link is invalid or has expired.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        review = ScheduleEntryRating.objects.filter(schedule_entry=entry).first()
        return Response({
            'title': entry.title,
            'rating': review.rating if review else None,
            'feedback': review.feedback if review else '',
        })

    def post(self, request, token):
        entry = get_entry_for_rating_token(token)
        if entry is None:
            return Response(
                {'detail': 'This rating link is invalid or has expired.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = ScheduleEntryRatingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        review, _ = ScheduleEntryRating.objects.update_or_create(
            schedule_entry=entry,
            defaults=serializer.validated_data,
        )
        return Response({
            'rating': review.rating,
            'feedback': review.feedback,
            'updated_at': review.updated_at,
        })


class ScheduleEntryReminderView(APIView):
    permission_classes = [IsScheduleAdmin]

    def post(self, request, pk):
        entry = get_object_or_404(ScheduleEntry, pk=pk)
        if entry.completed:
            return Response(
                {'detail': 'Completed schedule entries cannot receive reminders.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not entry.phone.strip():
            return Response(
                {'detail': 'Add a customer phone number before sending a reminder.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            result = send_schedule_sms_with_location_link(entry)
        except Exception:
            logger.exception('Unable to send schedule reminder for entry %s.', entry.pk)
            return Response(
                {"detail": "Africa's Talking could not send the reminder. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if not result or result.get('status') != 'success':
            logger.error(
                'Failed to send schedule reminder for entry %s: %s',
                entry.pk,
                result.get('message', 'No response from SMS service') if result else 'No response from SMS service',
            )
            return Response(
                {'detail': "Africa's Talking could not send the reminder. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        entry.reminder_sent_at = timezone.now()
        entry.save(update_fields=['reminder_sent_at', 'updated_at'])
        return Response(ScheduleEntrySerializer(entry).data)


class ScheduleLocationRequestView(APIView):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get(self, request, token):
        entry = get_entry_for_location_token(token)
        if entry is None:
            return Response(
                {'detail': 'This location request link is invalid or has expired.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response({
            'title': entry.title,
            'customer': entry.customer,
            'date': entry.date,
            'time': entry.time,
            'location': entry.location,
            'latitude': entry.location_latitude,
            'longitude': entry.location_longitude,
            'confirmed_at': entry.location_confirmed_at,
        })

    def post(self, request, token):
        entry = get_entry_for_location_token(token)
        if entry is None:
            return Response(
                {'detail': 'This location request link is invalid or has expired.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        if entry.completed:
            return Response(
                {'detail': 'This scheduled event is already completed.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = ScheduleLocationConfirmationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        entry.location = serializer.validated_data.get('address', '').strip()
        entry.location_latitude = serializer.validated_data['latitude']
        entry.location_longitude = serializer.validated_data['longitude']
        entry.location_confirmed_at = timezone.now()
        entry.save(update_fields=[
            'location',
            'location_latitude',
            'location_longitude',
            'location_confirmed_at',
            'updated_at',
        ])
        return Response({'detail': 'Your location has been shared successfully.'})


def partner_order_url(code, suffix=''):
    frontend_url = getattr(settings, 'WILDWASH_FRONTEND_URL', 'https://www.wildwash.co.ke').rstrip('/')
    return f"{frontend_url}/orders/{code}{suffix}"


def partner_order_address(order):
    def clean(value):
        address = (value or '').strip()
        contact_index = address.casefold().find('(contact:')
        return address[:contact_index].strip() if contact_index >= 0 else address

    pickup = clean(order.pickup_address)
    dropoff = clean(order.dropoff_address)
    if not pickup:
        return dropoff or 'Not provided'
    if not dropoff or pickup.casefold() == dropoff.casefold():
        return pickup
    if dropoff.casefold() in {'customer collection', 'to be assigned'}:
        return pickup
    collection_prefix = 'customer collection at '
    if dropoff.casefold() == f'{collection_prefix}{pickup}'.casefold():
        return pickup
    return f'{pickup} / {dropoff}'


LAUNDRY_MANAGER_ROLES = {'admin', 'staff', 'washer', 'folder', 'fumigator'}


def is_laundry_partner(user):
    return bool(
        user.is_authenticated
        and not user.is_superuser
        and not user.has_role('admin')
        and not user.has_role('rider')
        and (user.has_role('washer') or user.staff_type == 'washer')
    )


def is_laundry_manager(user):
    return bool(
        user.is_authenticated
        and (
            user.is_superuser
            or user.has_any_role(LAUNDRY_MANAGER_ROLES)
            or (
                not user.has_role('rider')
                and (
                    user.staff_type in {'washer', 'folder', 'fumigator'}
                    or (user.is_staff and user.staff_type == 'general')
                )
            )
        )
    )


def laundry_manager_orders(user):
    queryset = Order.objects.select_related(
        'user', 'service', 'service_location', 'rider', 'washer',
        'pickup_rider', 'delivery_rider', 'created_by',
    ).prefetch_related('services', 'order_items__service')
    queryset = queryset.order_by(
        models.Case(
            models.When(status__in=['delivered', 'cancelled'], then=1),
            default=0,
            output_field=models.IntegerField(),
        ),
        'created_at',
    )
    if user.is_superuser or user.has_role('admin'):
        return queryset
    if not user.service_location_id:
        return queryset.none()
    return queryset.filter(service_location_id=user.service_location_id)


def laundry_partner_orders(user):
    return Order.objects.filter(washer=user).select_related(
        'user', 'service', 'service_location', 'rider', 'washer',
        'pickup_rider', 'delivery_rider', 'created_by',
    ).prefetch_related('services', 'order_items__service').order_by(
        models.Case(
            models.When(status__in=['delivered', 'cancelled'], then=1),
            default=0,
            output_field=models.IntegerField(),
        ),
        'created_at',
    )


def laundry_rider_orders(user):
    return Order.objects.filter(
        models.Q(pickup_rider=user)
        | models.Q(delivery_rider=user)
        | models.Q(rider=user)
    ).select_related('user', 'service', 'service_location', 'washer').order_by(
        models.Case(
            models.When(status__in=['delivered', 'cancelled'], then=1),
            default=0,
            output_field=models.IntegerField(),
        ),
        'created_at',
    )


def laundry_order_for_manager(user, code):
    queryset = laundry_partner_orders(user) if is_laundry_partner(user) else laundry_manager_orders(user)
    return get_object_or_404(queryset, code=code)


class LaundryAdminAnalyticsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        if not (user.is_superuser or user.has_role('admin')):
            return Response(
                {'detail': 'Administrator access is required.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        from django.db.models.functions import TruncDate
        from payments.models import Payment

        orders = Order.objects.all()
        today = timezone.localdate()
        active_statuses = ['delivered', 'cancelled']
        summary = orders.aggregate(
            total_orders=models.Count('id'),
            active_orders=models.Count('id', filter=~models.Q(status__in=active_statuses)),
            delivered_today=models.Count(
                'id',
                filter=models.Q(status='delivered', delivered_at__date=today),
            ),
            created_today=models.Count('id', filter=models.Q(created_at__date=today)),
        )
        payment_totals = Payment.objects.filter(
            order__isnull=False,
            status=Payment.STATUS_SUCCESS,
        ).aggregate(
            paid_revenue=models.Sum('amount'),
            cash_revenue=models.Sum('amount', filter=models.Q(provider='cash')),
        )
        status_counts = list(
            orders.values('status')
            .annotate(count=models.Count('id'))
            .order_by('status')
        )
        location_counts = list(
            Location.objects.annotate(
                total_orders=models.Count('orders', distinct=True),
                active_orders=models.Count(
                    'orders',
                    filter=~models.Q(orders__status__in=active_statuses),
                    distinct=True,
                ),
            )
            .filter(total_orders__gt=0)
            .order_by('-total_orders', 'name')
            .values('id', 'name', 'region', 'total_orders', 'active_orders')
        )
        first_day = today - timedelta(days=13)
        daily_counts = {
            entry['day'].isoformat(): entry['count']
            for entry in orders.filter(created_at__date__gte=first_day)
            .annotate(day=TruncDate('created_at'))
            .values('day')
            .annotate(count=models.Count('id'))
            .order_by('day')
        }
        daily_orders = [
            {
                'date': (first_day + timedelta(days=offset)).isoformat(),
                'count': daily_counts.get(
                    (first_day + timedelta(days=offset)).isoformat(),
                    0,
                ),
            }
            for offset in range(14)
        ]
        calendar_from = request.query_params.get('date_from')
        calendar_to = request.query_params.get('date_to')
        try:
            calendar_start = (
                datetime.strptime(calendar_from, '%Y-%m-%d').date()
                if calendar_from else today.replace(day=1)
            )
            calendar_end = (
                datetime.strptime(calendar_to, '%Y-%m-%d').date()
                if calendar_to else today
            )
        except ValueError:
            calendar_start = today.replace(day=1)
            calendar_end = today
        if calendar_end < calendar_start:
            calendar_end = calendar_start

        calendar_counts = {
            entry['day'].isoformat(): entry['count']
            for entry in orders.filter(
                created_at__date__gte=calendar_start,
                created_at__date__lte=calendar_end,
            )
            .annotate(day=TruncDate('created_at'))
            .values('day')
            .annotate(count=models.Count('id'))
            .order_by('day')
        }
        calendar_days = []
        calendar_offset = 0
        while calendar_start + timedelta(days=calendar_offset) <= calendar_end:
            day = calendar_start + timedelta(days=calendar_offset)
            calendar_days.append({
                'date': day.isoformat(),
                'count': calendar_counts.get(day.isoformat(), 0),
            })
            calendar_offset += 1
        recent_orders = orders.select_related(
            'user', 'service', 'service_location', 'pickup_rider',
            'delivery_rider', 'rider',
        ).prefetch_related('services', 'order_items__service').order_by(
            '-created_at'
        )[:12]

        return Response({
            'summary': {
                **summary,
                'paid_revenue': float(payment_totals['paid_revenue'] or 0),
                'cash_revenue': float(payment_totals['cash_revenue'] or 0),
            },
            'status_counts': status_counts,
            'location_counts': location_counts,
            'daily_orders': daily_orders,
            'calendar_days': calendar_days,
            'recent_orders': OrderListSerializer(
                recent_orders,
                many=True,
                context={'request': request},
            ).data,
        })


class LaundryOrderListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        if request.user.is_superuser or request.user.has_role('admin'):
            queryset = laundry_manager_orders(request.user)
            serializer_class = OrderListSerializer
        elif request.user.has_role('rider'):
            queryset = laundry_rider_orders(request.user)
            serializer_class = LaundryRiderOrderSerializer
        elif is_laundry_partner(request.user):
            queryset = laundry_partner_orders(request.user)
            serializer_class = OrderListSerializer
        elif is_laundry_manager(request.user):
            queryset = laundry_manager_orders(request.user)
            serializer_class = OrderListSerializer
        else:
            return Response(
                {'detail': 'Laundry staff or rider access is required.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        from rest_framework.pagination import PageNumberPagination

        paginator = PageNumberPagination()
        paginator.page_size = 50
        paginator.page_size_query_param = 'page_size'
        paginator.max_page_size = 100
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = serializer_class(
            page,
            many=True,
            context={'request': request},
        )
        return paginator.get_paginated_response(serializer.data)

    def post(self, request):
        if not is_laundry_manager(request.user) or is_laundry_partner(request.user):
            return Response(
                {'detail': 'Only laundry staff can create orders.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        payload = request.data.copy()
        payload['order_type'] = 'manual'
        if request.user.is_superuser:
            if not payload.get('service_location'):
                return Response(
                    {'service_location': ['Choose a laundry location.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif request.user.service_location_id:
            payload['service_location'] = request.user.service_location_id
        else:
            return Response(
                {'detail': 'Assign this staff account to a laundry location first.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = OrderCreateSerializer(
            data=payload,
            context={'request': request},
        )
        serializer.is_valid(raise_exception=True)
        order = serializer.save()
        OrderEvent.objects.create(
            order=order,
            actor=request.user,
            event_type='laundry_order_created',
            data={'order_type': 'manual'},
        )
        return Response(
            OrderListSerializer(order, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


class LaundryOrderDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, code):
        if request.user.is_superuser or request.user.has_role('admin'):
            order = laundry_order_for_manager(request.user, code)
            serializer = OrderListSerializer(order, context={'request': request})
        elif request.user.has_role('rider'):
            order = get_object_or_404(laundry_rider_orders(request.user), code=code)
            serializer = LaundryRiderOrderSerializer(order)
        elif is_laundry_partner(request.user):
            order = get_object_or_404(laundry_partner_orders(request.user), code=code)
            serializer = OrderListSerializer(order, context={'request': request})
        elif is_laundry_manager(request.user):
            order = laundry_order_for_manager(request.user, code)
            serializer = OrderListSerializer(order, context={'request': request})
        else:
            return Response(
                {'detail': 'Laundry staff or rider access is required.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        return Response(serializer.data)

    def patch(self, request, code):
        if not is_laundry_manager(request.user):
            return Response(
                {'detail': 'Only laundry staff can update orders.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        order = laundry_order_for_manager(request.user, code)
        if is_laundry_partner(request.user):
            allowed_fields = {'items', 'description', 'status'}
            unsupported_fields = set(request.data) - allowed_fields
            if unsupported_fields:
                return Response(
                    {'detail': 'Partners may only update processing status, item count, and laundry notes.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            allowed_statuses = {'pending_assignment', 'in_progress', 'washed', 'folded', 'ready'}
            requested_status = request.data.get('status')
            if (
                requested_status is not None
                and requested_status != order.status
                and requested_status not in allowed_statuses
            ):
                return Response(
                    {'status': ['Partners may only update laundry processing statuses.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        serializer = LaundryOrderUpdateSerializer(
            order,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        updated_fields = list(serializer.validated_data)
        order = serializer.save()
        OrderEvent.objects.create(
            order=order,
            actor=request.user,
            event_type='laundry_order_updated',
            data={'fields': updated_fields},
        )
        return Response(OrderListSerializer(order, context={'request': request}).data)


class LaundryOrderRidersView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        if not is_laundry_manager(request.user) or is_laundry_partner(request.user):
            return Response(
                {'detail': 'Only laundry staff can view riders for assignment.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        riders = User.objects.filter(is_active=True).filter(
            Q(role='rider') | Q(role_grants__role='rider')
        ).distinct()
        if not (request.user.is_superuser or request.user.has_role('admin')):
            if not request.user.service_location_id:
                return Response([])
            riders = riders.filter(service_location_id=request.user.service_location_id)

        return Response([
            {
                'id': rider.id,
                'name': (f'{rider.first_name} {rider.last_name}'.strip() or rider.username),
                'phone': rider.phone or '',
            }
            for rider in riders.order_by('first_name', 'last_name', 'username')
            if rider.phone and rider.phone.strip()
        ])


class LaundryOrderRiderSMSView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, code):
        if not is_laundry_manager(request.user) or is_laundry_partner(request.user):
            return Response(
                {'detail': 'Only laundry staff can send rider SMS messages.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        order = laundry_order_for_manager(request.user, code)
        rider_id = request.data.get('rider_id')
        task = request.data.get('task')
        if not isinstance(rider_id, int) or isinstance(rider_id, bool):
            return Response(
                {'rider_id': ['Choose a valid rider.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if task not in ('pickup', 'delivery'):
            return Response(
                {'task': ['Choose either pickup or delivery.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        rider = User.objects.filter(pk=rider_id, is_active=True).filter(
            Q(role='rider') | Q(role_grants__role='rider')
        ).first()
        if rider is None:
            return Response(
                {'detail': 'The selected active rider was not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        if (
            not request.user.is_superuser
            and not request.user.has_role('admin')
            and rider.service_location_id != order.service_location_id
        ):
            return Response(
                {'detail': 'Choose a rider assigned to this laundry location.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not rider.phone or not rider.phone.strip():
            return Response(
                {'detail': 'Add a phone number to the selected rider before sending an SMS.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        customer_name = order.customer_name or (
            f'{order.user.first_name} {order.user.last_name}'.strip()
            if order.user else ''
        ) or 'Customer'
        customer_phone = order.customer_phone or (order.user.phone if order.user else '')
        shop_address = (
            laundry_location_address_for_order(order)
            or 'Laundry location not assigned'
        )
        route_origin = order.pickup_address if task == 'pickup' else shop_address
        route_destination = shop_address if task == 'pickup' else order.dropoff_address
        message_lines = [
            f'Wildwash {task.title()} · {order.code}',
            f'From: {route_origin or "Not provided"}',
            f'To: {route_destination or "Not provided"}',
            f'Customer: {customer_name}{f" · {customer_phone}" if customer_phone else ""}',
            f'Items: {order.quantity or order.items}',
        ]
        if order.description:
            message_lines.append(f'Notes: {order.description}')
        message = '\n'.join(message_lines)

        try:
            from services.sms_service import AfricasTalkingSMSService

            result = AfricasTalkingSMSService().send_sms(rider.phone, message)
        except Exception:
            logger.exception(
                'Could not send %s SMS for laundry order %s to rider %s.',
                task,
                order.code,
                rider.pk,
            )
            result = None

        if not result or result.get('status') != 'success':
            logger.error(
                'Failed to send %s SMS for laundry order %s to rider %s: %s',
                task,
                order.code,
                rider.pk,
                result.get('message', 'No response from SMS service') if result else 'No response from SMS service',
            )
            OrderEvent.objects.create(
                order=order,
                actor=request.user,
                event_type='laundry_rider_sms_failed',
                data={'task': task, 'rider_id': rider.pk},
            )
            return Response(
                {'detail': "Africa's Talking could not send the SMS. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        assignment_field = 'pickup_rider' if task == 'pickup' else 'delivery_rider'
        previous_rider = getattr(order, assignment_field)
        rider_changed = previous_rider != rider
        changed_fields = []
        if rider_changed:
            setattr(order, assignment_field, rider)
            changed_fields.append(assignment_field)
        if task == 'pickup' and order.status in ('requested', 'pending_assignment'):
            order.status = 'assigned_pickup'
            changed_fields.append('status')
        elif task == 'delivery' and order.status in ('ready', 'pending_delivery'):
            order.status = 'assigned_delivery'
            changed_fields.append('status')
        if changed_fields:
            order.save(update_fields=[*changed_fields, 'updated_at'])
        if rider_changed:
            OrderEvent.objects.create(
                order=order,
                actor=request.user,
                event_type='rider_assigned',
                data={
                    'task': task,
                    'old': previous_rider.username if previous_rider else None,
                    'new': rider.username,
                },
            )

        OrderEvent.objects.create(
            order=order,
            actor=request.user,
            event_type='laundry_rider_sms_sent',
            data={'task': task, 'rider_id': rider.pk},
        )
        return Response({
            'detail': 'Rider assigned and SMS sent successfully.',
            'order': OrderListSerializer(order, context={'request': request}).data,
        })


class LaundryOrderSendLinkView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, code):
        if not is_laundry_manager(request.user) or is_laundry_partner(request.user):
            return Response(
                {'detail': 'Only laundry staff can send customer links.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        order = laundry_order_for_manager(request.user, code)
        link_type = request.data.get('type')
        if link_type not in {'payment', 'rating'}:
            return Response(
                {'type': ['Choose either payment or rating.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if link_type == 'payment' and order.is_paid():
            return Response(
                {'detail': 'This order is already paid.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if link_type == 'rating' and order.status != 'delivered':
            return Response(
                {'detail': 'A rating request can only be sent after delivery.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        phone = (
            order.customer_phone
            or (order.user.phone if order.user else None)
        )
        if not phone or not phone.strip():
            return Response(
                {'detail': 'Add a customer phone number before sending a link.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        link = partner_order_url(
            order.code,
            '/rating' if link_type == 'rating' else '',
        )
        message = (
            f"Wildwash: Rate your laundry order {order.code}: {link}"
            if link_type == 'rating'
            else f"Wildwash: View your order {order.code} and complete payment here: {link}"
        )
        try:
            from services.sms_service import AfricasTalkingSMSService

            result = AfricasTalkingSMSService().send_sms(phone, message)
        except Exception:
            logger.exception(
                'Could not send %s link SMS for order %s.',
                link_type,
                order.code,
            )
            result = None

        if not result or result.get('status') != 'success':
            logger.error(
                'Failed to send %s link SMS for order %s: %s',
                link_type,
                order.code,
                result.get('message', 'No response from SMS service') if result else 'No response from SMS service',
            )
            OrderEvent.objects.create(
                order=order,
                actor=request.user,
                event_type='laundry_link_sms_failed',
                data={'type': link_type},
            )
            return Response(
                {'detail': "Africa's Talking could not send the SMS. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        OrderEvent.objects.create(
            order=order,
            actor=request.user,
            event_type='laundry_link_sms_sent',
            data={'type': link_type, 'link': link},
        )
        return Response({'detail': 'SMS sent successfully.', 'link': link})


class LaundryOrderCashPaymentView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, code):
        if not is_laundry_manager(request.user) or is_laundry_partner(request.user):
            return Response(
                {'detail': 'Only laundry staff can record cash payments.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        payment_serializer = LaundryCashPaymentSerializer(data=request.data)
        payment_serializer.is_valid(raise_exception=True)
        amount = payment_serializer.validated_data['amount']

        with transaction.atomic():
            order = get_object_or_404(
                laundry_manager_orders(request.user).select_for_update(),
                code=code,
            )
            payable_amount = Decimal(str(order.get_payment_summary()['payable_amount']))
            if amount > payable_amount:
                return Response(
                    {'amount': [f'Amount cannot exceed the remaining payable balance of KES {payable_amount:.2f}.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            phone = order.customer_phone or (order.user.phone if order.user else None)
            if not phone or not phone.strip():
                return Response(
                    {'detail': 'Add a customer phone number before recording payment.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            from payments.models import Payment

            now = timezone.now()
            payment = Payment.objects.create(
                user=order.user,
                order=order,
                provider='cash',
                provider_reference=f'CASH-{uuid4().hex}',
                amount=amount,
                phone_number=phone,
                status=Payment.STATUS_SUCCESS,
                initiated_at=now,
                completed_at=now,
                notes=payment_serializer.validated_data['notes'],
            )
            order.payment_method = 'cash'
            order.save(update_fields=['payment_method', 'updated_at'])
            OrderEvent.objects.create(
                order=order,
                actor=request.user,
                event_type='laundry_cash_payment_recorded',
                data={'payment_id': payment.pk, 'amount': str(amount)},
            )

        return Response({
            'detail': 'Cash payment recorded.',
            'payment_id': payment.pk,
            'order': OrderListSerializer(order, context={'request': request}).data,
        }, status=status.HTTP_201_CREATED)


class OrderEventsView(APIView):
    """Stream order-change notifications to the authenticated user."""
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        response = StreamingHttpResponse(
            order_event_stream(user_order_event_groups(request.user)),
            content_type='text/event-stream',
        )
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response


class WasherAnalyticsView(APIView):
    """Return order and payment totals for the authenticated washer."""
    permission_classes = [permissions.IsAuthenticated]
    COMMISSION_RATE = 0.10

    def get(self, request):
        user = request.user
        if user.staff_type != 'washer' and not user.has_role('washer'):
            return Response({'detail': 'Washer access required.'}, status=status.HTTP_403_FORBIDDEN)

        orders = Order.objects.filter(washer=user).order_by('-created_at')
        completed_statuses = ['washed', 'folded', 'ready', 'pending_delivery', 'assigned_delivery', 'delivered']
        completed_count = orders.filter(status__in=completed_statuses).count()
        in_progress_count = orders.filter(status='in_progress').count()

        paid_revenue = 0.0
        for order in orders.select_related('user').prefetch_related('services'):
            paid_revenue += order.get_payment_summary()['paid_amount']

        revenue = round(paid_revenue, 2)
        return Response({
            'completed_orders': completed_count,
            'in_progress_orders': in_progress_count,
            'revenue': revenue,
            'commission_rate': self.COMMISSION_RATE,
            'commission': round(revenue * self.COMMISSION_RATE, 2),
            # Review records are not yet supported by the API.
            'reviews': [],
        })


class StaffCreateOrderView(APIView):
    """
    POST -> Create a manual order for a customer (by staff)
    Only accessible by staff members
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        # Check if user is staff
        if not (request.user.is_staff or request.user.is_superuser):
            return Response(
                {'error': 'Only staff members can create manual orders'},
                status=status.HTTP_403_FORBIDDEN
            )

        # Use the OrderCreateSerializer to handle order creation
        serializer = OrderCreateSerializer(
            data=request.data,
            context={'request': request}
        )

        if serializer.is_valid():
            try:
                order = serializer.save()
                
                # Create in-app notifications for admin and customer
                try:
                    from notifications.models import Notification
                    from django.contrib.auth import get_user_model
                    User = get_user_model()
                    
                    # 1. Notify customer (user who dropped off items)
                    if order.user:
                        Notification.objects.create(
                            user=order.user,
                            order=order,
                            message=f"Your order {order.code} has been created by staff.",
                            notification_type='new_order'
                        )
                    
                    # 2. Notify all admins
                    admin_users = User.objects.filter(is_superuser=True, is_active=True)
                    services = ', '.join([s.name for s in order.services.all()]) if order.services.exists() else 'N/A'
                    
                    for admin in admin_users:
                        Notification.objects.create(
                            user=admin,
                            order=order,
                            message=f"Manual order {order.code} created by {request.user.username}",
                            notification_type='new_order'
                        )
                
                except Exception as notif_error:
                    print(f"⚠ Error creating notifications: {str(notif_error)}")
                
                # Send SMS to admin and customer (no rider assigned yet for manual orders)
                try:
                    from django.conf import settings
                    from services.sms_service import AfricasTalkingSMSService, send_sms_to_admins
                    
                    admin_phones = settings.ADMIN_PHONE_NUMBERS
                    
                    # Format services list
                    services = ', '.join([s.name for s in order.services.all()]) if order.services.exists() else 'N/A'
                    user_name = order.user.get_full_name() or order.user.username if order.user else order.customer_name or 'Customer'
                    # Get customer phone from user.phone OR customer_phone field (for walk-in orders)
                    user_phone = (order.user.phone if order.user and order.user.phone else None) or \
                                 (order.customer_phone if order.customer_phone else None) or None
                    
                    # 1. Send SMS to CUSTOMER (user who dropped off items)
                    if user_phone and str(user_phone).strip():
                        try:
                            from services.sms_service import format_phone_number
                            from django.utils import timezone
                            sms_service = AfricasTalkingSMSService()
                            # Format phone number to international format
                            formatted_phone = format_phone_number(user_phone)
                            order_url = f"https://www.wildwash.co.ke/orders/{order.code}"
                            
                            # Extract clean pickup address and calculate hours for estimated delivery
                            clean_pickup = order.pickup_address.split('(contact:')[0].strip() if order.pickup_address else 'N/A'
                            if order.estimated_delivery:
                                hours_diff = (order.estimated_delivery - timezone.now()).total_seconds() / 3600
                                est_time = f"{int(hours_diff)}hrs" if hours_diff > 0 else 'TBD'
                            else:
                                est_time = 'TBD'
                            
                            customer_message = (
                                f"WILDWASH SERVICES\n"
                                f"Order Created!\n"
                                f"Order #: {order.code}\n"
                                f"Services: {services}\n"
                                f"Pickup: {clean_pickup}\n"
                                f"Price: KES {order.price or 'TBD'}\n"
                                f"Est. Delivery: {est_time}\n"
                                f"View: {order_url}\n"
                                f"We'll update you when it's ready!"
                            )
                            
                            result = sms_service.send_sms(formatted_phone, customer_message)
                            
                            if result and result.get('status') == 'success':
                                print(f"✓ Customer SMS sent to {formatted_phone} for order {order.code}")
                            else:
                                error_msg = result.get('message', 'Unknown error') if result else 'No response'
                                print(f"⚠ Failed to send customer SMS: {error_msg}")
                        
                        except Exception as sms_error:
                            print(f"⚠ Error sending customer SMS: {str(sms_error)}")
                            import traceback
                            traceback.print_exc()
                    
                    # 2. Send SMS to ADMIN
                    if admin_phones:
                        try:
                            from django.utils import timezone
                            sms_service = AfricasTalkingSMSService()
                            order_url = f"https://www.wildwash.co.ke/orders/{order.code}"
                            
                            # Extract clean pickup address and calculate hours for estimated delivery
                            clean_pickup = order.pickup_address.split('(contact:')[0].strip() if order.pickup_address else 'N/A'
                            if order.estimated_delivery:
                                hours_diff = (order.estimated_delivery - timezone.now()).total_seconds() / 3600
                                est_time = f"{int(hours_diff)}hrs" if hours_diff > 0 else 'TBD'
                            else:
                                est_time = 'TBD'
                            
                            admin_message = (
                                f"MANUAL ORDER CREATED!\n"
                                f"Order #: {order.code}\n"
                                f"Customer: {user_name}\n"
                                f"Phone: {user_phone or 'N/A'}\n"
                                f"Pickup: {clean_pickup}\n"
                                f"Dropoff: {order.dropoff_address}\n"
                                f"Services: {services}\n"
                                f"Items: {order.items}\n"
                                f"Price: KES {order.price or 'TBD'}\n"
                                f"Est. Delivery: {est_time}\n"
                                f"Created By: {request.user.username}\n"
                                f"Status: {order.get_actual_status_display()}\n"
                                f"Manage: {order_url}"
                            )
                            
                            send_sms_to_admins(sms_service, admin_message)
                        
                        except Exception as sms_error:
                            print(f"⚠ Error sending admin SMS: {str(sms_error)}")
                            import traceback
                            traceback.print_exc()
                
                except Exception as e:
                    print(f"⚠ Error in SMS notification block: {str(e)}")
                    import traceback
                    traceback.print_exc()
                
                return Response(
                    OrderListSerializer(order, context={'request': request}).data,
                    status=status.HTTP_201_CREATED
                )
            except Exception as e:
                return Response(
                    {'error': f'Failed to create order: {str(e)}'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            return Response(
                serializer.errors,
                status=status.HTTP_400_BAD_REQUEST
            )


class PartnerCreateOrderView(APIView):
    """Create an order on behalf of a walk-in customer at an approved partner."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        user = request.user
        is_partner = user.has_role('washer') or user.staff_type == 'washer'
        if not is_partner or not user.service_location:
            return Response(
                {'detail': 'Approved partner access with an assigned service location is required.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        payload = request.data.copy()
        payload['order_type'] = 'partner'
        payload.setdefault('drop_off_type', 'walk_in')
        payload.pop('price', None)
        serializer = OrderCreateSerializer(data=payload, context={'request': request})
        serializer.is_valid(raise_exception=True)
        order = serializer.save(service_location=user.service_location)

        tracking_url = partner_order_url(order.code)
        sms_result = {'success': False, 'message': 'Customer SMS could not be sent.'}
        if order.customer_phone:
            try:
                from services.sms_service import AfricasTalkingSMSService

                message = (
                    "Wildwash Home Services\n"
                    f"Order: {order.code}\n"
                    f"Customer: {order.customer_name}\n"
                    f"Phone: {order.customer_phone}\n"
                    f"Address: {partner_order_address(order)}\n"
                    f"Track your order: {tracking_url}"
                )
                result = AfricasTalkingSMSService().send_sms(order.customer_phone, message)
                sms_result = {
                    'success': bool(result and result.get('status') == 'success'),
                    'message': (result or {}).get('message', 'No response from SMS provider.'),
                }
            except Exception:
                logger.exception("Could not send partner order SMS for order %s", order.code)
                sms_result = {'success': False, 'message': 'Order created, but customer SMS could not be sent.'}

        return Response(
            {
                'order': OrderListSerializer(order, context={'request': request}).data,
                'tracking_url': tracking_url,
                'sms': sms_result,
            },
            status=status.HTTP_201_CREATED,
        )


class PartnerOrderTrackingView(APIView):
    """Expose partner tracking publicly and regular orders to their authenticated owner."""
    permission_classes = [permissions.AllowAny]

    def get(self, request, code):
        order = Order.objects.filter(code=code).select_related(
            'user', 'service', 'service_location', 'rider',
            'pickup_rider', 'delivery_rider', 'created_by',
        ).prefetch_related('services', 'order_items__service').first()
        if not order:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        if order.order_type != 'partner':
            if not request.user.is_authenticated or order.user_id != request.user.id:
                return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)
            return Response(OrderListSerializer(order, context={'request': request}).data)

        return Response({
            'code': order.code,
            'order_type': order.order_type,
            'created_at': order.created_at,
            'status': order.status,
            'customer_name': order.customer_name,
            'customer_phone': order.customer_phone,
            'address': partner_order_address(order),
            'service_location': order.service_location.name if order.service_location else None,
            'service_name': order.service.name if order.service else None,
            'services_list': [
                {'id': service.id, 'name': service.name, 'price': float(service.price)}
                for service in order.services.all()
            ],
            'items': order.items,
            'weight_kg': order.weight_kg,
            'price': order.price,
            'actual_price': order.get_latest_staff_price(),
            'estimated_delivery': order.estimated_delivery,
            'is_paid': order.is_paid(),
            'payment_method': order.payment_method,
            'payment_summary': order.get_payment_summary(),
        })


class OrderCheckoutSummaryView(APIView):
    """Expose only the payment balance needed to start checkout by order code."""
    permission_classes = [permissions.AllowAny]

    def get(self, request, code):
        order = Order.objects.filter(code=code).first()
        if not order:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        return Response({'payment_summary': order.get_payment_summary()})


class OrderPhoneNumberLookupView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        phone_number = (request.query_params.get('phone_number') or '').strip()
        if not phone_number:
            return Response(
                {'detail': 'phone_number query parameter is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        phone_digits = ''.join(character for character in phone_number if character.isdigit())
        phone_variants = {phone_number, phone_digits}
        if phone_digits.startswith('2540'):
            phone_digits = '254' + phone_digits[4:]

        normalized_phone = format_phone_number(phone_digits)
        if normalized_phone:
            digits = normalized_phone.lstrip('+')
            phone_variants.update({normalized_phone, digits})
            if digits.startswith('254'):
                phone_variants.add('0' + digits[3:])

        order = Order.objects.filter(
            Q(customer_phone__in=phone_variants) | Q(user__phone__in=phone_variants)
        ).exclude(status__in=['delivered', 'cancelled']).select_related(
            'user', 'service', 'service_location', 'rider',
            'pickup_rider', 'delivery_rider', 'created_by',
        ).prefetch_related('services', 'order_items__service').order_by('-created_at').first()

        if not order:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        return Response(OrderListSerializer(order, context={'request': request}).data)


class RequestedOrdersListView(generics.ListAPIView):
    """
    GET -> List all unassigned orders with status 'requested'
    Only for admin/staff to see pending orders
    """
    serializer_class = OrderListSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        """
        Get all unassigned requested orders
        """
        return Order.objects.filter(
            status='requested',
            rider__isnull=True
        ).select_related('user', 'service', 'service_location').prefetch_related('services').order_by('-created_at')

class IsRiderOrOrderStaff(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and (
                user.has_any_role({'rider', 'washer', 'folder'})
                or user.staff_type in {'washer', 'folder'}
            )
        )


class RiderOrderListView(generics.ListAPIView):
    """
    GET -> List orders assigned to the authenticated rider
    For washers: Show 'in_progress' orders to wash
    For folders: Show 'washed' orders to fold
    For riders: Show 'ready' and 'delivered' orders for delivery
    Excludes orders with: Cleaning, fumigation, cctv installation, shower installation
    """
    serializer_class = OrderListSerializer
    permission_classes = [IsRiderOrOrderStaff]

    def get_queryset(self):
        """
        Get orders based on user's staff type
        """
        user = self.request.user
        excluded_services = ['Cleaning', 'fumigation', 'cctv installation', 'shower installation']
        
        # For washers: show in_progress orders
        if hasattr(user, 'staff_type') and user.staff_type == 'washer':
            queryset = Order.objects.filter(
                service_location=user.service_location,
                status='in_progress',
                washer__isnull=True  # Not yet assigned to a washer
            ).exclude(
                services__name__in=excluded_services
            ).distinct().select_related('user', 'service', 'rider', 'service_location').prefetch_related('services').order_by('-created_at')
            
            print(f"\n[DEBUG WasherOrders] Washer {user.username} (ID: {user.id}) querying in_progress orders")
            print(f"[DEBUG] Total in_progress orders: {queryset.count()}")
        
        # For folders: show washed orders
        elif hasattr(user, 'staff_type') and user.staff_type == 'folder':
            queryset = Order.objects.filter(
                service_location=user.service_location,
                status='washed',
                folder__isnull=True  # Not yet assigned to a folder
            ).exclude(
                services__name__in=excluded_services
            ).distinct().select_related('user', 'service', 'rider', 'service_location').prefetch_related('services').order_by('-created_at')
            
            print(f"\n[DEBUG FolderOrders] Folder {user.username} (ID: {user.id}) querying washed orders")
            print(f"[DEBUG] Total washed orders: {queryset.count()}")
        
        # For riders: show requested and other in-transit orders
        # Check both old 'rider' field and new 'pickup_rider'/'delivery_rider' fields
        else:
            from django.db.models import Q
            queryset = Order.objects.filter(
                Q(rider=user) |  # Old field for backward compatibility
                Q(pickup_rider=user) |  # New pickup rider field
                Q(delivery_rider=user),  # New delivery rider field
                status__in=['requested', 'assigned_pickup', 'picked', 'in_progress', 'washed', 'folded', 'ready', 'assigned_delivery', 'delivered']
            ).exclude(
                services__name__in=excluded_services
            ).distinct().select_related('user', 'service', 'rider', 'pickup_rider', 'delivery_rider', 'service_location').prefetch_related('services').order_by('-created_at')
            
            print(f"\n[DEBUG RiderOrders] Rider {user.username} (ID: {user.id}) querying orders")
            print(f"[DEBUG] Total orders assigned to this rider: {queryset.count()}")
            print(f"[DEBUG] Checking rider={user}, pickup_rider={user}, delivery_rider={user}")
        
        return queryset

    def post(self, request, *args, **kwargs):
        """Accept an order"""
        if not request.user.has_role('rider'):
            return Response(
                {'detail': 'Rider access is required to accept orders.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        order_id = request.data.get('order_id')
        action = request.data.get('action', 'accept')  # 'accept' or 'reject'

        try:
            order = Order.objects.get(
                id=order_id,
                rider__isnull=True,
                status__iexact='requested'  # case-insensitive match
            )
            if action == 'accept':
                order.rider = request.user
                order.status = 'in_progress'  # Change status to in_progress directly
                order.save()
                return Response({'message': 'Order accepted successfully', 'order': OrderListSerializer(order).data})
            else:
                return Response({'message': 'Order rejected'})
        except Order.DoesNotExist:
            return Response(
                {'error': 'Order not found or already assigned'},
                status=status.HTTP_404_NOT_FOUND
            )

class AssignOrderLocationView(APIView):
    """Assign an order to an active laundry location. Restricted to superusers."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            return Response({'error': 'Only administrators can assign laundry locations'}, status=status.HTTP_403_FORBIDDEN)

        order_id = request.data.get('order_id')
        location_id = request.data.get('service_location_id')
        if not order_id or not location_id:
            return Response({'error': 'order_id and service_location_id are required'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            order_id = int(order_id)
            location_id = int(location_id)
        except (TypeError, ValueError):
            return Response({'error': 'order_id and service_location_id must be integers'}, status=status.HTTP_400_BAD_REQUEST)

        order = Order.objects.filter(pk=order_id).first()
        location = Location.objects.filter(pk=location_id, is_active=True).first()
        if not order:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)
        if not location:
            return Response({'error': 'Active laundry location not found'}, status=status.HTTP_404_NOT_FOUND)

        order.service_location = location
        order.save(update_fields=['service_location'])
        return Response({
            'service_location': {
                'id': location.id,
                'name': location.name,
                'region': location.region,
            }
        }, status=status.HTTP_200_OK)


class OrderUpdateView(APIView):
    """
    PATCH -> Update order status, quantity, weight, and description
    Sends notification to rider when status changes to 'ready' (ready for delivery)
    """
    permission_classes = [permissions.IsAuthenticated, LocationBasedPermission]

    def patch(self, request, *args, **kwargs):
        try:
            order_id = request.query_params.get('id')
            if not order_id:
                return Response({'error': 'Order ID is required'}, status=status.HTTP_400_BAD_REQUEST)

            order = Order.objects.get(id=order_id)
            
            # Check if the staff member has permission for this location
            # Allow: superusers, or staff with matching service_location, or any staff with washer/folder role
            if request.user.is_staff and not request.user.is_superuser:
                has_staff_type = hasattr(request.user, 'staff_type') and request.user.staff_type in ['washer', 'folder']
                has_location_match = request.user.service_location and order.service_location == request.user.service_location
                
                if not has_staff_type and not has_location_match:
                    return Response({'error': 'You do not have permission to update this order'}, 
                                 status=status.HTTP_403_FORBIDDEN)

            # Determine incoming values and capture old values for audit BEFORE mutating
            new_status = request.data.get('status')
            old_status = order.status
            
            # Validate status transition
            if new_status and not order.can_transition_to(new_status):
                return Response(
                    {'error': f'Cannot transition from {old_status} to {new_status}'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if isinstance(new_status, str):
                new_status = new_status.lower()
            
            status_changed_to_ready = new_status and new_status.lower() == 'ready' and old_status.lower() != 'ready'
            status_changed_to_picked = new_status and new_status.lower() == 'picked' and old_status.lower() != 'picked'
            status_changed_to_delivered = new_status and new_status.lower() == 'delivered' and old_status.lower() != 'delivered'
            status_changed_to_washed = new_status and new_status.lower() == 'washed' and old_status.lower() != 'washed'

            # Capture old values before update
            old_values = {
                'status': old_status,
                'pickup_rider': order.pickup_rider,
                'delivery_rider': order.delivery_rider,
                'quantity': getattr(order, 'quantity', None),
                'weight_kg': getattr(order, 'weight_kg', None),
                'description': getattr(order, 'description', None),
                'actual_price': getattr(order, 'actual_price', None),
                'delivered_at': getattr(order, 'delivered_at', None),
            }

            print(f"\n[DEBUG OrderUpdate] Order {order.code}")
            print(f"[DEBUG] Old status: {old_status}, New status: {new_status}")
            print(f"[DEBUG] Status changed to ready: {status_changed_to_ready}")
            print(f"[DEBUG] Status changed to picked: {status_changed_to_picked}")
            print(f"[DEBUG] Pickup rider: {order.pickup_rider.username if order.pickup_rider else 'None'}")
            print(f"[DEBUG] Delivery rider: {order.delivery_rider.username if order.delivery_rider else 'None'}")

            # Update status if provided
            if new_status:
                order.status = new_status
                
                # Set timestamps based on status
                from django.utils import timezone
                if status_changed_to_picked:
                    order.picked_at = timezone.now()
                elif status_changed_to_ready:
                    order.ready_at = timezone.now()
                elif status_changed_to_delivered:
                    order.delivered_at = timezone.now()

            # Handle pickup rider assignment
            pickup_rider_id = request.data.get('pickup_rider')
            if pickup_rider_id is not None:
                try:
                    from users.models import User
                    rider = User.objects.filter(
                        models.Q(role='rider') | models.Q(role_grants__role='rider')
                    ).get(id=pickup_rider_id, is_active=True)
                    order.pickup_rider = rider
                    # Also update old rider field for backward compatibility
                    order.rider = rider
                    # If status is pending_assignment or requested, move to assigned_pickup
                    if order.status in ['pending_assignment', 'requested']:
                        order.status = 'assigned_pickup'
                    print(f"[DEBUG] Pickup rider assigned: {rider.username}")

                    # Send notification to the newly assigned rider
                    from notifications.models import Notification
                    message = f"Order {order.code} assigned for pickup. Pickup: {order.pickup_address[:50]}..."
                    Notification.objects.create(
                        user=rider,
                        order=order,
                        message=message,
                        notification_type='new_order'
                    )
                    print(f"✓ Notification sent to pickup rider {rider.username} for order {order.code}")

                except Exception as e:
                    print(f"⚠ Error assigning pickup rider: {str(e)}")

            # Handle delivery rider assignment
            delivery_rider_id = request.data.get('delivery_rider')
            if delivery_rider_id is not None:
                try:
                    from users.models import User
                    rider = User.objects.filter(
                        models.Q(role='rider') | models.Q(role_grants__role='rider')
                    ).get(id=delivery_rider_id, is_active=True)
                    order.delivery_rider = rider
                    # If status is ready or pending_delivery, move to assigned_delivery
                    if order.status in ['ready', 'pending_delivery']:
                        order.status = 'assigned_delivery'
                    print(f"[DEBUG] Delivery rider assigned: {rider.username}")

                    # Send notification to the newly assigned rider
                    from notifications.models import Notification
                    message = f"Order {order.code} assigned for delivery. Dropoff: {order.dropoff_address[:50]}..."
                    Notification.objects.create(
                        user=rider,
                        order=order,
                        message=message,
                        notification_type='new_order'
                    )
                    print(f"✓ Notification sent to delivery rider {rider.username} for order {order.code}")

                except Exception as e:
                    print(f"⚠ Error assigning delivery rider: {str(e)}")

            # Backward compatibility: if old 'rider' field is used and it's a pickup stage, assign to pickup_rider
            rider_id = request.data.get('rider')
            if rider_id is not None and not pickup_rider_id and not delivery_rider_id:
                try:
                    from users.models import User
                    rider = User.objects.filter(
                        models.Q(role='rider') | models.Q(role_grants__role='rider')
                    ).get(id=rider_id, is_active=True)
                    old_rider = order.rider
                    
                    # Determine if this is pickup or delivery based on current status
                    if order.status in ['requested', 'pending_assignment', 'assigned_pickup', 'picked', 'in_progress', 'washed', 'folded']:
                        order.pickup_rider = rider
                        order.rider = rider
                        if order.status in ['pending_assignment', 'requested']:
                            order.status = 'assigned_pickup'
                    elif order.status in ['ready', 'pending_delivery']:
                        order.delivery_rider = rider
                        if order.status == 'pending_delivery':
                            order.status = 'assigned_delivery'
                    
                    print(f"[DEBUG] Rider assigned (legacy): {rider.username} (was: {old_rider.username if old_rider else 'None'})")

                    # Send notification to the newly assigned rider
                    from notifications.models import Notification
                    message = f"Order {order.code} assigned to you."
                    Notification.objects.create(
                        user=rider,
                        order=order,
                        message=message,
                        notification_type='new_order'
                    )
                    print(f"✓ Notification sent to rider {rider.username} for order {order.code}")

                except Exception as e:
                    print(f"⚠ Error assigning rider: {str(e)}")

                    # Send notification to the newly assigned rider
                    from notifications.models import Notification
                    message = f"Order {order.code} assigned to you. Pickup: {order.pickup_address[:50]}..."
                    Notification.objects.create(
                        user=rider,
                        order=order,
                        message=message,
                        notification_type='new_order'
                    )
                    print(f"✓ Notification sent to rider {rider.username} for order {order.code}")

                    # Send SMS to the newly assigned rider
                    try:
                        from django.conf import settings
                        from services.sms_service import AfricasTalkingSMSService, format_phone_number
                        from django.utils import timezone

                        rider_phone = rider.phone if hasattr(rider, 'phone') and rider.phone else None
                        rider_phone = None if rider_phone and not str(rider_phone).strip() else rider_phone

                        if rider_phone and str(rider_phone).strip():
                            sms_service = AfricasTalkingSMSService()
                            rider_url = f"https://www.wildwash.co.ke/rider/orders/{order.code}"

                            # Format services list
                            services = ', '.join([s.name for s in order.services.all()]) if order.services.exists() else 'N/A'
                            user_name = order.user.get_full_name() or order.user.username if order.user else order.customer_name or 'Customer'
                            user_phone = (order.user.phone if order.user and order.user.phone else None) or \
                                       (order.customer_phone if order.customer_phone else None) or None

                            # Extract clean pickup address and calculate hours for estimated delivery
                            clean_pickup = order.pickup_address.split('(contact:')[0].strip() if order.pickup_address else 'N/A'
                            if order.estimated_delivery:
                                hours_diff = (order.estimated_delivery - timezone.now()).total_seconds() / 3600
                                est_time = f"{int(hours_diff)}hrs" if hours_diff > 0 else 'TBD'
                            else:
                                est_time = 'TBD'

                            rider_message = (
                                f"WILDWASH SERVICES\n"
                                f"New Order Assigned!\n"
                                f"Order #: {order.code}\n"
                                f"Customer: {user_name}\n"
                                f"Phone: {user_phone or 'N/A'}\n"
                                f"Pickup: {clean_pickup}\n"
                                f"Dropoff: {order.dropoff_address}\n"
                                f"Services: {services}\n"
                                f"Items: {order.items}\n"
                                f"Price: KES {order.price or 'TBD'}\n"
                                f"Est. Delivery: {est_time}\n"
                                f"Accept: {rider_url}"
                            )

                            formatted_phone = format_phone_number(rider_phone)
                            result = sms_service.send_sms(formatted_phone, rider_message)

                            if result and result.get('status') == 'success':
                                print(f"✓ Rider SMS sent to {rider.username} ({formatted_phone}) for order {order.code}")
                            else:
                                error_msg = result.get('message', 'Unknown error') if result else 'No response'
                                print(f"⚠ Failed to send rider SMS to {rider.username}: {error_msg}")
                        else:
                            print(f"⚠ No phone number found for rider {rider.username}")

                    except Exception as sms_error:
                        print(f"⚠ Error sending rider SMS: {str(sms_error)}")
                        import traceback
                        traceback.print_exc()

                except User.DoesNotExist:
                    return Response({'error': 'Invalid rider selected'}, status=status.HTTP_400_BAD_REQUEST)

            # Update rider-provided details
            quantity = request.data.get('quantity')
            if quantity is not None:
                order.quantity = quantity

            weight_kg = request.data.get('weight_kg')
            if weight_kg is not None:
                order.weight_kg = weight_kg

            description = request.data.get('description')
            if description is not None:
                order.description = description

            # Update staff-entered actual price if provided
            actual_price = request.data.get('actual_price')
            if actual_price is not None:
                try:
                    # attempt to coerce into Decimal-compatible numeric string
                    from decimal import Decimal
                    order.actual_price = Decimal(str(actual_price))
                except Exception:
                    # fallback to raw assignment; DB will validate/raise if invalid
                    order.actual_price = actual_price

            # Update role-specific fields (washer, folder, fumigator)
            staff_role = request.data.get('staff_role')
            
            # Map role names to field prefixes
            role_field_map = {
                'washer': 'washer',
                'folder': 'folder',
                'fumigator': 'fumigator',
                'staff': 'staff'
            }
            
            if staff_role and staff_role in role_field_map:
                prefix = role_field_map[staff_role]
                
                # Update role-specific items
                role_items_key = f'{prefix}_items'
                role_items = request.data.get(role_items_key)
                if role_items is not None:
                    try:
                        setattr(order, role_items_key, int(role_items))
                    except (ValueError, TypeError):
                        pass
                
                # Update role-specific weight
                role_weight_key = f'{prefix}_weight'
                role_weight = request.data.get(role_weight_key)
                if role_weight is not None:
                    try:
                        from decimal import Decimal
                        setattr(order, role_weight_key, Decimal(str(role_weight)))
                    except (ValueError, TypeError, Exception):
                        pass
                
                # Update role-specific notes
                role_notes_key = f'{prefix}_notes'
                role_notes = request.data.get(role_notes_key)
                if role_notes is not None:
                    setattr(order, role_notes_key, role_notes)
                
                # Update role-specific price
                role_price_key = f'{prefix}_price'
                role_price = request.data.get(role_price_key)
                if role_price is not None:
                    try:
                        from decimal import Decimal
                        setattr(order, role_price_key, Decimal(str(role_price)))
                    except (ValueError, TypeError, Exception):
                        pass
                
                # Track which role/staff member made the update
                if prefix == 'washer' and request.user:
                    order.washer = request.user
                    from django.utils import timezone
                    order.washed_at = timezone.now()
                elif prefix == 'folder' and request.user:
                    order.folder = request.user
                    from django.utils import timezone
                    order.folded_at = timezone.now()
                elif prefix == 'fumigator' and request.user:
                    order.fumigator = request.user
                    from django.utils import timezone
                    order.fumigated_at = timezone.now()

            order.save()

            # Accept delivered_at from request (rider marking delivery)
            delivered_at = request.data.get('delivered_at')
            if delivered_at is not None:
                try:
                    # Parse and set delivered_at; allow ISO strings
                    from django.utils.dateparse import parse_datetime
                    parsed = parse_datetime(str(delivered_at))
                    if parsed:
                        order.delivered_at = parsed
                        order.save(update_fields=['delivered_at'])
                except Exception:
                    # ignore parse errors
                    pass

            # Record events for changes
            from .models import OrderEvent
            actor = request.user if request.user.is_authenticated else None

            # status change
            if new_status and (old_status != new_status):
                OrderEvent.objects.create(
                    order=order,
                    actor=actor,
                    event_type='status_changed',
                    data={'old': old_status, 'new': new_status}
                )

            # rider change
            if rider_id is not None and old_values.get('rider') != order.rider:
                OrderEvent.objects.create(
                    order=order,
                    actor=actor,
                    event_type='rider_assigned',
                    data={'old': old_values.get('rider').username if old_values.get('rider') else None, 'new': order.rider.username}
                )

            # details changed (quantity, weight, description)
            changed_details = {}
            if quantity is not None and quantity != old_values.get('quantity'):
                changed_details['quantity'] = {'old': old_values.get('quantity'), 'new': quantity}
            if weight_kg is not None and weight_kg != old_values.get('weight_kg'):
                changed_details['weight_kg'] = {'old': old_values.get('weight_kg'), 'new': weight_kg}
            if description is not None and description != old_values.get('description'):
                changed_details['description'] = {'old': old_values.get('description'), 'new': description}
            # actual_price changed
            if actual_price is not None:
                # Compare with old value (coerce to string/Decimal as needed)
                old_ap = old_values.get('actual_price')
                # If Decimal objects, string comparison is safe for equality check here
                if str(old_ap) != str(actual_price):
                    changed_details['actual_price'] = {'old': old_ap, 'new': actual_price}
            # delivered_at changed (rider marking delivered)
            delivered_at_req = request.data.get('delivered_at')
            if delivered_at_req is not None:
                old_da = old_values.get('delivered_at')
                # compare as ISO string where possible
                if str(old_da) != str(delivered_at_req):
                    changed_details['delivered_at'] = {'old': old_da, 'new': delivered_at_req}

            if changed_details:
                OrderEvent.objects.create(
                    order=order,
                    actor=actor,
                    event_type='details_updated',
                    data=changed_details
                )
            print(f"[DEBUG] Order saved with status: {order.status}")

            # Handle status change to 'washed' - washer marks as washed
            if status_changed_to_washed:
                # Track who washed the order
                if request.user.is_staff or (hasattr(request.user, 'staff_type') and request.user.staff_type == 'washer'):
                    order.washer = request.user
                    from django.utils import timezone
                    order.washed_at = timezone.now()
                    order.save(update_fields=['washer', 'washed_at'])
                    print(f"✓ Order {order.code} marked as washed by {request.user.username}")
                
                # Create notification for folder staff at the same location
                try:
                    from notifications.models import Notification
                    from django.contrib.auth import get_user_model
                    User = get_user_model()
                    
                    # Notify all folder staff at this location
                    folder_staff = User.objects.filter(
                        service_location=order.service_location,
                        staff_type='folder',
                        is_active=True
                    )
                    
                    services = ', '.join([s.name for s in order.services.all()]) if order.services.exists() else 'N/A'
                    
                    for folder in folder_staff:
                        Notification.objects.create(
                            user=folder,
                            order=order,
                            message=f"Order {order.code} ({services}) is ready for folding!",
                            notification_type='order_update'
                        )
                        print(f"✓ Notification sent to folder {folder.username} for order {order.code}")
                    
                    # Send SMS to folder staff
                    if folder_staff.exists():
                        try:
                            from services.sms_service import AfricasTalkingSMSService
                            
                            sms_service = AfricasTalkingSMSService()
                            customer_name = order.user.get_full_name() or order.user.username if order.user else 'Customer'
                            
                            sms_message = (
                                f"Order Ready for Folding!\n"
                                f"Order #: {order.code}\n"
                                f"Customer: {customer_name}\n"
                                f"Service: {services}\n"
                                f"Items: {order.quantity or order.items}\n"
                                f"Weight: {order.weight_kg}kg\n"
                                f"Please proceed with folding. Thank you!"
                            )
                            
                            for folder in folder_staff:
                                if hasattr(folder, 'phone') and folder.phone:
                                    sms_result = sms_service.send_sms(folder.phone, sms_message)
                                    if sms_result and sms_result.get('status') == 'success':
                                        print(f"✓ SMS sent to folder {folder.username}")
                        except Exception as e:
                            print(f"⚠ SMS service error notifying folder: {str(e)}")
                
                except Exception as e:
                    print(f"⚠ Error notifying folder staff: {str(e)}")
            
            # Handle status change to 'ready'
            if status_changed_to_ready:
                # Track who folded the order (for ready status set by folder)
                if hasattr(request.user, 'staff_type') and request.user.staff_type == 'folder':
                    order.folder = request.user
                    from django.utils import timezone
                    order.folded_at = timezone.now()
                    order.save(update_fields=['folder', 'folded_at'])
                    print(f"✓ Order {order.code} marked as ready by folder {request.user.username}")
                
                from notifications.models import Notification
                from django.contrib.auth import get_user_model
                User = get_user_model()
                
                assigned_rider = None
                
                # DISABLED: Auto-assignment of riders - now manual by admin
                # For manual orders created by staff, only auto-assign if delivery address was provided
                # if order.order_type == 'manual':
                #     print(f"[DEBUG] Order {order.code} is a manual order")
                #     print(f"[DEBUG] Order created by staff: {order.created_by.username if order.created_by else 'Unknown'}")
                #
                #     # Check if delivery address was provided (not the default "To be assigned")
                #     has_delivery_address = (
                #         order.dropoff_address and
                #         order.dropoff_address.lower() != 'to be assigned' and
                #         order.dropoff_address.strip() != ''
                #     )
                #
                #     if has_delivery_address:
                #         print(f"[DEBUG] Delivery address provided: {order.dropoff_address}")
                #         print(f"[DEBUG] Assigning to available rider...")
                #         # Only auto-assign if delivery address was provided
                #         if not order.rider and order.service_location:
                #             available_riders = User.objects.filter(
                #                 role='rider',
                #                 service_location=order.service_location,
                #                 is_active=True
                #             ).select_related('rider_profile').order_by('rider_profile__completed_jobs')
                #
                #             if available_riders.exists():
                #                 assigned_rider = available_riders.first()
                #                 order.rider = assigned_rider
                #                 # Update status from pending_assignment to requested if it was pending
                #                 if order.status == 'pending_assignment':
                #                     order.status = 'requested'
                #                 order.save(update_fields=['rider', 'status'])
                #                 print(f"✓ Order {order.code} assigned to rider {assigned_rider.username}")
                #             else:
                #                 print(f"⚠ No available riders in {order.service_location.name}")
                #     else:
                #         print(f"[DEBUG] No delivery address - order stays with staff creator")
                #
                # # If order doesn't have a rider assigned, assign it to an available rider in the same location
                # elif not order.rider and order.service_location:
                #     print(f"[DEBUG] No rider assigned yet, finding available rider...")
                #     available_riders = User.objects.filter(
                #         role='rider',
                #         service_location=order.service_location,
                #         is_active=True
                #     ).select_related('rider_profile').order_by('rider_profile__completed_jobs')
                #
                #     print(f"[DEBUG] Available riders in {order.service_location.name}: {available_riders.count()}")
                #
                #     if available_riders.exists():
                #         assigned_rider = available_riders.first()
                #         order.rider = assigned_rider
                #         # Update status from pending_assignment to requested if it was pending
                #         if order.status == 'pending_assignment':
                #             order.status = 'requested'
                #         order.save(update_fields=['rider', 'status'])
                #         print(f"✓ Order {order.code} assigned to rider {assigned_rider.username}")
                #     else:
                #         print(f"⚠ No available riders in {order.service_location.name} for order {order.code}")
                # else:
                #     # Rider already assigned, use existing rider
                #     assigned_rider = order.rider
                #     if assigned_rider:
                #         print(f"[DEBUG] Rider already assigned: {assigned_rider.username}")
                #
                # # Send notification to rider if assigned
                # if assigned_rider:
                #     message = f"Order {order.code} is ready for delivery! Pickup from: {order.pickup_address}"
                #     notification = Notification.objects.create(
                #         user=assigned_rider,
                #         order=order,
                #         message=message,
                #         notification_type='order_update'
                #     )
                #     print(f"✓ Notification (ID: {notification.id}) sent to rider {assigned_rider.username} for order {order.code}")
                #
                #     # Send SMS to rider if phone number exists
                #     print(f"[DEBUG] Checking rider phone: {assigned_rider.phone if hasattr(assigned_rider, 'phone') else 'No phone attribute'}")
                #     if assigned_rider.phone:  # type: ignore
                #         try:
                #             from services.sms_service import AfricasTalkingSMSService
                #
                #             print(f"[DEBUG] Initializing SMS service for rider...")
                #             sms_service = AfricasTalkingSMSService()
                #             print(f"[DEBUG] Sending order ready notification to {assigned_rider.phone}...")
                #
                #             sms_result = sms_service.send_order_ready_notification(
                #                 assigned_rider.phone,  # type: ignore
                #                 order,
                #                 assigned_rider.get_full_name() or assigned_rider.username
                #             )
                #
                #             print(f"[DEBUG] SMS result: {sms_result}")
                #
                #             if sms_result and sms_result.get('status') == 'success':
                #                 print(f"✓ SMS sent to rider {assigned_rider.username} ({assigned_rider.phone})")  # type: ignore
                #             else:
                #                 error_msg = sms_result.get('message', 'Unknown error') if sms_result else 'No response'
                #                 print(f"⚠ Failed to send SMS to rider: {error_msg}")
                #         except Exception as e:
                #             print(f"⚠ SMS service error for rider {assigned_rider.username}: {str(e)}")
                #             import traceback
                #             traceback.print_exc()
                #     else:
                #         print(f"⚠ Rider {assigned_rider.username} has no phone number registered")
                # else:
                #     print(f"⚠ No rider to send notification to for order {order.code}")

                # record assignment event
                if assigned_rider:
                    from .models import OrderEvent
                    OrderEvent.objects.create(
                        order=order,
                        actor=request.user if request.user.is_authenticated else None,
                        event_type='assigned_rider',
                        data={'rider_id': assigned_rider.id, 'rider_username': assigned_rider.username}  # type: ignore
                    )
                
                # Send SMS to customer notifying that order is ready with invoice
                if order.user and order.user.phone:  # type: ignore
                    try:
                        from services.sms_service import AfricasTalkingSMSService
                        
                        sms_service = AfricasTalkingSMSService()
                        sms_result = sms_service.send_order_ready_for_customer(
                            order.user.phone,  # type: ignore
                            order
                        )
                        
                        if sms_result and sms_result.get('status') == 'success':
                            print(f"✓ Order ready notification with invoice sent to customer {order.user.username}")
                        else:
                            error_msg = sms_result.get('message', 'Unknown error') if sms_result else 'No response'
                            print(f"⚠ Failed to send order ready SMS to customer: {error_msg}")
                    except Exception as e:
                        print(f"⚠ SMS service error for order ready notification: {str(e)}")
                        import traceback
                        traceback.print_exc()
                else:
                    print(f"⚠ Customer {order.user.username if order.user else 'Unknown'} has no phone number registered")
            
            # Handle status change to 'delivered' - send SMS to customer
            status_changed_to_delivered = new_status and new_status.lower() == 'delivered' and old_status.lower() != 'delivered'
            if status_changed_to_delivered and order.user and order.user.phone:  # type: ignore
                try:
                    from services.sms_service import AfricasTalkingSMSService
                    
                    sms_service = AfricasTalkingSMSService()
                    sms_result = sms_service.send_delivery_confirmation(
                        order.user.phone,  # type: ignore
                        order
                    )
                    
                    if sms_result and sms_result.get('status') == 'success':
                        print(f"✓ Delivery confirmation SMS sent to customer {order.user.username}")
                    else:
                        error_msg = sms_result.get('message', 'Unknown error') if sms_result else 'No response'
                        print(f"⚠ Failed to send delivery SMS: {error_msg}")
                except Exception as e:
                    print(f"⚠ SMS service error for delivery confirmation: {str(e)}")
                    import traceback
                    traceback.print_exc()

            serializer = OrderListSerializer(order)
            return Response(serializer.data)

        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            print(f"[ERROR] Exception in OrderUpdateView: {str(e)}")
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class OrderListCreateView(generics.ListCreateAPIView):
    """
    GET  -> list orders (filtered by location for staff)
    POST -> create order (anonymous allowed)
    """
    queryset = Order.objects.all().order_by("-created_at")
    # We'll enforce authentication for GET (listing) but still allow anonymous POST (create)
    permission_classes = [LocationBasedPermission]
    
    # Explicitly configure pagination for faster responses
    from rest_framework.pagination import PageNumberPagination
    class OrderPagination(PageNumberPagination):
        page_size = 20  # Reduced from default 50 for faster response
        page_size_query_param = 'page_size'
        max_page_size = 100
    
    pagination_class = OrderPagination
    
    def get_serializer_class(self):
        """Use lightweight serializer for list view, full serializer for detail view"""
        if self.request.method == 'GET':
            from .serializers import OrderListLightSerializer
            return OrderListLightSerializer
        return OrderCreateSerializer
    
    def get_serializer(self, *args, **kwargs):
        """
        Support ?fields= query parameter to request only specific fields
        Example: /orders/?fields=id,code,status,price
        This reduces response payload size and speeds up serialization
        """
        serializer_class = self.get_serializer_class()
        kwargs.setdefault('context', self.get_serializer_context())
        
        # Get fields parameter if provided
        fields_param = self.request.query_params.get('fields')
        if fields_param and self.request.method == 'GET':
            # Parse the fields list
            requested_fields = set(f.strip() for f in fields_param.split(',') if f.strip())
            
            # Create a dynamic serializer with only requested fields
            if requested_fields:
                class DynamicFieldsSerializer(serializer_class):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        
                        # Get all field names from the serializer
                        allowed_fields = set(self.fields.keys())
                        
                        # Calculate which fields to drop
                        fields_to_drop = allowed_fields - requested_fields
                        
                        # Remove fields not in the request
                        for field_name in fields_to_drop:
                            self.fields.pop(field_name, None)
                
                return DynamicFieldsSerializer(*args, **kwargs)
        
        return serializer_class(*args, **kwargs)

    def get_permissions(self):
        """
        Use stricter permissions for GET requests (require authentication) so
        anonymous users cannot list all orders. Allow anonymous POST to create orders.
        """
        if self.request.method == 'GET':
            return [permissions.IsAuthenticated(), LocationBasedPermission()]
        if self.request.method == 'POST':
            return [permissions.AllowAny(), LocationBasedPermission()]
        return [permissions.IsAuthenticated(), LocationBasedPermission()]

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        
        # Optimize queries with selective loading
        # Defer heavy text fields that aren't needed for list view
        queryset = queryset.defer(
            'description', 'washer_notes', 'folder_notes', 'fumigator_notes'
        ).select_related(
            'user', 'service', 'rider', 'service_location', 
            'pickup_rider', 'delivery_rider', 'created_by'
        )

        # Role-specific staff accounts may not have Django's is_staff flag set.
        staff_roles = {'admin', 'staff', 'washer', 'folder', 'fumigator'}
        is_location_staff = user.is_staff or user.has_any_role(staff_roles)

        # For staff users, filter by their service location
        if user.is_authenticated and is_location_staff and not user.is_superuser:
            print(f"\n[DEBUG Orders] Staff user: {user.username} (ID: {user.id})")
            print(f"[DEBUG Orders] Staff service_location: {user.service_location} (ID: {user.service_location.id if user.service_location else 'None'})")
            
            if user.service_location:
                # Filter by service location only - no complex Q() queries for performance
                queryset = queryset.filter(
                    service_location=user.service_location
                )
                print(f"[DEBUG Orders] Applied location filter for: {user.service_location}")
            else:
                print(f"[DEBUG Orders] ⚠️ Staff has no service_location assigned, returning no orders")
                return Order.objects.none()
        # For regular users, show only their orders
        elif user.is_authenticated and not is_location_staff:
            queryset = queryset.filter(user=user)

        # Apply code lookup only after enforcing the caller's normal access scope.
        code = self.request.query_params.get("code")
        if code:
            queryset = queryset.filter(code__iexact=code.strip())
        
        # === BACKEND FILTERING SUPPORT (for performance optimization) ===
        
        # Filter by status if provided
        status_filter = self.request.query_params.get("status")
        if status_filter:
            print(f"[DEBUG Orders] Filtering by status: {status_filter}")
            queryset = queryset.filter(status__iexact=status_filter.strip())
        
        # Filter by rider if provided (check both rider, pickup_rider, delivery_rider, and created_by for manual orders)
        rider_filter = self.request.query_params.get("rider")
        if rider_filter:
            print(f"[DEBUG Orders] Filtering by rider/staff: {rider_filter}")
            rider_query = models.Q(
                rider__username__icontains=rider_filter
            ) | models.Q(
                pickup_rider__username__icontains=rider_filter
            ) | models.Q(
                delivery_rider__username__icontains=rider_filter
            ) | models.Q(
                created_by__username__icontains=rider_filter
            )
            queryset = queryset.filter(rider_query)
        
        # Search by code or customer name if provided
        search_query = self.request.query_params.get("search")
        if search_query:
            print(f"[DEBUG Orders] Searching for: {search_query}")
            search_term = search_query.strip()
            queryset = queryset.filter(
                models.Q(code__icontains=search_term) |
                models.Q(customer_name__icontains=search_term) |
                models.Q(user__username__icontains=search_term) |
                models.Q(user__first_name__icontains=search_term) |
                models.Q(user__last_name__icontains=search_term)
            )

        date_from_value = self.request.query_params.get("date_from")
        date_to_value = self.request.query_params.get("date_to")
        try:
            date_from = parse_date(date_from_value) if date_from_value else None
        except ValueError:
            date_from = None
        if date_from_value and date_from is None:
            raise ValidationError({"date_from": "Date must use YYYY-MM-DD format."})

        try:
            date_to = parse_date(date_to_value) if date_to_value else None
        except ValueError:
            date_to = None
        if date_to_value and date_to is None:
            raise ValidationError({"date_to": "Date must use YYYY-MM-DD format."})
        if date_from and date_to and date_from > date_to:
            raise ValidationError({"date_to": "End date must be on or after the start date."})

        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)
        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)
        
        return queryset

    def perform_create(self, serializer):
        if serializer.validated_data.get('order_type') == 'partner':
            raise ValidationError({
                'order_type': 'Partner orders must be created through the partner order endpoint.'
            })

        # Automatically set the service_location based on the pickup address
        # You might want to implement a more sophisticated location assignment logic
        if self.request.user.is_authenticated:
            order = serializer.save(user=self.request.user)
        else:
            order = serializer.save()
        
        print(f"\n[DEBUG perform_create] Order {order.code} created")
        print(f"[DEBUG] Initial rider: {order.rider.username if order.rider else 'None'}")
        
        # AUTO-ASSIGN RIDER FOR ALL ORDERS WITHOUT A RIDER BEFORE SENDING SMS
        # This ensures the rider is assigned before we try to send SMS
        # Applies to both manual (staff-created) and online orders
        if not order.rider:
            try:
                from django.contrib.auth import get_user_model
                User = get_user_model()
                
                print(f"[DEBUG] Attempting to auto-assign rider for order {order.code}")
                print(f"[DEBUG] Order type: {order.order_type}, Has rider: {bool(order.rider)}")
                
                service_location = order.service_location
                print(f"[DEBUG] Initial service_location: {service_location}")
                
                # If no service_location, try to infer from user's location or pickup address
                if not service_location:
                    # Try to match from user's location field
                    if order.user and order.user.location:
                        user_location = order.user.location.lower().strip()
                        print(f"[DEBUG] Trying to find location matching user location: {user_location}")
                        service_location = Location.objects.filter(
                            name__icontains=user_location,
                            is_active=True
                        ).first()
                        print(f"[DEBUG] Found location from user: {service_location}")
                    
                    # If still no location, try to extract from pickup_address
                    if not service_location:
                        print(f"[DEBUG] Trying to find location from pickup_address: {order.pickup_address}")
                        locations = Location.objects.filter(is_active=True)
                        print(f"[DEBUG] Available locations: {[loc.name for loc in locations]}")
                        for loc in locations:
                            if loc.name.lower() in order.pickup_address.lower():
                                service_location = loc
                                print(f"[DEBUG] Found location from address: {service_location}")
                                break
                    
                    # If still no match, assign to the first active location
                    if not service_location:
                        print(f"[DEBUG] No location found, using first active location")
                        service_location = Location.objects.filter(is_active=True).first()
                        print(f"[DEBUG] First active location: {service_location}")
                
                # DISABLED: Auto-assignment of riders - now manual by admin
                # Get all riders assigned to this location, sorted by completed_jobs
                # if service_location:
                #     print(f"[DEBUG] Looking for riders in location: {service_location.name}")
                #     riders = User.objects.filter(
                #         role='rider',
                #         service_location=service_location,
                #         is_active=True
                #     ).select_related('rider_profile').order_by('rider_profile__completed_jobs')
                #
                #     print(f"[DEBUG] Found {riders.count()} riders in {service_location.name}")
                #     for rider in riders:
                #         print(f"[DEBUG]   - {rider.username} (completed_jobs: {rider.rider_profile.completed_jobs if hasattr(rider, 'rider_profile') else 'N/A'})")
                #
                #     if riders.exists():
                #         # Auto-assign to the first available rider (least busy)
                #         assigned_rider = riders.first()
                #         order.rider = assigned_rider
                #         order.service_location = service_location
                #         # Update status from pending_assignment to requested if it was pending
                #         if order.status == 'pending_assignment':
                #             order.status = 'requested'
                #         order.save(update_fields=['rider', 'service_location', 'status'])
                #         print(f"[ASSIGNED] Order {order.code} auto-assigned to rider {assigned_rider.username}")
                #     else:
                #         print(f"⚠ No active riders found in {service_location.name}")
                # else:
                #     print(f"⚠ No service_location found, cannot assign rider")
            
            except Exception as e:
                print(f"⚠ Error auto-assigning rider: {str(e)}")
                import traceback
                traceback.print_exc()
        
        print(f"[DEBUG] Rider after assignment: {order.rider.username if order.rider else 'None'}")
        print(f"[DEBUG] Rider phone: {order.rider.phone if order.rider and hasattr(order.rider, 'phone') else 'N/A'}")
        
        # Create in-app notifications for all three parties
        try:
            from notifications.models import Notification
            from django.contrib.auth import get_user_model
            User = get_user_model()
            
            # 1. Notify customer
            if order.user:
                Notification.objects.create(
                    user=order.user,
                    order=order,
                    message=f"Your order {order.code} has been placed successfully!",
                    notification_type='new_order'
                )
            
            # 2. Notify all admins
            admin_users = User.objects.filter(is_superuser=True, is_active=True)
            services = ', '.join([s.name for s in order.services.all()]) if order.services.exists() else 'N/A'
            
            for admin in admin_users:
                Notification.objects.create(
                    user=admin,
                    order=order,
                    message=f"📦 New online order {order.code} from {order.user.username if order.user else 'Guest'}",
                    notification_type='new_order'
                )
            
            # 3. Notify rider (if assigned)
            if order.rider:
                Notification.objects.create(
                    user=order.rider,
                    order=order,
                    message=f"Order {order.code} assigned to you!",
                    notification_type='order_assigned'
                )
        
        except Exception as e:
            print(f"⚠ Error creating order notifications: {str(e)}")
        
        # Send SMS to all three parties (admin, customer, and rider if assigned)
        try:
            from django.conf import settings
            from services.sms_service import AfricasTalkingSMSService, send_sms_to_admins
            from users.models import Location
            
            admin_phones = settings.ADMIN_PHONE_NUMBERS
            
            # Format services list
            services = ', '.join([s.name for s in order.services.all()]) if order.services.exists() else 'N/A'
            user_name = order.user.get_full_name() or order.user.username if order.user else order.customer_name or 'Customer'
            # Get customer phone from user.phone OR customer_phone field (for walk-in orders)
            user_phone = (order.user.phone if order.user and order.user.phone else None) or \
                         (order.customer_phone if order.customer_phone else None) or None
            
            # 1. Send SMS to CUSTOMER
            if user_phone and str(user_phone).strip():
                try:
                    from services.sms_service import format_phone_number
                    from django.utils import timezone
                    sms_service = AfricasTalkingSMSService()
                    # Format phone number to international format
                    formatted_phone = format_phone_number(user_phone)
                    order_url = f"https://www.wildwash.co.ke/orders/{order.code}"
                    
                    # Extract clean pickup address and calculate hours for estimated delivery
                    clean_pickup = order.pickup_address.split('(contact:')[0].strip() if order.pickup_address else 'N/A'
                    if order.estimated_delivery:
                        hours_diff = (order.estimated_delivery - timezone.now()).total_seconds() / 3600
                        est_time = f"{int(hours_diff)}hrs" if hours_diff > 0 else 'TBD'
                    else:
                        est_time = 'TBD'
                    
                    customer_message = (
                        f"WILDWASH SERVICES\n"
                        f"Order Confirmed!\n"
                        f"Order #: {order.code}\n"
                        f"Services: {services}\n"
                        f"Pickup: {clean_pickup}\n"
                        f"Price: KES {order.price or 'TBD'}\n"
                        f"Est. Delivery: {est_time}\n"
                        f"View: {order_url}\n"
                        f"We'll notify you when your order is ready!"
                    )
                    
                    result = sms_service.send_sms(formatted_phone, customer_message)
                    
                    if result and result.get('status') == 'success':
                        print(f"✓ Customer SMS sent to {formatted_phone} for order {order.code}")
                    else:
                        error_msg = result.get('message', 'Unknown error') if result else 'No response'
                        print(f"⚠ Failed to send customer SMS: {error_msg}")
                
                except Exception as sms_error:
                    print(f"⚠ Error sending customer SMS: {str(sms_error)}")
                    import traceback
                    traceback.print_exc()
            
            # 2. Send SMS to ADMIN
            if admin_phones:
                try:
                    from django.utils import timezone
                    sms_service = AfricasTalkingSMSService()
                    admin_url = f"https://www.wildwash.co.ke/orders/{order.code}"
                    
                    # Extract clean pickup address (remove contact info)
                    clean_pickup = order.pickup_address.split('(contact:')[0].strip() if order.pickup_address else 'N/A'
                    
                    # Calculate hours for estimated delivery
                    if order.estimated_delivery:
                        hours_diff = (order.estimated_delivery - timezone.now()).total_seconds() / 3600
                        est_time = f"{int(hours_diff)}hrs" if hours_diff > 0 else 'TBD'
                    else:
                        est_time = 'TBD'
                    
                    admin_message = (
                        f"WILDWASH SERVICES\n"
                        f"New Online Order Assigned!\n"
                        f"Order #: {order.code}\n"
                        f"Customer: {user_name}\n"
                        f"Phone: {user_phone or 'N/A'}\n"
                        f"Pickup: {clean_pickup}\n"
                        f"Dropoff: {order.dropoff_address}\n"
                        f"Services: {services}\n"
                        f"Items: {order.items}\n"
                        f"Price: KES {order.price or 'TBD'}\n"
                        f"Est. Delivery: {est_time}\n"
                        f"Status: {order.get_actual_status_display()}\n"
                        f"Manage: {admin_url}"
                    )
                    
                    send_sms_to_admins(sms_service, admin_message)
                
                except Exception as sms_error:
                    print(f"⚠ Error sending admin SMS: {str(sms_error)}")
                    import traceback
                    traceback.print_exc()
            
            # 3. Send SMS to ASSIGNED RIDER (if order has rider assigned)
            print(f"[DEBUG] Checking rider for SMS: {order.rider}")
            if order.rider:
                print(f"[DEBUG] Rider exists: {order.rider.username}")
                print(f"[DEBUG] Rider phone attribute: {hasattr(order.rider, 'phone')}")
                print(f"[DEBUG] Rider phone value: {order.rider.phone if hasattr(order.rider, 'phone') else 'NO PHONE ATTR'}")
                
                # Properly convert empty string to None
                rider_phone = order.rider.phone if hasattr(order.rider, 'phone') and order.rider.phone else None  # type: ignore
                rider_phone = None if rider_phone and not str(rider_phone).strip() else rider_phone  # type: ignore
                print(f"[DEBUG] Final rider_phone: {rider_phone}")
                
                if rider_phone and str(rider_phone).strip():
                    try:
                        from django.utils import timezone
                        print(f"[DEBUG] Attempting to send SMS to rider {order.rider.username} at {rider_phone}")
                        sms_service = AfricasTalkingSMSService()
                        rider_url = f"https://www.wildwash.co.ke/rider/orders/{order.code}"
                        
                        # Extract clean pickup address and calculate hours for estimated delivery
                        clean_pickup = order.pickup_address.split('(contact:')[0].strip() if order.pickup_address else 'N/A'
                        if order.estimated_delivery:
                            hours_diff = (order.estimated_delivery - timezone.now()).total_seconds() / 3600
                            est_time = f"{int(hours_diff)}hrs" if hours_diff > 0 else 'TBD'
                        else:
                            est_time = 'TBD'
                        
                        rider_name = order.rider.get_full_name() or order.rider.username if order.rider else 'Rider'
                        rider_message = (
                            f"WILDWASH SERVICES\n"
                            f"New Order Assigned!\n"
                            f"Order #: {order.code}\n"
                            f"Customer: {user_name}\n"
                            f"Phone: {user_phone or 'N/A'}\n"
                            f"Pickup: {clean_pickup}\n"
                            f"Dropoff: {order.dropoff_address}\n"
                            f"Services: {services}\n"
                            f"Items: {order.items}\n"
                            f"Price: KES {order.price or 'TBD'}\n"
                            f"Est. Delivery: {est_time}\n"
                            f"Accept: {rider_url}"
                        )
                        
                        result = sms_service.send_sms(rider_phone, rider_message)
                        
                        if result and result.get('status') == 'success':
                            print(f"✓ Rider SMS sent to {order.rider.username} ({rider_phone}) for order {order.code}")
                        else:
                            error_msg = result.get('message', 'Unknown error') if result else 'No response'
                            print(f"⚠ Failed to send rider SMS to {order.rider.username}: {error_msg}")
                    
                    except Exception as sms_error:
                        print(f"⚠ Error sending rider SMS to {order.rider.username}: {str(sms_error)}")
                        import traceback
                        traceback.print_exc()
                else:
                    print(f"[DEBUG] Rider {order.rider.username} has no phone number")
            else:
                print(f"[DEBUG] No rider assigned to order {order.code}")
        
        except Exception as e:
            print(f"⚠ Error in SMS notification block: {str(e)}")
            import traceback
            traceback.print_exc()

    def get_serializer_class(self):
        if self.request.method == "POST":
            return OrderCreateSerializer
        return OrderListSerializer

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["request"] = self.request
        return ctx


class OrderReviewView(APIView):
    permission_classes = [permissions.AllowAny]

    def get_order(self, request, code):
        order = Order.objects.get(code=code)
        if order.order_type == 'partner':
            return order
        if request.user.is_authenticated and order.user_id == request.user.id:
            return order
        raise Order.DoesNotExist

    def get(self, request, code):
        try:
            order = self.get_order(request, code)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)
        if order.order_type == 'partner' and not order.is_paid():
            return Response({'detail': 'You can review this order after payment is complete.'}, status=status.HTTP_400_BAD_REQUEST)
        if order.order_type != 'partner' and order.status != 'delivered':
            return Response({'detail': 'You can review an order after it is delivered.'}, status=status.HTTP_400_BAD_REQUEST)
        review = OrderReview.objects.filter(order=order).first()
        return Response(OrderReviewSerializer(review).data if review else None)

    def post(self, request, code):
        try:
            order = self.get_order(request, code)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)
        if order.order_type == 'partner' and not order.is_paid():
            return Response({'detail': 'You can review this order after payment is complete.'}, status=status.HTTP_400_BAD_REQUEST)
        if order.order_type != 'partner' and order.status != 'delivered':
            return Response({'detail': 'You can review an order after it is delivered.'}, status=status.HTTP_400_BAD_REQUEST)

        review = OrderReview.objects.filter(order=order).first()
        serializer = OrderReviewSerializer(
            instance=review,
            data={
                'rating': request.data.get('rating'),
                'feedback': request.data.get('feedback', '').strip(),
            },
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(
            order=order,
            customer=request.user if order.order_type != 'partner' else None,
        )
        return Response(serializer.data)


class OrderPaymentStatusView(APIView):
    """
    GET -> Get payment status for an order
    Retrieves the payment information associated with an order
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request, code, *args, **kwargs):
        try:
            # Try to get the order by code (order reference/id)
            order = Order.objects.get(code=code)
            
            # Check if user has permission to view this order
            if (
                order.order_type != 'partner'
                and request.user.is_authenticated
                and order.user != request.user
                and not request.user.is_staff
            ):
                return Response(
                    {'detail': 'You do not have permission to view this order'},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Return the latest attempt together with the cumulative order balance.
            from payments.models import Payment
            try:
                payment = Payment.objects.filter(order=order).latest('created_at')
                result = {
                    'status': payment.status,
                    'message': f'Payment is {payment.status}',
                    'checkout_request_id': payment.provider_reference,
                    'order_id': order.code,
                    'amount': float(payment.amount),
                    'delivery_requested': order.delivery_requested,
                    'payment_summary': order.get_payment_summary(),
                }
                return Response(result)
            except Payment.DoesNotExist:
                return Response({
                    'status': 'pending',
                    'message': 'No payment found for this order',
                    'checkout_request_id': '',
                    'order_id': order.code,
                    'amount': 0,
                    'delivery_requested': order.delivery_requested,
                    'payment_summary': order.get_payment_summary(),
                })
                
        except Order.DoesNotExist:
            return Response(
                {'detail': 'Order not found'},
                status=status.HTTP_404_NOT_FOUND
            )


class RequestDeliveryView(APIView):
    """
    POST -> Request delivery for a paid order
    Notifies the assigned rider via SMS and in-app notification
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, code, *args, **kwargs):
        try:
            # Try to get the order by code
            order = Order.objects.get(code=code)
            
            # Check if user has permission to request delivery for this order
            if order.user != request.user and not request.user.is_staff:
                return Response(
                    {'detail': 'You do not have permission to request delivery for this order'},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Check if delivery has already been requested
            if order.delivery_requested:
                return Response(
                    {'detail': 'Delivery has already been requested for this order'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            if not order.is_paid():
                return Response(
                    {'detail': 'The order must be fully paid before requesting delivery'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Check if order has an assigned rider
            if not order.rider:
                return Response(
                    {'detail': 'No rider assigned to this order yet'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Send SMS to rider requesting delivery
            rider = order.rider
            rider_phone = rider.phone if hasattr(rider, 'phone') else None  # type: ignore
            
            if rider_phone:
                try:
                    from services.sms_service import AfricasTalkingSMSService
                    
                    sms_service = AfricasTalkingSMSService()
                    
                    services = ', '.join([s.name for s in order.services.all()]) if order.services.exists() else 'N/A'
                    customer_name = order.user.get_full_name() or order.user.username if order.user else 'Customer'
                    customer_phone = order.user.phone if order.user and order.user.phone else 'N/A'  # type: ignore
                    
                    # Extract clean pickup address
                    clean_pickup = order.pickup_address.split('(contact:')[0].strip() if order.pickup_address else 'N/A'
                    
                    rider_url = f"https://www.wildwash.co.ke/rider/orders/{order.code}"
                    rider_message = (
                        f"Delivery Request!\n"
                        f"Order #: {order.code}\n"
                        f"Customer: {customer_name}\n"
                        f"Phone: {customer_phone}\n"
                        f"Pickup: {clean_pickup}\n"
                        f"Dropoff: {order.dropoff_address}\n"
                        f"Service: {services}\n"
                        f"Items: {order.quantity or order.items}\n"
                        f"Amount: KES {order.actual_price or order.price}\n"
                        f"Payment: ✓ Confirmed\n"
                        f"View: {rider_url}\n"
                        f"Please proceed with delivery. Thank you!"
                    )
                    
                    sms_result = sms_service.send_sms(rider_phone, rider_message)
                    
                    if not (sms_result and sms_result.get('status') == 'success'):
                        return Response(
                            {'detail': f'Failed to notify rider: {sms_result.get("message", "Unknown error") if sms_result else "No response"}'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR
                        )
                    
                    print(f"✓ Delivery request SMS sent to rider {rider.username} ({rider_phone}) for order {order.code}")
                
                except Exception as e:
                    print(f"⚠ SMS service error for delivery request: {str(e)}")
                    import traceback
                    traceback.print_exc()
                    return Response(
                        {'detail': f'Error sending notification to rider: {str(e)}'},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR
                    )
            else:
                return Response(
                    {'detail': 'Rider has no phone number registered'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Create in-app notification for rider
            try:
                from notifications.models import Notification
                Notification.objects.create(
                    user=rider,
                    order=order,
                    message=f"Customer {order.user.username if order.user else 'Customer'} requested delivery for order {order.code}",
                    notification_type='delivery_request'
                )
                print(f"✓ Delivery request notification sent to rider {rider.username} for order {order.code}")
            except Exception as e:
                print(f"⚠ Error creating notification: {str(e)}")
            
            # Send SMS to admin about delivery request
            try:
                from django.conf import settings
                from services.sms_service import AfricasTalkingSMSService, send_sms_to_admins
                
                admin_phones = settings.ADMIN_PHONE_NUMBERS
                
                if admin_phones:
                    sms_service = AfricasTalkingSMSService()
                    
                    services = ', '.join([s.name for s in order.services.all()]) if order.services.exists() else 'N/A'
                    customer_name = order.user.get_full_name() or order.user.username if order.user else 'Customer'
                    rider_name = rider.get_full_name() or rider.username
                    
                    admin_message = (
                        f"📦 DELIVERY REQUEST!\n"
                        f"Order #: {order.code}\n"
                        f"Customer: {customer_name}\n"
                        f"Rider: {rider_name}\n"
                        f"Service: {services}\n"
                        f"Pickup: {order.pickup_address}\n"
                        f"Dropoff: {order.dropoff_address}\n"
                        f"Amount: KES {order.actual_price or order.price}\n"
                        f"Payment: ✓ Confirmed\n"
                        f"Status: Ready for pickup/delivery"
                    )
                    
                    send_sms_to_admins(sms_service, admin_message)
                else:
                    print(f"⚠ Admin phone number not configured")
            
            except Exception as e:
                print(f"⚠ SMS service error sending admin notification: {str(e)}")
                import traceback
                traceback.print_exc()
            
            # Mark delivery as requested
            from django.utils import timezone
            order.delivery_requested = True
            order.delivery_requested_at = timezone.now()
            order.save(update_fields=['delivery_requested', 'delivery_requested_at'])
            
            print(f"✓ Delivery request marked as complete for order {order.code}")
            
            return Response({
                'status': 'success',
                'message': f'Delivery request sent to rider {rider.get_full_name() or rider.username}',
                'rider_name': rider.get_full_name() or rider.username,
                'rider_phone': rider_phone,
            })
        
        except Order.DoesNotExist:
            return Response(
                {'detail': 'Order not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            print(f"[ERROR] Exception in RequestDeliveryView: {str(e)}")
            return Response(
                {'detail': str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
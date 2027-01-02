# orders/serializers.py
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from django.contrib.auth import get_user_model
from zoneinfo import ZoneInfo
from .models import (
    Order,
    OrderItem,
    OrderReview,
    ScheduleEntry,
    ScheduleEntryRating,
    ScheduleMessageTemplate,
    ScheduleSource,
    ScheduleTeam,
)
from services.models import Service
from users.models import Location
from decimal import Decimal

User = get_user_model()
SCHEDULE_STAFF_ROLES = ('admin', 'staff', 'washer', 'folder', 'fumigator', 'rider')


def schedule_staff_queryset():
    return User.objects.filter(is_active=True).filter(
        Q(is_staff=True)
        | Q(role__in=SCHEDULE_STAFF_ROLES)
        | Q(role_grants__role__in=SCHEDULE_STAFF_ROLES)
    ).exclude(is_superuser=True).distinct()


class ScheduleStaffOptionSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    roles = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ['id', 'name', 'roles', 'staff_type']

    def get_name(self, obj):
        return f'{obj.first_name} {obj.last_name}'.strip() or obj.username

    def get_roles(self, obj):
        return obj.roles


class ScheduleTeamSerializer(serializers.ModelSerializer):
    members = serializers.PrimaryKeyRelatedField(
        queryset=schedule_staff_queryset(),
        many=True,
        required=False,
    )
    member_details = ScheduleStaffOptionSerializer(source='members', many=True, read_only=True)

    class Meta:
        model = ScheduleTeam
        fields = ['id', 'name', 'members', 'member_details']
        read_only_fields = ['id', 'member_details']


class ScheduleSourceSerializer(serializers.ModelSerializer):
    class Meta:
        model = ScheduleSource
        fields = ['id', 'name', 'created_at']
        read_only_fields = ['id', 'created_at']

    def validate_name(self, value):
        name = value.strip()
        if not name:
            raise serializers.ValidationError('Source name cannot be empty.')

        built_in_names = {
            text.casefold()
            for value, label in ScheduleEntry.SOURCE_CHOICES
            for text in (value, label)
            if text
        }
        if name.casefold() in built_in_names:
            raise serializers.ValidationError('This source is already available as a built-in option.')
        if ScheduleSource.objects.filter(name__iexact=name).exclude(
            pk=getattr(self.instance, 'pk', None),
        ).exists():
            raise serializers.ValidationError('A source with this name already exists.')
        return name


class ScheduleMessageTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = ScheduleMessageTemplate
        fields = ['id', 'name', 'category', 'message', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_message(self, value):
        if not value.strip():
            raise serializers.ValidationError('Template message cannot be empty.')
        return value.strip()

    def validate_category(self, value):
        if (
            self.instance
            and value != self.instance.category
            and (
                self.instance.reminder_entries.exists()
                or self.instance.rating_entries.exists()
            )
        ):
            raise serializers.ValidationError(
                'The message type cannot change while this template is assigned to scheduled orders.'
            )
        return value


class ScheduleEntrySerializer(serializers.ModelSerializer):
    services = serializers.PrimaryKeyRelatedField(
        queryset=Service.objects.all(),
        many=True,
        required=False,
    )
    service_details = serializers.SerializerMethodField()
    estimated_total = serializers.SerializerMethodField()
    rider_sms_sent = serializers.SerializerMethodField()
    customer_rating = serializers.SerializerMethodField()
    assigned_staff = serializers.PrimaryKeyRelatedField(
        queryset=schedule_staff_queryset(),
        many=True,
        required=False,
    )
    assigned_teams = serializers.PrimaryKeyRelatedField(
        queryset=ScheduleTeam.objects.all(),
        many=True,
        required=False,
    )
    reminder_template = serializers.PrimaryKeyRelatedField(
        queryset=ScheduleMessageTemplate.objects.filter(
            category=ScheduleMessageTemplate.CATEGORY_REMINDER,
        ),
        required=False,
        allow_null=True,
    )
    rating_template = serializers.PrimaryKeyRelatedField(
        queryset=ScheduleMessageTemplate.objects.filter(
            category=ScheduleMessageTemplate.CATEGORY_RATING,
        ),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = ScheduleEntry
        fields = [
            'id',
            'order_code',
            'title',
            'customer',
            'source',
            'phone',
            'building',
            'street',
            'location',
            'location_latitude',
            'location_longitude',
            'location_confirmed_at',
            'reference',
            'date',
            'time',
            'completed',
            'rider_amount_paid',
            'automatic_reminder_enabled',
            'reminder_template',
            'reminder_lead_minutes',
            'reminder_message',
            'reminder_sent_at',
            'automatic_reminder_sent_at',
            'automatic_reminder_last_error',
            'rating_request_sent_at',
            'rating_request_last_error',
            'customer_rating',
            'rating_template',
            'assigned_staff',
            'assigned_teams',
            'services',
            'service_details',
            'estimated_total',
            'rider_sms_sent',
            'created_by',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'order_code',
            'service_details',
            'estimated_total',
            'rider_sms_sent',
            'location_latitude',
            'location_longitude',
            'location_confirmed_at',
            'reminder_sent_at',
            'automatic_reminder_sent_at',
            'automatic_reminder_last_error',
            'rating_request_sent_at',
            'rating_request_last_error',
            'created_by',
            'created_at',
            'updated_at',
        ]

    def validate_reminder_message(self, value):
        if len(value) > 1600:
            raise serializers.ValidationError('Reminder messages cannot exceed 1600 characters.')
        return value

    def get_customer_rating(self, obj):
        try:
            review = obj.customer_rating
        except ScheduleEntryRating.DoesNotExist:
            return None
        return {
            'rating': review.rating,
            'feedback': review.feedback,
            'created_at': review.created_at,
            'updated_at': review.updated_at,
        }

    def get_service_details(self, obj):
        return [
            {
                'id': service.id,
                'name': service.name,
                'price': service.price,
            }
            for service in obj.services.all()
        ]

    def get_estimated_total(self, obj):
        return sum((service.price for service in obj.services.all()), Decimal('0.00'))

    def get_rider_sms_sent(self, obj):
        return getattr(obj, '_rider_sms_sent', None)

    def create(self, validated_data):
        services = validated_data.pop('services', [])
        if not validated_data.get('order_code'):
            validated_data['order_code'] = ScheduleEntry.generate_order_code()
        entry = super().create(validated_data)
        entry.services.set(services)
        return entry

    def validate(self, attrs):
        phone = attrs.get('phone', getattr(self.instance, 'phone', ''))
        automatic_reminder_enabled = attrs.get(
            'automatic_reminder_enabled',
            getattr(self.instance, 'automatic_reminder_enabled', False),
        )
        if automatic_reminder_enabled and not phone.strip():
            raise serializers.ValidationError({
                'phone': 'A phone number is required to enable automatic reminders.',
            })
        return attrs

    def update(self, instance, validated_data):
        event_fields = ('title', 'phone', 'date', 'time')
        if any(
            field in validated_data and validated_data[field] != getattr(instance, field)
            for field in event_fields
        ):
            instance.reminder_sent_at = None
            instance.location_request_token_hash = ''
            instance.location_request_expires_at = None
        reminder_fields = event_fields + (
            'automatic_reminder_enabled',
            'reminder_template',
            'reminder_lead_minutes',
            'reminder_message',
        )
        if any(
            field in validated_data and validated_data[field] != getattr(instance, field)
            for field in reminder_fields
        ):
            instance.automatic_reminder_sent_at = None
            instance.automatic_reminder_last_error = ''
        if (
            'location' in validated_data
            and validated_data['location'] != instance.location
        ):
            instance.location_latitude = None
            instance.location_longitude = None
            instance.location_confirmed_at = None
        if validated_data.get('completed') is True:
            instance.location_request_token_hash = ''
            instance.location_request_expires_at = None
        return super().update(instance, validated_data)


class PublicScheduleBookingSerializer(serializers.ModelSerializer):
    customer = serializers.CharField(max_length=80)
    phone = serializers.CharField(max_length=20)
    building = serializers.CharField(max_length=100)
    street = serializers.CharField(max_length=255)
    services = serializers.PrimaryKeyRelatedField(
        queryset=Service.objects.all(),
        many=True,
        required=False,
    )
    source = serializers.ChoiceField(
        choices=ScheduleEntry.SOURCE_CHOICES,
        required=False,
        allow_blank=True,
        default='',
    )
    location_latitude = serializers.FloatField(min_value=-90, max_value=90)
    location_longitude = serializers.FloatField(min_value=-180, max_value=180)

    class Meta:
        model = ScheduleEntry
        fields = [
            'title',
            'services',
            'customer',
            'source',
            'phone',
            'building',
            'street',
            'location_latitude',
            'location_longitude',
            'date',
            'time',
        ]

    def validate(self, attrs):
        nairobi_now = timezone.localtime(timezone.now(), ZoneInfo('Africa/Nairobi'))
        booking_date = attrs['date']
        booking_time = attrs['time']
        if booking_date < nairobi_now.date():
            raise serializers.ValidationError({'date': 'Choose today or a future date.'})
        if booking_date == nairobi_now.date() and booking_time <= nairobi_now.time().replace(second=0, microsecond=0):
            raise serializers.ValidationError({'time': 'Choose a future time in East Africa time.'})
        return attrs

    def create(self, validated_data):
        services = validated_data.pop('services', [])
        validated_data['location'] = f"{validated_data['building']}, {validated_data['street']}"
        entry = super().create(validated_data)
        entry.services.set(services)
        return entry


class StaffScheduleEntrySerializer(serializers.ModelSerializer):
    service_details = serializers.SerializerMethodField()
    estimated_total = serializers.SerializerMethodField()

    class Meta:
        model = ScheduleEntry
        fields = [
            'id',
            'order_code',
            'title',
            'customer',
            'source',
            'phone',
            'building',
            'street',
            'location',
            'location_latitude',
            'location_longitude',
            'location_confirmed_at',
            'reference',
            'services',
            'service_details',
            'estimated_total',
            'date',
            'time',
            'completed',
            'rider_amount_paid',
        ]
        read_only_fields = [
            field
            for field in fields
            if field not in ('completed', 'rider_amount_paid')
        ]

    def get_service_details(self, obj):
        return [
            {
                'id': service.id,
                'name': service.name,
                'price': service.price,
            }
            for service in obj.services.all()
        ]

    def get_estimated_total(self, obj):
        return sum((service.price for service in obj.services.all()), Decimal('0.00'))


class ScheduleLocationConfirmationSerializer(serializers.Serializer):
    address = serializers.CharField(max_length=255, allow_blank=True, required=False, default='')
    latitude = serializers.FloatField(min_value=-90, max_value=90)
    longitude = serializers.FloatField(min_value=-180, max_value=180)


class ScheduleEntryRatingSerializer(serializers.Serializer):
    rating = serializers.IntegerField(min_value=1, max_value=5)
    feedback = serializers.CharField(max_length=1000, allow_blank=True, required=False, default='')


class OrderReviewSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderReview
        fields = ['rating', 'feedback', 'created_at', 'updated_at']
        read_only_fields = ['created_at', 'updated_at']

    def validate_rating(self, value):
        if value < 1 or value > 5:
            raise serializers.ValidationError('Rating must be between 1 and 5.')
        return value


class OrderListLightSerializer(serializers.ModelSerializer):
    """
    Lightweight serializer for order lists - only essential fields for performance
    Used for staff dashboards and mobile apps where we need fast response times
    Reduces response size by 70-80% compared to full OrderListSerializer
    """
    status = serializers.CharField()
    service_name = serializers.CharField(source="service.name", read_only=True, allow_null=True)
    user_name = serializers.SerializerMethodField()
    rider_name = serializers.SerializerMethodField()
    created_by = serializers.SerializerMethodField()
    user = serializers.SerializerMethodField()
    service_location = serializers.SerializerMethodField()
    
    def get_user_name(self, obj):
        if not obj.user:
            return obj.customer_name or "Unknown"
        return f"{obj.user.first_name} {obj.user.last_name}".strip() or obj.user.username
    
    def get_rider_name(self, obj):
        rider = obj.delivery_rider or obj.pickup_rider or obj.rider
        if not rider:
            return "Unassigned"
        return f"{rider.first_name} {rider.last_name}".strip() or rider.username

    def get_created_by(self, obj):
        if not obj.created_by:
            return None
        return {
            "username": obj.created_by.username,
            "first_name": obj.created_by.first_name,
            "last_name": obj.created_by.last_name,
        }

    def get_user(self, obj):
        if not obj.user:
            return None
        return {
            "id": obj.user_id,
            "username": obj.user.username,
            "first_name": obj.user.first_name,
            "last_name": obj.user.last_name,
            "phone": obj.user.phone,
            "location": obj.user.location,
            "pickup_latitude": obj.user.pickup_latitude,
            "pickup_longitude": obj.user.pickup_longitude,
        }

    def get_service_location(self, obj):
        if not obj.service_location:
            return None
        return {
            "id": obj.service_location_id,
            "name": obj.service_location.name,
            "region": obj.service_location.region,
        }
    
    class Meta:
        model = Order
        fields = [
            "id", "code", "status", "created_at", "customer_name", "service_name",
            "user_name", "user", "rider_name", "service_location", "price",
            "actual_price", "is_paid", "order_type", "created_by",
            "pickup_latitude", "pickup_longitude",
        ]


class OrderCreateSerializer(serializers.ModelSerializer):
    # Accept multiple services via 'services' field
    services = serializers.PrimaryKeyRelatedField(
        queryset=Service.objects.all(),
        many=True,
        write_only=True,
        required=False
    )
    # Keep 'service' for backward compatibility (single service)
    service = serializers.PrimaryKeyRelatedField(
        queryset=Service.objects.all(),
        required=False
    )
    service_location = serializers.PrimaryKeyRelatedField(
        queryset=Location.objects.filter(is_active=True),
        required=False
    )
    # Accept service quantities as a list of {service_id, quantity} objects
    service_quantities = serializers.ListField(
        child=serializers.DictField(child=serializers.IntegerField()),
        write_only=True,
        required=False
    )
    total_price = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Order
        fields = [
            "id",
            "code",
            "service",
            "services",
            "service_location",
            "description",
            "pickup_address",
            "pickup_latitude",
            "pickup_longitude",
            "dropoff_address",
            "requested_pickup_at",
            "urgency",
            "items",
            "package",
            "weight_kg",
            "price",
            "actual_price",
            "total_price",
            "estimated_delivery",
            "service_quantities",
            "payment_method",
            # Manual order fields
            "order_type",
            "drop_off_type",
            "customer_name",
            "customer_phone",
        ]
        read_only_fields = ["id", "code", "total_price"]

    def validate(self, data):
        # basic sanity defaults / checks
        if data.get("items") is None:
            data["items"] = 1
        if data.get("items", 0) < 1:
            raise serializers.ValidationError({"items": "Must be at least 1"})
        
        # Check if this is a manual order
        order_type = data.get("order_type", "online")
        
        if order_type in ("manual", "partner"):
            # Manual orders require customer details instead of services
            if not data.get("customer_name"):
                raise serializers.ValidationError({"customer_name": "Customer name is required for manual orders"})
            if not data.get("customer_phone"):
                raise serializers.ValidationError({"customer_phone": "Customer phone is required for manual orders"})
            if order_type == "partner":
                request = self.context.get("request")
                user = getattr(request, "user", None)
                is_partner = user and getattr(user, "is_authenticated", False) and (
                    getattr(user, "role", None) == "washer"
                    or getattr(user, "staff_type", None) == "washer"
                )
                if not is_partner or not getattr(user, "service_location", None):
                    raise serializers.ValidationError({
                        "order_type": "Only approved partners with an assigned service location can create partner orders."
                    })
                services = data.get("services") or ([data["service"]] if data.get("service") else [])
                if not services:
                    raise serializers.ValidationError({"services": "At least one service must be provided"})
                quantities = {service.pk: 1 for service in services}
                for item in data.get("service_quantities", []):
                    service_id = item.get("service_id")
                    quantity = item.get("quantity", 1)
                    if service_id not in quantities:
                        raise serializers.ValidationError({
                            "service_quantities": "Quantities must refer to a selected service."
                        })
                    if quantity < 1:
                        raise serializers.ValidationError({
                            "service_quantities": "Service quantities must be at least one."
                        })
                    quantities[service_id] = quantity
                data["price"] = sum(
                    (service.price * quantities[service.pk] for service in services),
                    Decimal("0"),
                )
        else:
            # Online orders require at least one service
            services = data.get("services", [])
            service = data.get("service")
            if not services and not service:
                raise serializers.ValidationError(
                    {"services": "At least one service must be provided"}
                )
        
        # allow weight_kg and price to be null for backend calculation
        return data

    def create(self, validated_data):
        """
        Attach order to:
         - request.user if authenticated (for manual orders by staff), else
         - a single guest user (created if missing) for online orders.
        Automatically set service_location from user's service_location.
        """
        request = self.context.get("request")
        user = getattr(request, "user", None)
        order_type = validated_data.get("order_type", "online")

        # Track the partner or staff member who created a non-cart order.
        created_by_user = None
        if order_type == "manual" and user and getattr(user, "is_authenticated", False):
            created_by_user = user
            # Manual orders don't necessarily need a user linked
            if 'user' not in validated_data or validated_data['user'] is None:
                # Create or get guest user for manual orders
                guest_username = "guest_orders"
                guest_email = "guest@wildwash.local"
                guest_user, created = User.objects.get_or_create(
                    username=guest_username,
                    defaults={"email": guest_email, "is_active": False},
                )
                if created:
                    guest_user.set_unusable_password()
                    guest_user.save()
                validated_data['user'] = guest_user
        elif order_type == "partner":
            created_by_user = user
            validated_data['user'] = None
        else:
            # For online orders, use normal user handling
            if not (user and getattr(user, "is_authenticated", False)):
                guest_username = "guest_orders"
                guest_email = "guest@wildwash.local"
                guest_user, created = User.objects.get_or_create(
                    username=guest_username,
                    defaults={"email": guest_email, "is_active": False},
                )
                if created:
                    guest_user.set_unusable_password()
                    guest_user.save()
                user = guest_user

            if 'user' not in validated_data:
                validated_data['user'] = user
        
        # Auto-set service_location from staff's service_location for manual orders
        if 'service_location' not in validated_data or not validated_data['service_location']:
            if order_type in ("manual", "partner") and created_by_user and created_by_user.service_location:
                # Staff-created orders inherit the creator's service location.
                validated_data['service_location'] = created_by_user.service_location
            elif user and user.service_location:
                # For online orders, use user's service_location
                validated_data['service_location'] = user.service_location
            elif user and user.location:
                # Try to infer from user's location field
                user_location = user.location.lower().strip()
                from users.models import Location
                inferred_location = Location.objects.filter(
                    name__icontains=user_location,
                    is_active=True
                ).first()
                if inferred_location:
                    validated_data['service_location'] = inferred_location
            else:
                # Try to infer from pickup_address
                pickup_address = validated_data.get('pickup_address', '').lower()
                from users.models import Location
                locations = Location.objects.filter(is_active=True)
                for loc in locations:
                    if loc.name.lower() in pickup_address:
                        validated_data['service_location'] = loc
                        break
        
        # Extract services list for M2M
        services = validated_data.pop('services', [])
        # Extract service_quantities if provided
        service_quantities = validated_data.pop('service_quantities', [])
        
        # If no services in list but single service provided, use that
        if not services and 'service' in validated_data and order_type != "manual":
            services = [validated_data['service']]

        if order_type == "partner" and user and getattr(user, "is_authenticated", False):
            validated_data['washer'] = user
            created_by_user = user
        
        # Track created_by for manual orders
        if created_by_user:
            validated_data['created_by'] = created_by_user
        
        # Staff- and partner-created orders start in the assignment queue.
        if order_type in ("manual", "partner"):
            validated_data['status'] = 'pending_assignment'
        
        # Create the order
        order = Order.objects.create(**validated_data)
        
        # Add services to the order (skip for manual orders)
        if services:
            order.services.set(services)
            # Set the primary service to the first one for backward compatibility
            if not order.service:
                order.service = services[0]
                order.save(update_fields=['service'])
            
            # Create OrderItem entries with quantities
            if service_quantities:
                for sq in service_quantities:
                    service_id = sq.get('service_id')
                    quantity = sq.get('quantity', 1)
                    if service_id and quantity > 0:
                        try:
                            service = Service.objects.get(pk=service_id)
                            OrderItem.objects.update_or_create(
                                order=order,
                                service=service,
                                defaults={'quantity': quantity}
                            )
                        except Service.DoesNotExist:
                            pass
            else:
                # If no quantities provided, create OrderItems with default quantity of 1
                for service in services:
                    OrderItem.objects.update_or_create(
                        order=order,
                        service=service,
                        defaults={'quantity': 1}
                    )
        
        return order

    def get_total_price(self, obj):
        """Calculate total price from all services"""
        total = sum(service.price for service in obj.services.all())
        return float(total) if total else 0


class OrderItemSerializer(serializers.ModelSerializer):
    service_name = serializers.CharField(source='service.name', read_only=True)
    service_price = serializers.SerializerMethodField()
    
    class Meta:
        model = OrderItem
        fields = ['id', 'service', 'service_name', 'service_price', 'quantity']
        read_only_fields = ['id']
    
    def get_service_price(self, obj):
        return float(obj.service.price) if obj.service.price else 0


def laundry_location_address_for_order(order):
    partner = order.washer
    partner_address = (
        (partner.pickup_address or '').strip()
        or (partner.location or '').strip()
    ) if partner else ''
    partner_name = (partner.business_name or '').strip() if partner else ''
    if partner_address:
        return f'{partner_name} - {partner_address}' if partner_name else partner_address

    location = order.service_location
    if not location:
        return None
    location_name = ', '.join(filter(None, [location.name, location.region]))
    location_description = (location.description or '').strip()
    return f'{location_name} - {location_description}' if location_description else location_name


class OrderListSerializer(serializers.ModelSerializer):
    package = serializers.SerializerMethodField()
    price_display = serializers.SerializerMethodField()
    total_price = serializers.SerializerMethodField()
    actual_price = serializers.SerializerMethodField()
    status = serializers.CharField()
    service_name = serializers.CharField(source="service.name", read_only=True, allow_null=True)
    services_list = serializers.SerializerMethodField()
    user = serializers.SerializerMethodField()
    service_location = serializers.SerializerMethodField()
    laundry_location_address = serializers.SerializerMethodField()
    rider = serializers.SerializerMethodField()
    pickup_rider = serializers.SerializerMethodField()
    delivery_rider = serializers.SerializerMethodField()
    created_by = serializers.SerializerMethodField()
    pickup_location = serializers.SerializerMethodField()
    dropoff_location = serializers.SerializerMethodField()
    timeline = serializers.SerializerMethodField()
    order_items = serializers.SerializerMethodField()
    is_paid = serializers.SerializerMethodField()
    payment_summary = serializers.SerializerMethodField()
    washer_name = serializers.SerializerMethodField()
    folder_name = serializers.SerializerMethodField()
    fumigator_name = serializers.SerializerMethodField()
    rider_name = serializers.SerializerMethodField()
    staff_input_details = serializers.SerializerMethodField()
    
    def get_is_paid(self, obj):
        """Return whether successful payments cover the current order total."""
        return obj.is_paid()

    def get_payment_summary(self, obj):
        return obj.get_payment_summary()
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Cache services and rider data to avoid multiple DB hits
        if isinstance(self.instance, (list, tuple)):
            self._services_cache = {}
            for order in self.instance:
                self._services_cache[order.id] = list(order.services.all().values('id', 'name', 'price'))
        elif hasattr(self.instance, 'all'):
            self._services_cache = {}
            for order in self.instance.all():
                self._services_cache[order.id] = list(order.services.all().values('id', 'name', 'price'))
        elif self.instance:
            self._services_cache = {self.instance.id: list(self.instance.services.all().values('id', 'name', 'price'))}

    def get_user(self, obj):
        if not obj.user:
            return None
        return {
            'username': obj.user.username,
            'phone': obj.user.phone,
            'location': obj.user.location,
            'first_name': obj.user.first_name,
            'last_name': obj.user.last_name,
        }

    def get_service_location(self, obj):
        if not obj.service_location:
            return None
        return {
            'id': obj.service_location.id,
            'name': obj.service_location.name,
        }

    def get_laundry_location_address(self, obj):
        return laundry_location_address_for_order(obj)

    def get_rider(self, obj):
        """Return rider info (backward compatibility - checks both pickup and delivery)"""
        # Prefer delivery_rider if available, otherwise return pickup_rider
        rider = obj.delivery_rider or obj.pickup_rider or obj.rider
        if not rider:
            return None
        return {
            'username': rider.username,
            'first_name': rider.first_name,
            'last_name': rider.last_name,
            'service_location': {
                'name': rider.service_location.name if rider.service_location else None
            }
        }

    def get_pickup_rider(self, obj):
        """Return pickup rider info"""
        if not obj.pickup_rider:
            return None
        return {
            'id': obj.pickup_rider.id,
            'username': obj.pickup_rider.username,
            'first_name': obj.pickup_rider.first_name,
            'last_name': obj.pickup_rider.last_name,
            'service_location': {
                'name': obj.pickup_rider.service_location.name if obj.pickup_rider.service_location else None
            }
        }

    def get_delivery_rider(self, obj):
        """Return delivery rider info"""
        if not obj.delivery_rider:
            return None
        return {
            'id': obj.delivery_rider.id,
            'username': obj.delivery_rider.username,
            'first_name': obj.delivery_rider.first_name,
            'last_name': obj.delivery_rider.last_name,
            'service_location': {
                'name': obj.delivery_rider.service_location.name if obj.delivery_rider.service_location else None
            }
        }

    def get_created_by(self, obj):
        """Return staff member who created this manual order"""
        if not obj.created_by:
            return None
        return {
            'username': obj.created_by.username,
            'first_name': obj.created_by.first_name,
            'last_name': obj.created_by.last_name,
            'service_location': {
                'name': obj.created_by.service_location.name if obj.created_by.service_location else None
            }
        }

    def get_services_list(self, obj):
        """Return list of services with their details"""
        services = obj.services.all().values('id', 'name', 'price')
        return list(services)

    def get_order_items(self, obj):
        """Return order items with quantities"""
        items = obj.order_items.all()
        return OrderItemSerializer(items, many=True).data

    def get_timeline(self, obj):
        """Return the order events/timeline for admin users or an empty list for others.

        The context must provide the request; if the request user is staff or superuser, return full timeline.
        Otherwise return a limited timeline (e.g. status changes only) or empty list.
        """
        request = self.context.get('request')
        # If no request context, be conservative and return the stored timeline if present
        if not request:
            events = getattr(obj, 'events', []).all() if hasattr(obj, 'events') else []
        else:
            user = getattr(request, 'user', None)
            # Admins (staff or superusers) get full timeline
            if user and (getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False)):
                events = obj.events.all()
            else:
                # For non-admins, expose only generic status entries if any
                events = obj.events.filter(event_type__icontains='status')

        out = []
        for ev in events:
            out.append({
                'id': ev.id,
                'event_type': ev.event_type,
                'actor': ev.actor.username if ev.actor else None,
                'data': ev.data,
                'created_at': ev.created_at.isoformat() if ev.created_at else None,
            })
        return out

    def get_total_price(self, obj):
        """Calculate total price from all services"""
        total = sum(service.price for service in obj.services.all())
        return float(total) if total else None

    def get_package(self, obj):
        return getattr(obj.service, "name", f"Package {obj.package}") if obj.service else f"Package {obj.package}"

    def get_price_display(self, obj):
        # Use total price from services if available
        total = sum(service.price for service in obj.services.all())
        if total:
            try:
                p = Decimal(str(total))
                if p == p.to_integral():
                    return f"KSh {int(p):,}"
                return f"KSh {p:,}"
            except Exception:
                return str(total)
        elif obj.price is not None:
            try:
                p = Decimal(obj.price)
                if p == p.to_integral():
                    return f"KSh {int(p):,}"
                return f"KSh {p:,}"
            except Exception:
                return str(obj.price)
        return ""

    def get_actual_price(self, obj):
        """Convert Decimal actual_price to float for JSON serialization"""
        if obj.actual_price is not None:
            try:
                return float(obj.actual_price)
            except (ValueError, TypeError):
                return None
        return None

    def get_pickup_location(self, obj):
        """Return pickup location coordinates if available from service_location"""
        if obj.service_location and hasattr(obj.service_location, 'latitude') and hasattr(obj.service_location, 'longitude'):
            return {
                'lat': float(obj.service_location.latitude) if obj.service_location.latitude else None,
                'lng': float(obj.service_location.longitude) if obj.service_location.longitude else None
            }
        return None

    def get_dropoff_location(self, obj):
        """Return dropoff location - could be user's location or another location"""
        if obj.user and hasattr(obj.user, 'latitude') and hasattr(obj.user, 'longitude'):
            return {
                'lat': float(obj.user.latitude) if obj.user.latitude else None,
                'lng': float(obj.user.longitude) if obj.user.longitude else None
            }
        return None

    def get_washer_name(self, obj):
        """Return washer's full name"""
        if obj.washer:
            return f"{obj.washer.first_name} {obj.washer.last_name}".strip() or obj.washer.username
        return None

    def get_folder_name(self, obj):
        """Return folder's full name"""
        if obj.folder:
            return f"{obj.folder.first_name} {obj.folder.last_name}".strip() or obj.folder.username
        return None

    def get_fumigator_name(self, obj):
        """Return fumigator's full name"""
        if hasattr(obj, 'fumigator') and obj.fumigator:
            return f"{obj.fumigator.first_name} {obj.fumigator.last_name}".strip() or obj.fumigator.username
        return None

    def get_rider_name(self, obj):
        """Return rider's full name"""
        if obj.rider:
            return f"{obj.rider.first_name} {obj.rider.last_name}".strip() or obj.rider.username
        return None

    def get_staff_input_details(self, obj):
        """Return all staff input details for this order"""
        details = []
        
        # Washer details
        if (obj.washer_items is not None or obj.washer_weight or obj.washer_notes or obj.washer_price):
            details.append({
                'staff_member': self.get_washer_name(obj) or 'Washer',
                'staff_role': 'Washer',
                'items': obj.washer_items,
                'weight_kg': float(obj.washer_weight) if obj.washer_weight else None,
                'description': obj.washer_notes,
                'actual_price': float(obj.washer_price) if obj.washer_price else None,
                'status_recorded': 'washed',
                'recorded_at': obj.washed_at.isoformat() if obj.washed_at else None,
            })
        
        # Folder details
        if (obj.folder_items is not None or obj.folder_weight or obj.folder_notes or obj.folder_price):
            details.append({
                'staff_member': self.get_folder_name(obj) or 'Folder',
                'staff_role': 'Folder',
                'items': obj.folder_items,
                'weight_kg': float(obj.folder_weight) if obj.folder_weight else None,
                'description': obj.folder_notes,
                'actual_price': float(obj.folder_price) if obj.folder_price else None,
                'status_recorded': 'ready',
                'recorded_at': obj.folded_at.isoformat() if obj.folded_at else None,
            })
        
        # Fumigator details
        if (hasattr(obj, 'fumigator_items') and (obj.fumigator_items is not None or obj.fumigator_weight or obj.fumigator_notes or obj.fumigator_price)):
            details.append({
                'staff_member': self.get_fumigator_name(obj) or 'Fumigator',
                'staff_role': 'Fumigator',
                'items': getattr(obj, 'fumigator_items', None),
                'weight_kg': float(obj.fumigator_weight) if getattr(obj, 'fumigator_weight', None) else None,
                'description': getattr(obj, 'fumigator_notes', None),
                'actual_price': float(obj.fumigator_price) if getattr(obj, 'fumigator_price', None) else None,
                'status_recorded': 'fumigated',
                'recorded_at': obj.fumigated_at.isoformat() if getattr(obj, 'fumigated_at', None) else None,
            })
        
        # Rider details
        if (obj.rider_items is not None or obj.rider_weight or obj.rider_notes or obj.rider_price):
            details.append({
                'staff_member': self.get_rider_name(obj) or 'Rider',
                'staff_role': 'Rider',
                'items': obj.rider_items,
                'weight_kg': float(obj.rider_weight) if obj.rider_weight else None,
                'description': obj.rider_notes or obj.description,
                'actual_price': float(obj.rider_price) if obj.rider_price else None,
                'status_recorded': 'delivered',
                'recorded_at': obj.delivered_at.isoformat() if obj.delivered_at else None,
            })
        
        return details

    class Meta:
        model = Order
        fields = [
            "id",
            "code",
            "created_at",
            "user",
            "service_name",
            "services_list",
            "service_location",
            "laundry_location_address",
            "pickup_address",
            "dropoff_address",
            "requested_pickup_at",
            "pickup_location",
            "dropoff_location",
            "urgency",
            "items",
            "weight_kg",
            "quantity",
            "description",
            "package",
            "price",
            "actual_price",
            "total_price",
            "price_display",
            "status",
            "estimated_delivery",
            "delivered_at",
            "picked_at",
            "ready_at",
            "rider",
            "pickup_rider",
            "delivery_rider",
            "created_by",
            "timeline",
            "order_items",
            "is_paid",
            "payment_summary",
            "payment_method",
            # Manual order fields
            "order_type",
            "drop_off_type",
            "customer_name",
            "customer_phone",
            # Staff detail tracking fields
            "washer_name",
            "folder_name",
            "fumigator_name",
            "rider_name",
            "staff_input_details",
            "washer_items",
            "washer_weight",
            "washer_notes",
            "washer_price",
            "folder_items",
            "folder_weight",
            "folder_notes",
            "folder_price",
            "fumigator_items",
            "fumigator_weight",
            "fumigator_notes",
            "fumigator_price",
            "rider_items",
            "rider_weight",
            "rider_notes",
            "rider_price",
            "washed_at",
            "folded_at",
            "fumigated_at",
        ]


class LaundryRiderOrderSerializer(serializers.ModelSerializer):
    """Expose only the customer and route details a rider needs to fulfil an order."""
    service_name = serializers.CharField(source='service.name', read_only=True, allow_null=True)
    customer_name = serializers.SerializerMethodField()
    customer_phone = serializers.SerializerMethodField()
    laundry_location_address = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id',
            'code',
            'status',
            'created_at',
            'customer_name',
            'customer_phone',
            'service_name',
            'laundry_location_address',
            'pickup_address',
            'dropoff_address',
            'items',
            'quantity',
            'weight_kg',
            'description',
        ]

    def get_customer_name(self, obj):
        if obj.customer_name:
            return obj.customer_name
        if not obj.user:
            return ''
        return obj.user.get_full_name().strip() or obj.user.username

    def get_customer_phone(self, obj):
        if obj.customer_phone:
            return obj.customer_phone
        return obj.user.phone if obj.user else ''

    def get_laundry_location_address(self, obj):
        return laundry_location_address_for_order(obj)


class LaundryOrderUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Order
        fields = [
            'customer_name',
            'customer_phone',
            'pickup_address',
            'dropoff_address',
            'items',
            'description',
            'price',
            'actual_price',
            'payment_method',
            'status',
        ]

    def validate_items(self, value):
        if value < 1:
            raise serializers.ValidationError('Must be at least 1.')
        return value

    def validate_status(self, value):
        if not self.instance.can_transition_to(value):
            raise serializers.ValidationError('Choose a valid order status.')
        return value


class LaundryCashPaymentSerializer(serializers.Serializer):
    amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal('0.01'),
    )
    notes = serializers.CharField(max_length=1000, allow_blank=True, required=False, default='')

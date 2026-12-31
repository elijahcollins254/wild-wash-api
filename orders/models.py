# orders/models.py
from django.db import models
from django.db.models import Q, Sum
from django.conf import settings
from services.models import Service
from users.models import Location
from decimal import Decimal
import secrets
import string

class Order(models.Model):
    STATUS_CHOICES = [
        # Initial stages
        ('requested', 'Order Requested'),
        ('pending_assignment', 'Pending Pickup Assignment'),  # Awaiting pickup rider
        ('assigned_pickup', 'Assigned for Pickup'),           # Pickup rider assigned
        ('picked', 'Picked Up'),
        # Processing stages
        ('in_progress', 'In Progress'),
        ('washed', 'Washed'),
        ('folded', 'Folded'),
        # Delivery stages
        ('ready', 'Ready for Delivery'),
        ('pending_delivery', 'Pending Delivery Assignment'),  # Awaiting delivery rider
        ('assigned_delivery', 'Assigned for Delivery'),       # Delivery rider assigned
        ('delivered', 'Delivered'),
        # Other
        ('cancelled', 'Cancelled'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,            # allow null
        blank=True,
        on_delete=models.SET_NULL,
        related_name="orders",
    )

    # Support multiple services per order
    services = models.ManyToManyField(Service, related_name="orders")
    
    # Keep service field for backward compatibility (will be the first service or None)
    service = models.ForeignKey(Service, on_delete=models.SET_NULL, null=True, blank=True, related_name="primary_orders")
    service_location = models.ForeignKey(
        Location,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders",
        help_text="The location where this order is being processed"
    )
    code = models.CharField(max_length=32, unique=True, blank=True)  # e.g. "WW-A1B-2C3-D4E"
    pickup_address = models.TextField()
    pickup_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    pickup_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    dropoff_address = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='requested')
    urgency = models.IntegerField(default=1)  # e.g. 1–5 urgency level
    items = models.IntegerField(default=1)    # number of items
    package = models.IntegerField(default=1, blank=True)  # you already had this
    weight_kg = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)  # store numeric
    # Staff-entered actual price paid (may differ from estimate)
    actual_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Actual price paid for the order recorded by staff"
    )
    # Payment method used for this order
    payment_method = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        choices=[
            ('mpesa', 'M-Pesa'),
            ('card', 'Card'),
            ('bnpl', 'Buy Now Pay Later'),
            ('cash', 'Cash'),
        ],
        help_text="Payment method used for this order"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    estimated_delivery = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)  # helpful to record real delivery time
    
    # --- RIDER TRACKING (SEPARATE PICKUP & DELIVERY) ---
    # Original rider field kept for backward compatibility
    rider = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_orders",
        help_text="[DEPRECATED] Use pickup_rider or delivery_rider instead"
    )
    
    # Pickup rider - who collects from customer
    pickup_rider = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="pickup_orders",
        help_text="Rider who picks up from customer"
    )
    picked_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when order was picked up"
    )
    
    # Delivery rider - who delivers to customer
    delivery_rider = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="delivery_orders",
        help_text="Rider who delivers to customer"
    )
    ready_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when order was ready for delivery"
    )
    # Rider-added details during pickup
    quantity = models.IntegerField(
        null=True,
        blank=True,
        help_text="Quantity of items picked up by rider"
    )
    description = models.TextField(
        null=True,
        blank=True,
        help_text="Rider's notes about the order"
    )
    # Optional requested pickup datetime set by customer when scheduling
    requested_pickup_at = models.DateTimeField(null=True, blank=True)
    
    # Fields for staff-created manual orders
    order_type = models.CharField(
        max_length=20,
        choices=[
            ('online', 'Online Order'),
            ('manual', 'Staff-Created Order'),
            ('partner', 'Partner-Created Order'),
        ],
        default='online',
        help_text="How the order was created: online, staff-created, or partner-created"
    )
    partner_paid_sms_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the partner-order payment and rating SMS was sent"
    )
    drop_off_type = models.CharField(
        max_length=20,
        choices=[
            ('delivery', 'Customer Delivery'),
            ('walk_in', 'Walk-in Customer'),
            ('phone', 'Phone Order'),
        ],
        default='delivery',
        help_text="How the order was dropped off/created"
    )
    # Customer details for manual orders (when user is None or guest)
    customer_name = models.CharField(
        max_length=200,
        null=True,
        blank=True,
        help_text="Customer name for manual/walk-in orders"
    )
    customer_phone = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        help_text="Customer phone for manual/walk-in orders"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_orders",
        help_text="Staff member who created this manual order"
    )
    # Track delivery request status
    delivery_requested = models.BooleanField(
        default=False,
        help_text="Whether customer has requested delivery"
    )
    delivery_requested_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when customer requested delivery"
    )
    # Track washing and folding workflow
    washer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="washed_orders",
        help_text="Staff member who washed the order"
    )
    washed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when order was washed"
    )
    folder = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="folded_orders",
        help_text="Staff member who folded the order"
    )
    folded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when order was folded"
    )
    # Washer input details
    washer_items = models.IntegerField(
        null=True,
        blank=True,
        help_text="Number of items recorded by washer"
    )
    washer_weight = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Weight (kg) recorded by washer"
    )
    washer_notes = models.TextField(
        null=True,
        blank=True,
        help_text="Notes/description recorded by washer"
    )
    washer_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Actual price recorded by washer"
    )
    
    # Folder input details
    folder_items = models.IntegerField(
        null=True,
        blank=True,
        help_text="Number of items recorded by folder"
    )
    folder_weight = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Weight (kg) recorded by folder"
    )
    folder_notes = models.TextField(
        null=True,
        blank=True,
        help_text="Notes/description recorded by folder"
    )
    folder_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Actual price recorded by folder"
    )
    
    # Fumigator workflow
    fumigator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="fumigated_orders",
        help_text="Staff member who fumigated the order"
    )
    fumigated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when order was fumigated"
    )
    # Fumigator input details
    fumigator_items = models.IntegerField(
        null=True,
        blank=True,
        help_text="Number of items recorded by fumigator"
    )
    fumigator_weight = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Weight (kg) recorded by fumigator"
    )
    fumigator_notes = models.TextField(
        null=True,
        blank=True,
        help_text="Notes/description recorded by fumigator"
    )
    fumigator_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Actual price recorded by fumigator"
    )
    
    # Rider input details
    rider_items = models.IntegerField(
        null=True,
        blank=True,
        help_text="Number of items recorded by rider"
    )
    rider_weight = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Weight (kg) recorded by rider"
    )
    rider_notes = models.TextField(
        null=True,
        blank=True,
        help_text="Notes/description recorded by rider during delivery"
    )
    rider_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Actual price recorded by rider"
    )


    def save(self, *args, **kwargs):
        if not self.code:
            alphabet = string.ascii_uppercase + string.digits
            while not self.code:
                token = ''.join(secrets.choice(alphabet) for _ in range(9))
                candidate = f"WW-{token[:3]}-{token[3:6]}-{token[6:]}"
                if not Order.objects.filter(code=candidate).exists():
                    self.code = candidate
        # Set the first service as primary service for backward compatibility
        if not self.service and self.pk:
            first_service = self.services.first()
            if first_service:
                self.service = first_service
        super().save(*args, **kwargs)

    def get_total_price(self):
        """Calculate total price from all services"""
        return sum(service.price for service in self.services.all())

    def get_latest_staff_price(self):
        """
        Get the latest actual price recorded by any staff member.
        Returns the most recently recorded price from washer, folder, fumigator, or rider.
        Returns None if no staff member has recorded a price yet.
        """
        prices_with_timestamps = []
        
        if self.washer_price and self.washed_at:
            prices_with_timestamps.append((self.washer_price, self.washed_at))
        
        if self.folder_price and self.folded_at:
            prices_with_timestamps.append((self.folder_price, self.folded_at))
        
        if self.fumigator_price and self.fumigated_at:
            prices_with_timestamps.append((self.fumigator_price, self.fumigated_at))
        
        if self.rider_price and self.delivered_at:
            prices_with_timestamps.append((self.rider_price, self.delivered_at))
        
        if not prices_with_timestamps:
            return None
        
        # Return the price with the most recent timestamp
        return max(prices_with_timestamps, key=lambda x: x[1])[0]

    def get_actual_status_display(self):
        """
        Get the actual status display.
        If status is 'pending_assignment' but a rider is assigned, return a more accurate status.
        """
        if self.status == 'pending_assignment':
            if self.rider:
                # If rider is assigned but status is still pending_assignment, show as 'Rider Assigned'
                return 'Rider Assigned'
            return self.get_status_display()
        return self.get_status_display()

    def can_transition_to(self, new_status):
        """Check whether the requested status is one of the supported statuses."""
        valid_statuses = {value for value, _label in self.STATUS_CHOICES}
        return isinstance(new_status, str) and new_status.lower() in valid_statuses

    def is_assigned_to_pickup_rider(self, user):
        """Check if user is the assigned pickup rider"""
        return self.pickup_rider == user or (
            # Fallback to old rider field for backward compatibility
            not self.pickup_rider and self.rider == user and 
            self.status in ['assigned_pickup', 'picked', 'in_progress', 'washed', 'folded']
        )

    def is_assigned_to_delivery_rider(self, user):
        """Check if user is the assigned delivery rider"""
        return self.delivery_rider == user

    def is_rider_for_any_stage(self, user):
        """Check if user is assigned as either pickup or delivery rider"""
        return self.is_assigned_to_pickup_rider(user) or self.is_assigned_to_delivery_rider(user)

    def is_paid(self):
        """Check whether successful payments cover the current order total."""
        summary = self.get_payment_summary()
        total = summary['final_total']
        return summary['price_finalized'] and total is not None and total > 0 and summary['paid_amount'] >= total

    def get_payment_summary(self):
        """Return the estimate/final price and payment balance for this order."""
        from payments.models import Payment

        service_total = self.order_items.aggregate(
            total=models.Sum(models.F('service__price') * models.F('quantity')),
        )['total']
        if service_total is None:
            service_total = sum((service.price for service in self.services.all()), Decimal('0'))
        # `price` is the customer quote and includes the selected delivery-speed
        # multiplier. Do not replace it with unweighted service catalog prices.
        estimate = self.price if self.price is not None else service_total
        staff_price = self.get_latest_staff_price()
        total = Decimal(str(staff_price)) if staff_price is not None else estimate
        totals = Payment.objects.filter(order=self).aggregate(
            paid=Sum('amount', filter=Q(status=Payment.STATUS_SUCCESS)),
            pending=Sum('amount', filter=Q(status__in=[Payment.STATUS_PENDING, Payment.STATUS_INITIATED])),
        )
        paid = totals['paid'] or Decimal('0')
        pending = totals['pending'] or Decimal('0')
        remaining = max((total or Decimal('0')) - paid, Decimal('0'))
        payable = max(remaining - pending, Decimal('0'))
        progress = min(int(paid * 100 / total), 100) if total and total > 0 else 0
        overpaid = max(paid - total, Decimal('0')) if staff_price is not None and total is not None else Decimal('0')

        return {
            'estimate_total': float(estimate) if estimate is not None else None,
            'final_total': float(total) if total is not None else None,
            'paid_amount': float(paid),
            'overpaid_amount': float(overpaid),
            'pending_amount': float(pending),
            'remaining_amount': float(remaining),
            'payable_amount': float(payable),
            'paid_percent': progress,
            'price_finalized': staff_price is not None,
        }

    def __str__(self):
        return f"Order #{self.id} - {self.user.username if self.user else 'Guest'}"

    class Meta:
        indexes = [
            models.Index(fields=['user', '-created_at']),
            models.Index(fields=['rider', 'status']),
            models.Index(fields=['status']),
            models.Index(fields=['code']),
        ]


class IncomingCallSession(models.Model):
    LOOKUP_STATUS_CHOICES = [
        ('pending', 'Pending verification'),
        ('complete', 'Lookup complete'),
        ('not_found', 'Customer not found'),
        ('invalid', 'Invalid caller number'),
        ('error', 'Lookup error'),
        ('failed', 'Lookup failed'),
    ]

    sautikit_session_id = models.CharField(max_length=100, unique=True)
    original_caller_number = models.CharField(max_length=40, blank=True)
    caller_number_e164 = models.CharField(max_length=16, blank=True, db_index=True)
    caller_number_local = models.CharField(max_length=16, blank=True)
    called_number = models.CharField(max_length=40, blank=True)
    client_dialed_number = models.CharField(max_length=40, blank=True)
    direction = models.CharField(max_length=12, default='inbound')
    call_state = models.CharField(max_length=40, blank=True)
    call_status = models.CharField(max_length=20, default='ringing')
    is_active = models.BooleanField(null=True, blank=True)
    call_started_at = models.DateTimeField(null=True, blank=True)
    call_ended_at = models.DateTimeField(null=True, blank=True)
    customer = models.ForeignKey(
        'users.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='incoming_call_sessions',
    )
    customer_lookup_status = models.CharField(
        max_length=16,
        choices=LOOKUP_STATUS_CHOICES,
        default='pending',
    )
    orders = models.ManyToManyField(
        Order,
        blank=True,
        related_name='incoming_call_sessions',
    )
    vapi_call_id = models.CharField(max_length=100, null=True, blank=True, db_index=True)
    correlation_id = models.UUIDField(null=True, blank=True, db_index=True)
    provider_verified_at = models.DateTimeField(null=True, blank=True)
    context_expires_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=['customer_lookup_status', 'context_expires_at'],
                name='orders_call_lookup_exp_idx',
            ),
            models.Index(
                fields=['direction', 'is_active', 'context_expires_at'],
                name='orders_call_active_idx',
            ),
        ]

    def __str__(self):
        return self.sautikit_session_id


class OrderItem(models.Model):
    """Track individual service items and their quantities in an order"""
    order = models.ForeignKey(Order, related_name='order_items', on_delete=models.CASCADE)
    service = models.ForeignKey(Service, related_name='order_items', on_delete=models.CASCADE)
    quantity = models.IntegerField(default=1, help_text="Quantity of this service in the order")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [['order', 'service']]
        ordering = ['created_at']

    def __str__(self):
        return f"{self.order.code} - {self.service.name} x{self.quantity}"


class OrderEvent(models.Model):
    """A lightweight audit/event record for actions taken on an Order.

    Examples: order_created, status_changed, pickup_details_recorded, assigned_rider
    """
    order = models.ForeignKey(Order, related_name='events', on_delete=models.CASCADE)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='order_events',
    )
    event_type = models.CharField(max_length=64)
    data = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"OrderEvent({self.order.code}): {self.event_type} @ {self.created_at}"


class OrderReview(models.Model):
    order = models.OneToOneField(Order, on_delete=models.CASCADE, related_name='review')
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='order_reviews',
    )
    rating = models.PositiveSmallIntegerField()
    feedback = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.order.code} review ({self.rating}/5)'


class ScheduleEntry(models.Model):
    SOURCE_CHOICES = [
        ('', 'Not specified'),
        ('tiktok', 'TikTok'),
        ('instagram', 'Instagram'),
        ('poster', 'Poster'),
        ('referral', 'Referral'),
    ]
    REMINDER_LEAD_TIME_CHOICES = [
        (0, 'At scheduled time'),
        (60, '1 hour before'),
        (120, '2 hours before'),
        (180, '3 hours before'),
        (360, '6 hours before'),
        (720, '12 hours before'),
        (1440, '24 hours before'),
    ]

    order_code = models.CharField(max_length=32, unique=True, blank=True, default='')
    title = models.CharField(max_length=100)
    customer = models.CharField(max_length=80, blank=True, default='')
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    building = models.CharField(max_length=100, blank=True, default='')
    street = models.CharField(max_length=255, blank=True, default='')
    location = models.CharField(max_length=255, blank=True, default='')
    location_latitude = models.FloatField(null=True, blank=True)
    location_longitude = models.FloatField(null=True, blank=True)
    location_confirmed_at = models.DateTimeField(null=True, blank=True)
    location_request_token_hash = models.CharField(max_length=64, blank=True, default='', db_index=True)
    location_request_expires_at = models.DateTimeField(null=True, blank=True)
    reference = models.CharField(max_length=40, blank=True, default='')
    date = models.DateField(db_index=True)
    time = models.TimeField()
    completed = models.BooleanField(default=False)
    rider_amount_paid = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    automatic_reminder_enabled = models.BooleanField(default=False)
    reminder_template = models.ForeignKey(
        'ScheduleMessageTemplate',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reminder_entries',
    )
    reminder_lead_minutes = models.PositiveSmallIntegerField(
        choices=REMINDER_LEAD_TIME_CHOICES,
        default=0,
    )
    reminder_message = models.TextField(blank=True, default='')
    reminder_sent_at = models.DateTimeField(null=True, blank=True)
    automatic_reminder_sent_at = models.DateTimeField(null=True, blank=True)
    automatic_reminder_last_error = models.TextField(blank=True, default='')
    rating_request_token_hash = models.CharField(max_length=64, blank=True, default='', db_index=True)
    rating_request_expires_at = models.DateTimeField(null=True, blank=True)
    rating_template = models.ForeignKey(
        'ScheduleMessageTemplate',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='rating_entries',
    )
    rating_request_sent_at = models.DateTimeField(null=True, blank=True)
    rating_request_last_error = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='schedule_entries',
    )
    assigned_staff = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name='assigned_schedule_entries',
    )
    assigned_teams = models.ManyToManyField(
        'ScheduleTeam',
        blank=True,
        related_name='schedule_entries',
    )
    services = models.ManyToManyField(
        Service,
        blank=True,
        related_name='schedule_entries',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date', 'time', 'created_at']
        indexes = [models.Index(fields=['date', 'time'])]

    @staticmethod
    def service_type_code(service_or_title):
        labels = []
        if isinstance(service_or_title, Service):
            labels.extend([
                service_or_title.name,
                service_or_title.category.name if service_or_title.category else '',
                service_or_title.category_name or '',
            ])
        else:
            labels.append(str(service_or_title or ''))

        text = ' '.join(labels).casefold()
        if any(value in text for value in ('fumigat', 'pest control')):
            return 'FUM'
        if any(value in text for value in ('laundry', 'launder', 'washing')):
            return 'LAU'
        if any(value in text for value in ('sofa', 'upholstery')):
            return 'SOF'
        return 'CAR'

    @staticmethod
    def generate_order_code(type_code):
        while True:
            code = f'WW-{type_code}-{secrets.token_hex(3).upper()}'
            if not ScheduleEntry.objects.filter(order_code=code).exists():
                return code

    def save(self, *args, **kwargs):
        if not self.order_code:
            self.order_code = self.generate_order_code(self.service_type_code(self.title))
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.order_code}: {self.title} ({self.date} {self.time})'


class ScheduleTeam(models.Model):
    name = models.CharField(max_length=100, unique=True)
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name='schedule_teams',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class ScheduleMessageTemplate(models.Model):
    CATEGORY_REMINDER = 'reminder'
    CATEGORY_RATING = 'rating'
    CATEGORY_CHOICES = [
        (CATEGORY_REMINDER, 'Reminder'),
        (CATEGORY_RATING, 'Rating request'),
    ]

    name = models.CharField(max_length=100)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES)
    message = models.TextField(max_length=1200)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='schedule_message_templates',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['category', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['category', 'name'],
                name='unique_schedule_template_category_name',
            ),
        ]

    def __str__(self):
        return f'{self.name} ({self.get_category_display()})'


class ScheduleEntryRating(models.Model):
    schedule_entry = models.OneToOneField(
        ScheduleEntry,
        on_delete=models.CASCADE,
        related_name='customer_rating',
    )
    rating = models.PositiveSmallIntegerField()
    feedback = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.schedule_entry.title} review ({self.rating}/5)'

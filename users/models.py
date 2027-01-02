from django.contrib.auth.models import AbstractUser
from django.db import models
from django.core.exceptions import ValidationError
from django.utils import timezone
from .storage import kyc_storage
import random
import string
from pathlib import Path
from uuid import uuid4

def format_phone_number(phone_number):
    """
    Format phone number to international format (+254...)
    Handles various input formats:
    - 254718693484 -> +254718693484
    - +254718693484 -> +254718693484
    - 0718693484 -> +254718693484
    - 0112345678 -> +254112345678 (landline format)
    - 112345678 -> +254112345678
    """
    if not phone_number:
        return None
    
    # Convert to string and strip whitespace
    phone = str(phone_number).strip()
    
    # Remove any non-digit characters except +
    phone = ''.join(c for c in phone if c.isdigit() or c == '+')
    
    # Remove leading + if present (we'll add it back)
    if phone.startswith('+'):
        phone = phone[1:]
    
    if not phone:
        return None

    # If starts with 0, replace with 254 (Kenya country code)
    # This handles both mobile (07x) and landline (011, 020, etc.) formats
    if phone.startswith('0'):
        phone = '254' + phone[1:]
    
    # If doesn't start with 254, add it
    if not phone.startswith('254'):
        phone = '254' + phone
    
    # Add + prefix
    phone = '+' + phone
    
    return phone

class Location(models.Model):
    name = models.CharField(max_length=100, unique=True)
    region = models.CharField(max_length=100, blank=True, default='')
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    class Meta:
        ordering = ['name']

class User(AbstractUser):
    ROLE_CHOICES = (
        ("customer", "Customer"),
        ("rider", "Rider"),
        ("admin", "Admin"),
        ("staff", "Staff"),
        ("washer", "Washer"),
        ("folder", "Folder"),
        ("fumigator", "Fumigator"),
    )

    STAFF_TYPE_CHOICES = (
        ("general", "General Staff"),
        ("washer", "Washer"),
        ("folder", "Folder"),
        ("fumigator", "Fumigator"),
    )

    phone = models.CharField(max_length=20, null=True, blank=True, unique=True)  # Phone number for SMS notifications and login
    service_location = models.ForeignKey(
        Location, 
        on_delete=models.SET_NULL,
        null=True, 
        blank=True,
        related_name='staff_members',
        help_text="Location where staff member works"
    )
    # Customer's address/location
    location = models.CharField(max_length=100, blank=True, null=True)
    # Customer's default pickup address for bookings
    pickup_address = models.TextField(blank=True, null=True, help_text="Default pickup address for service bookings")
    pickup_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    pickup_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    machine_count = models.PositiveIntegerField(default=0, help_text="Number of machines available at this washer's location")
    business_name = models.CharField(max_length=150, blank=True, default="")
    business_type = models.CharField(max_length=100, blank=True, default="")
    service_area = models.TextField(blank=True, default="")
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default="customer")
    staff_type = models.CharField(
        max_length=20,
        choices=STAFF_TYPE_CHOICES,
        default="general",
        help_text="Type of staff: General, Washer, or Folder"
    )
    is_location_admin = models.BooleanField(
        default=False,
        help_text="Designates whether this user can manage other users in their location"
    )
    profile_complete = models.BooleanField(
        default=False,
        help_text="Indicates whether user has completed their profile setup (required for Google OAuth users)"
    )

    def save(self, *args, **kwargs):
        """Auto-format phone number to international format before saving"""
        if self.phone is not None:
            self.phone = format_phone_number(self.phone)
        super().save(*args, **kwargs)

    @property
    def roles(self):
        grants = getattr(self, "_prefetched_objects_cache", {}).get("role_grants")
        if grants is None:
            grants = UserRoleGrant.objects.filter(user=self)
        granted_roles = {grant.role for grant in grants}
        granted_roles.add(self.role)
        return [
            role
            for role, _label in self.ROLE_CHOICES
            if role in granted_roles
        ]

    def has_role(self, role):
        return self.has_any_role((role,))

    def has_any_role(self, roles):
        roles = set(roles)
        return self.role in roles or UserRoleGrant.objects.filter(
            user=self,
            role__in=roles,
        ).exists()

    def __str__(self):
        return f"{self.username} ({self.role})"


class UserRoleGrant(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="role_grants",
    )
    role = models.CharField(max_length=20, choices=User.ROLE_CHOICES)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "role"],
                name="unique_user_role_grant",
            ),
        ]

    def __str__(self):
        return f"{self.user.username}: {self.role}"


class PartnerApplication(models.Model):
    STATUS_CHOICES = (
        ("pending", "Pending Review"),
        ("approved", "Approved"),
        ("rejected", "Rejected"),
    )

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="partner_applications",
    )
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    phone = models.CharField(max_length=20)
    email = models.EmailField()
    business_name = models.CharField(max_length=150)
    business_type = models.CharField(max_length=100)
    location = models.CharField(max_length=100)
    pickup_address = models.TextField()
    service_area = models.TextField()
    machine_count = models.PositiveIntegerField(default=0)
    pickup_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    pickup_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending")
    reviewer_notes = models.TextField(blank=True, default="")
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_partner_applications",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(status__in=["pending", "approved"]),
                name="unique_active_partner_application_per_user",
            ),
        ]

    def __str__(self):
        return f"{self.business_name} - {self.user.username} ({self.status})"


def kyc_document_upload_path(instance, filename):
    extension = Path(filename).suffix.lower()
    return f"kyc/{instance.verification_type}/{instance.user_id}/{uuid4().hex}{extension}"


class KycSubmission(models.Model):
    PURPOSE_CHOICES = (
        ("partner", "Partner"),
        ("rider", "Rider"),
        ("customer", "Customer"),
    )
    STATUS_CHOICES = (
        ("pending", "Pending Review"),
        ("verified", "Verified"),
        ("rejected", "Rejected"),
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="kyc_submissions")
    partner_application = models.ForeignKey(
        PartnerApplication,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="kyc_submissions",
    )
    verification_type = models.CharField(max_length=30, choices=PURPOSE_CHOICES)
    front_image = models.ImageField(upload_to=kyc_document_upload_path, storage=kyc_storage)
    back_image = models.ImageField(upload_to=kyc_document_upload_path, storage=kyc_storage)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending")
    reviewer_notes = models.TextField(blank=True, default="")
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_kyc_submissions",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.get_verification_type_display()} KYC for {self.user.username} ({self.status})"


class PasswordResetCode(models.Model):
    """
    Model to store temporary password reset codes sent via SMS.
    Codes expire after 15 minutes.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='password_resets')
    phone = models.CharField(max_length=20)
    code = models.CharField(max_length=4)
    is_used = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    def save(self, *args, **kwargs):
        if not self.expires_at:
            # Code expires in 15 minutes
            self.expires_at = timezone.now() + timezone.timedelta(minutes=15)
        super().save(*args, **kwargs)

    @property
    def is_expired(self):
        return timezone.now() > self.expires_at

    def __str__(self):
        return f"Reset code for {self.phone}"

class ActivityLog(models.Model):
    """
    Model to track user activity and admin actions for auditing and security.
    """
    ACTION_CHOICES = (
        ('login', 'User Login'),
        ('logout', 'User Logout'),
        ('profile_update', 'Profile Updated'),
        ('role_change', 'Role Changed'),
        ('password_change', 'Password Changed'),
        ('password_reset', 'Password Reset'),
        ('account_suspend', 'Account Suspended'),
        ('account_activate', 'Account Activated'),
        ('details_edit', 'Details Edited'),
        ('admin_action', 'Admin Action'),
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='activity_logs')
    action = models.CharField(max_length=50, choices=ACTION_CHOICES)
    description = models.TextField(blank=True, help_text="Details about the action")
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, help_text="Browser/Client information")
    admin_user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='admin_actions_log',
        help_text="Admin who performed the action (if applicable)"
    )
    timestamp = models.DateTimeField(auto_now_add=True)
    changes = models.JSONField(default=dict, blank=True, help_text="JSON of what changed")

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['user', '-timestamp']),
            models.Index(fields=['action', '-timestamp']),
        ]

    def __str__(self):
        return f"{self.user.username} - {self.action} - {self.timestamp}"


class CartAddEvent(models.Model):
    event_id = models.CharField(max_length=64)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="cart_add_events",
    )
    service_id = models.PositiveIntegerField()
    service_name = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "event_id"],
                name="unique_cart_add_event_per_user",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["service_id", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.user.username} added {self.service_name} at {self.created_at}"


class DataDeletionRequest(models.Model):
    REQUEST_TYPE_CHOICES = (
        ('account', 'Account and associated data'),
        ('data', 'Selected personal data'),
    )
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('in_progress', 'In progress'),
        ('completed', 'Completed'),
        ('rejected', 'Rejected'),
    )

    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='data_deletion_requests',
    )
    request_type = models.CharField(max_length=20, choices=REQUEST_TYPE_CHOICES)
    details = models.TextField(blank=True)
    account_email = models.EmailField(blank=True)
    account_phone = models.CharField(max_length=32, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    review_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.request_type} #{self.pk} ({self.status})"


class EmployeeHandbookAcknowledgement(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="employee_handbook_acknowledgements",
    )
    signature_name = models.CharField(max_length=150)
    handbook_version = models.CharField(max_length=32)
    handbook_snapshot = models.JSONField(default=list)
    signed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "handbook_version"],
                name="unique_employee_handbook_acknowledgement",
            ),
        ]
        ordering = ["-signed_at"]

    def __str__(self):
        return f"{self.user.username} signed handbook {self.handbook_version}"


class HandbookEntry(models.Model):
    category = models.CharField(max_length=100)
    title = models.CharField(max_length=200)
    summary = models.CharField(max_length=300, blank=True)
    content = models.TextField()
    display_order = models.PositiveIntegerField(default=0)
    is_published = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_handbook_entries",
    )
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_handbook_entries",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["category", "display_order", "title", "id"]

    def __str__(self):
        return f"{self.category}: {self.title}"
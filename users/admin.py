from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import UserChangeForm, UserCreationForm
from django.core.exceptions import ValidationError
from django.db.models import Avg, Count, Exists, OuterRef, Q
from django import forms
from django.utils.html import format_html
from django.utils import timezone

from .models import (
    CartAddEvent,
    DataDeletionRequest,
    EmployeeHandbookAcknowledgement,
    KycSubmission,
    Location,
    PartnerApplication,
    User,
    UserRoleGrant,
)
from orders.models import Order
from .partner_applications import approve_partner_application

@admin.action(description="Activate selected partner accounts")
def activate_selected_partners(modeladmin, request, queryset):
    partners = queryset.filter(
        Q(role="washer") | Q(role_grants__role="washer") | Q(staff_type="washer")
    ).distinct()
    updated = partners.update(is_active=True)
    modeladmin.message_user(request, f"Activated {updated} partner account(s).", messages.SUCCESS)


@admin.action(description="Disable selected partner accounts")
def disable_selected_partners(modeladmin, request, queryset):
    partners = queryset.filter(
        Q(role="washer") | Q(role_grants__role="washer") | Q(staff_type="washer")
    ).distinct()
    updated = partners.update(is_active=False)
    modeladmin.message_user(request, f"Disabled {updated} partner account(s).", messages.SUCCESS)


class PartnerAccountActiveFilter(admin.SimpleListFilter):
    title = "partner account status"
    parameter_name = "partner_account_active"

    def lookups(self, request, model_admin):
        return (("active", "Active"), ("disabled", "Disabled"))

    def queryset(self, request, queryset):
        if self.value() == "active":
            return queryset.filter(user__is_active=True)
        if self.value() == "disabled":
            return queryset.filter(user__is_active=False)
        return queryset


@admin.register(Location)
class LocationAdmin(admin.ModelAdmin):
    list_display = ('name', 'region', 'is_active', 'created_at')
    search_fields = ('name', 'region', 'description')
    list_filter = ('region', 'is_active')

@admin.register(User)
class UserAdmin(BaseUserAdmin):
    class UserAdminForm(UserChangeForm):
        roles = forms.MultipleChoiceField(
            choices=User.ROLE_CHOICES,
            widget=forms.CheckboxSelectMultiple,
            label="Access roles",
        )

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.instance and self.instance.pk and not self.is_bound:
                self.initial["roles"] = self.instance.roles
            elif not self.instance.pk and not self.is_bound:
                self.initial["roles"] = [self.instance.role or "customer"]

        def clean_roles(self):
            roles = self.cleaned_data["roles"]
            if not roles:
                raise forms.ValidationError("Select at least one access role.")
            return roles

        class Meta(UserChangeForm.Meta):
            model = User
            fields = "__all__"

    class UserAdminAddForm(UserCreationForm):
        roles = forms.MultipleChoiceField(
            choices=User.ROLE_CHOICES,
            widget=forms.CheckboxSelectMultiple,
            label="Access roles",
        )

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.instance and self.instance.pk and not self.is_bound:
                self.initial["roles"] = self.instance.roles
            elif not self.instance.pk and not self.is_bound:
                self.initial["roles"] = [self.instance.role or "customer"]

        def clean_roles(self):
            roles = self.cleaned_data["roles"]
            if not roles:
                raise forms.ValidationError("Select at least one access role.")
            return roles

        class Meta(UserCreationForm.Meta):
            model = User
            fields = "__all__"

    list_display = ("id", "username", "email", "phone", "role", "business_name", "service_location", "is_staff", "is_location_admin", "is_active")
    list_filter = ("role", "staff_type", "service_location", "is_staff", "is_location_admin", "is_active")
    search_fields = ("username", "email", "phone")
    ordering = ("id",)
    actions = (activate_selected_partners, disable_selected_partners)
    form = UserAdminForm
    add_form = UserAdminAddForm

    fieldsets = (
        (None, {"fields": ("username", "password")}),
        ("Personal info", {"fields": ("first_name", "last_name", "email", "phone")}),
        ("Role & Location", {"fields": ("roles", "staff_type", "service_location", "is_location_admin")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
    )

    add_fieldsets = (
        (None, {
            "classes": ("wide",),
            "fields": (
                "username", "email", "phone", "roles",
                "service_location", "is_location_admin",
                "password1", "password2", "is_staff", "is_active"
            ),
        }),
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request).prefetch_related("role_grants")
        if request.user.is_superuser:
            return qs
        if request.user.is_staff and request.user.service_location:
            return qs.filter(service_location=request.user.service_location)
        return qs.none()

    def save_model(self, request, obj, form, change):
        selected_roles = form.cleaned_data["roles"]
        if obj.role not in selected_roles:
            obj.role = selected_roles[0]
        super().save_model(request, obj, form, change)

        extra_roles = set(selected_roles) - {obj.role}
        UserRoleGrant.objects.filter(user=obj).exclude(role__in=extra_roles).delete()
        for role in extra_roles:
            UserRoleGrant.objects.get_or_create(user=obj, role=role)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "service_location" and not request.user.is_superuser:
            kwargs["queryset"] = Location.objects.filter(id=request.user.service_location_id)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(PartnerApplication)
class PartnerApplicationAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "business_name",
        "applicant_name",
        "username",
        "location",
        "status",
        "active_orders",
        "average_rating",
        "rating_count",
        "account_is_active",
        "created_at",
    )
    list_filter = ("status", "business_type", PartnerAccountActiveFilter, "created_at")
    search_fields = (
        "business_name",
        "first_name",
        "last_name",
        "user__username",
        "email",
        "phone",
        "location",
    )
    readonly_fields = (
        "user",
        "status",
        "reviewed_by",
        "reviewed_at",
        "created_at",
        "updated_at",
        "active_orders",
        "completed_orders",
        "average_rating",
        "rating_count",
        "account_is_active",
    )
    list_select_related = ("user", "reviewed_by")
    actions = ("approve_partner_applications", "reject_partner_applications")

    class KycSubmissionInline(admin.StackedInline):
        model = KycSubmission
        extra = 0
        can_delete = False
        fields = (
            "verification_type",
            "front_image_link",
            "back_image_link",
            "status",
            "reviewer_notes",
            "reviewed_by",
            "reviewed_at",
        )
        readonly_fields = ("verification_type", "front_image_link", "back_image_link", "reviewed_by", "reviewed_at")

        @admin.display(description="Front of ID")
        def front_image_link(self, obj):
            return self.document_link(obj.front_image, "View front image")

        @admin.display(description="Back of ID")
        def back_image_link(self, obj):
            return self.document_link(obj.back_image, "View back image")

        @staticmethod
        def document_link(image, label):
            return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', image.url, label) if image else "—"

    inlines = (KycSubmissionInline,)

    fieldsets = (
        ("Applicant", {"fields": ("user", "first_name", "last_name", "phone", "email")}),
        ("Business", {"fields": ("business_name", "business_type", "location", "pickup_address", "service_area", "machine_count", "pickup_latitude", "pickup_longitude")}),
        ("Review", {"fields": ("status", "reviewer_notes", "reviewed_by", "reviewed_at")}),
        ("Partner activity", {"fields": ("active_orders", "completed_orders", "average_rating", "rating_count", "account_is_active")}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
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
            average_rating_value=Avg("user__washed_orders__review__rating"),
            rating_count_value=Count("user__washed_orders__review", distinct=True),
        )


    @admin.display(description="Applicant", ordering="first_name")
    def applicant_name(self, obj):
        return f"{obj.first_name} {obj.last_name}".strip()

    @admin.display(description="Username", ordering="user__username")
    def username(self, obj):
        return obj.user.username

    @admin.display(description="Active orders", ordering="active_order_count")
    def active_orders(self, obj):
        return obj.active_order_count

    @admin.display(description="Completed orders", ordering="completed_order_count")
    def completed_orders(self, obj):
        return obj.completed_order_count

    @admin.display(description="Average rating", ordering="average_rating_value")
    def average_rating(self, obj):
        return obj.average_rating_value

    @admin.display(description="Ratings", ordering="rating_count_value")
    def rating_count(self, obj):
        return obj.rating_count_value

    @admin.display(boolean=True, description="Account active", ordering="user__is_active")
    def account_is_active(self, obj):
        return obj.user.is_active

    @admin.action(description="Approve selected partner applications")
    def approve_partner_applications(self, request, queryset):
        approved = 0
        skipped = 0
        for application in queryset.filter(status="pending").select_related("user"):
            try:
                approve_partner_application(application, request.user)
                approved += 1
            except ValidationError:
                skipped += 1

        if approved:
            self.message_user(request, f"Approved {approved} partner application(s).", messages.SUCCESS)
        if skipped:
            self.message_user(
                request,
                f"Could not approve {skipped} application(s). Verify their ID documents and ensure they are pending.",
                messages.WARNING,
            )

    @admin.action(description="Reject selected partner applications")
    def reject_partner_applications(self, request, queryset):
        updated = queryset.filter(status="pending").update(
            status="rejected",
            reviewed_by=request.user,
            reviewed_at=timezone.now(),
            reviewer_notes="Rejected from Django admin.",
            updated_at=timezone.now(),
        )
        self.message_user(request, f"Rejected {updated} partner application(s).", messages.SUCCESS)


@admin.register(KycSubmission)
class KycSubmissionAdmin(admin.ModelAdmin):
    list_display = ("user", "verification_type", "status", "reviewed_by", "created_at")
    list_filter = ("verification_type", "status", "created_at")
    search_fields = ("user__username", "user__email", "user__phone")
    readonly_fields = (
        "user",
        "partner_application",
        "verification_type",
        "front_image_link",
        "back_image_link",
        "created_at",
        "updated_at",
    )
    fields = (
        "user",
        "partner_application",
        "verification_type",
        "front_image_link",
        "back_image_link",
        "status",
        "reviewer_notes",
        "reviewed_by",
        "reviewed_at",
        "created_at",
        "updated_at",
    )

    @admin.display(description="Front of ID")
    def front_image_link(self, obj):
        return format_html('<a href="{}" target="_blank" rel="noopener">View front image</a>', obj.front_image.url) if obj.front_image else "—"

    @admin.display(description="Back of ID")
    def back_image_link(self, obj):
        return format_html('<a href="{}" target="_blank" rel="noopener">View back image</a>', obj.back_image.url) if obj.back_image else "—"


@admin.register(DataDeletionRequest)
class DataDeletionRequestAdmin(admin.ModelAdmin):
    list_display = ('id', 'request_type', 'account_email', 'account_phone', 'status', 'created_at')
    list_filter = ('request_type', 'status', 'created_at')
    search_fields = ('account_email', 'account_phone', 'details')
    readonly_fields = ('user', 'account_email', 'account_phone', 'request_type', 'details', 'created_at')
    fields = ('user', 'account_email', 'account_phone', 'request_type', 'details', 'status', 'review_notes', 'created_at', 'updated_at')


@admin.register(EmployeeHandbookAcknowledgement)
class EmployeeHandbookAcknowledgementAdmin(admin.ModelAdmin):
    list_display = ("user", "signature_name", "handbook_version", "signed_at")
    list_filter = ("handbook_version", "signed_at")
    search_fields = ("user__username", "signature_name")
    list_select_related = ("user",)
    readonly_fields = ("user", "signature_name", "handbook_version", "signed_at")


@admin.register(CartAddEvent)
class CartAddEventAdmin(admin.ModelAdmin):
    list_display = ("user", "service_name", "created_at", "order_placed_after_add")
    list_filter = ("created_at",)
    search_fields = ("user__username", "service_name")
    readonly_fields = ("event_id", "user", "service_id", "service_name", "created_at")
    list_select_related = ("user",)

    def get_queryset(self, request):
        subsequent_orders = Order.objects.filter(
            user_id=OuterRef("user_id"),
            created_at__gt=OuterRef("created_at"),
            services__id=OuterRef("service_id"),
        )
        return super().get_queryset(request).annotate(
            has_subsequent_order=Exists(subsequent_orders)
        )

    @admin.display(boolean=True, description="Same service ordered later")
    def order_placed_after_add(self, obj):
        return obj.has_subsequent_order

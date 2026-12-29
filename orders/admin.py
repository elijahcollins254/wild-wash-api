from django.contrib import admin
from .models import IncomingCallSession, Order

@admin.action(description="Mark selected orders as Ready")
def make_ready(modeladmin, request, queryset):
    queryset.update(status='ready')

@admin.action(description="Mark selected orders as Delivered")
def make_delivered(modeladmin, request, queryset):
    queryset.update(status='delivered')

@admin.action(description="Unassign rider from selected orders")
def unassign_rider(modeladmin, request, queryset):
    queryset.update(rider=None)

@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "services_display", "rider", "status", "urgency", "estimated_delivery", "created_at")
    list_filter = ("status", "urgency", "created_at", "rider")
    search_fields = ("user__username", "user__email", "services__name", "code")
    readonly_fields = ("created_at", "updated_at", "code", "services_display_readonly")
    actions = [make_ready, make_delivered, unassign_rider]
    ordering = ("-created_at",)
    list_per_page = 50  # Limit results per page to improve load time
    list_select_related = ("user", "service", "rider", "service_location")  # Optimize queries
    filter_horizontal = ("services",)  # Better UI for M2M field

    fieldsets = (
        (None, {"fields": ("code", "user", "services_display_readonly", "pickup_address", "dropoff_address", "status")}),
        ("Assignment", {"fields": ("rider", "service_location")}),
        ("Scheduling & urgency", {"fields": ("urgency", "estimated_delivery")}),
        ("Timestamps", {"fields": ("created_at", "updated_at")} ),
    )

    def services_display(self, obj):
        """Display all services for this order in list view"""
        services = obj.services.all()
        if services.exists():
            return ", ".join([service.name for service in services])
        elif obj.service:
            return obj.service.name
        return "No services"
    services_display.short_description = "Services"

    def services_display_readonly(self, obj):
        """Display services in readonly detail view"""
        if not obj.id:
            return "N/A"
        services = obj.services.all()
        if services.exists():
            html_list = "<ul style='margin: 0; padding-left: 20px;'>"
            for service in services:
                html_list += f"<li>{service.name} - KSh {service.price:,.0f}</li>"
            html_list += "</ul>"
            return html_list
        elif obj.service:
            return f"{obj.service.name} - KSh {obj.service.price:,.0f}"
        return "No services"
    services_display_readonly.short_description = "Services"
    services_display_readonly.allow_tags = True


@admin.register(IncomingCallSession)
class IncomingCallSessionAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "original_caller_number",
        "caller_number_e164",
        "caller_number_local",
        "called_number",
        "call_status",
        "customer_lookup_status",
    )
    list_filter = (
        "direction",
        "call_status",
        "customer_lookup_status",
        "is_active",
        "created_at",
    )
    search_fields = (
        "sautikit_session_id",
        "original_caller_number",
        "caller_number_e164",
        "caller_number_local",
        "called_number",
        "client_dialed_number",
        "vapi_call_id",
        "customer__phone",
        "orders__code",
    )
    ordering = ("-created_at",)
    list_per_page = 50
    list_select_related = ("customer",)
    readonly_fields = (
        "sautikit_session_id",
        "original_caller_number",
        "caller_number_e164",
        "caller_number_local",
        "called_number",
        "client_dialed_number",
        "direction",
        "call_state",
        "call_status",
        "is_active",
        "call_started_at",
        "customer",
        "customer_lookup_status",
        "orders",
        "vapi_call_id",
        "correlation_id",
        "provider_verified_at",
        "context_expires_at",
        "created_at",
        "updated_at",
    )
    fieldsets = (
        ("Call", {
            "fields": (
                "sautikit_session_id",
                "direction",
                "call_state",
                "call_status",
                "is_active",
                "call_started_at",
                "created_at",
                "updated_at",
            ),
        }),
        ("Phone numbers", {
            "fields": (
                "original_caller_number",
                "caller_number_e164",
                "caller_number_local",
                "called_number",
                "client_dialed_number",
            ),
        }),
        ("Customer lookup", {
            "fields": (
                "customer_lookup_status",
                "customer",
                "orders",
                "provider_verified_at",
                "context_expires_at",
            ),
        }),
        ("Vapi correlation", {
            "fields": ("vapi_call_id", "correlation_id"),
        }),
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

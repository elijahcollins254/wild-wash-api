# urls for Wild Wash Django apps
# -------------------------
# users/urls.py
# -------------------------
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    UserViewSet, LoginView, LogoutAllDevicesView, ChangePasswordView,
    get_csrf, RegisterView, UserProfileView, ProfileSetupView,
    EmployeeHandbookAcknowledgementView,
    HandbookEntryViewSet,
    CartAddEventsView,
    PublicUserCountView, PublicUserCountEventsView,
    LocationViewSet, StaffViewSet, StaffLoginView, AdminLoginView,
    RequestPasswordResetView, VerifyPasswordResetCodeView, ConfirmPasswordResetView,
    ActivityLogViewSet, DataDeletionRequestView, MobileGoogleAuthView,
    PartnerApplicationViewSet
)

router = DefaultRouter()
router.register(r'users', UserViewSet, basename='user')
router.register(r'locations', LocationViewSet, basename='location')
router.register(r'staff', StaffViewSet, basename='staff')
router.register(r'partner-applications', PartnerApplicationViewSet, basename='partner-application')
router.register(r'handbook', HandbookEntryViewSet, basename='handbook-entry')

urlpatterns = [
    path('me/', UserProfileView.as_view(), name='user-profile'),
    path(
        'employee-handbook/acknowledgement/',
        EmployeeHandbookAcknowledgementView.as_view(),
        name='employee-handbook-acknowledgement',
    ),
    path('profile/setup/', ProfileSetupView.as_view(), name='profile-setup'),
    path('count/', PublicUserCountView.as_view(), name='public-user-count'),
    path('count/events/', PublicUserCountEventsView.as_view(), name='public-user-count-events'),
    path('', include(router.urls)),
    path('register/', RegisterView.as_view(), name='register'),
    path('cart-add-events/', CartAddEventsView.as_view(), name='cart-add-events'),
    path('deletion-requests/', DataDeletionRequestView.as_view(), name='deletion-request-create'),
    path('login/', LoginView.as_view(), name='login'),
    path('logout-all/', LogoutAllDevicesView.as_view(), name='logout-all'),
    path('google-auth/mobile/', MobileGoogleAuthView.as_view(), name='google-auth-mobile'),
    path('staff/login/', StaffLoginView.as_view(), name='staff-login'),
    path('admin/login/', AdminLoginView.as_view(), name='admin-login'),
    path('change-password/', ChangePasswordView.as_view(), name='change-password'),
    path('csrf/', get_csrf, name='csrf'),
    path('password-reset/request/', RequestPasswordResetView.as_view(), name='password-reset-request'),
    path('password-reset/verify/', VerifyPasswordResetCodeView.as_view(), name='password-reset-verify'),
    path('password-reset/confirm/', ConfirmPasswordResetView.as_view(), name='password-reset-confirm'),
    path('users/<int:user_id>/activity-logs/', ActivityLogViewSet.as_view({'get': 'list'}), name='user-activity-logs'),
]


"""api URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include

from api.views import endpoint_index, health_check
from orders.voice_views import (
    SautikitCallEventsView,
    VapiIncomingCustomerContextView,
)


urlpatterns = [
    path('', endpoint_index, name='endpoint-index'),
    path('health/', health_check, name='health'),
    path('admin/', admin.site.urls),
    path(
        'webhooks/sautikit/events/<str:webhook_secret>/',
        SautikitCallEventsView.as_view(),
        name='sautikit-call-events',
    ),
    path(
        'voice/incoming-customer-context/',
        VapiIncomingCustomerContextView.as_view(),
        name='vapi-incoming-customer-context',
    ),
    path('orders/', include('orders.urls')),
    path('users/', include('users.urls')),
    path('services/', include('services.urls')),
    path('notifications/', include('notifications.urls')),
    path('payments/', include('payments.urls')),
    path('riders/', include('riders.urls')),
    path('offers/', include('offers.urls')),
    path('user/', include('subscriptions.urls')),
    path('loans/', include('financing.urls')),
    path('chat/', include('chat.urls')),
]

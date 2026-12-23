# financing/urls.py
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    BalanceSheetItemDetailView,
    BalanceSheetItemListCreateView,
    BalanceSheetReportDetailView,
    BalanceSheetReportListCreateView,
    LoanApplicationViewSet,
    InvestmentViewSet,
    create_loan_request,
)

router = DefaultRouter()
router.register(r'loans', LoanApplicationViewSet, basename='loan-application')
router.register(r'investments', InvestmentViewSet, basename='investment')

urlpatterns = [
    path('request/', create_loan_request, name='create-loan-request'),
    path('accounting/balance-sheet/reports/', BalanceSheetReportListCreateView.as_view(), name='balance-sheet-reports'),
    path('accounting/balance-sheet/reports/<int:pk>/', BalanceSheetReportDetailView.as_view(), name='balance-sheet-report-detail'),
    path('accounting/balance-sheet/reports/<int:report_id>/items/', BalanceSheetItemListCreateView.as_view(), name='balance-sheet-items'),
    path('accounting/balance-sheet/items/<int:pk>/', BalanceSheetItemDetailView.as_view(), name='balance-sheet-item-detail'),
    path('', include(router.urls)),
]

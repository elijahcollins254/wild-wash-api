# financing/urls.py
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    BalanceSheetItemDetailView,
    BalanceSheetItemListCreateView,
    BalanceSheetReportDetailView,
    BalanceSheetReportListCreateView,
    CompanyAssetDetailView,
    CompanyAssetListCreateView,
    ExpenseRecordDetailView,
    ExpenseRecordListCreateView,
    LoanApplicationViewSet,
    InvestmentViewSet,
    create_loan_request,
)

router = DefaultRouter()
router.register(r'loans', LoanApplicationViewSet, basename='loan-application')
router.register(r'investments', InvestmentViewSet, basename='investment')

urlpatterns = [
    path('request/', create_loan_request, name='create-loan-request'),
    path('accounting/assets/', CompanyAssetListCreateView.as_view(), name='company-assets'),
    path('accounting/assets/<int:pk>/', CompanyAssetDetailView.as_view(), name='company-asset-detail'),
    path('accounting/expenses/', ExpenseRecordListCreateView.as_view(), name='expense-records'),
    path('accounting/expenses/<int:pk>/', ExpenseRecordDetailView.as_view(), name='expense-record-detail'),
    path('accounting/balance-sheet/reports/', BalanceSheetReportListCreateView.as_view(), name='balance-sheet-reports'),
    path('accounting/balance-sheet/reports/<int:pk>/', BalanceSheetReportDetailView.as_view(), name='balance-sheet-report-detail'),
    path('accounting/balance-sheet/reports/<int:report_id>/items/', BalanceSheetItemListCreateView.as_view(), name='balance-sheet-items'),
    path('accounting/balance-sheet/items/<int:pk>/', BalanceSheetItemDetailView.as_view(), name='balance-sheet-item-detail'),
    path('', include(router.urls)),
]

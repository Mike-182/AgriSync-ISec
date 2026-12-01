from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("farmer/", views.farmer_dashboard, name="farmer_dashboard"),
    path("buyer/", views.buyer_dashboard, name="buyer_dashboard"),
    path("farmer/kra-report/", views.download_kra_report, name="download_kra_report"),
    path("receipt/expense/<int:expense_id>/", views.download_expense_receipt, name="download_expense_receipt"),
    path("receipt/order/<int:order_id>/", views.download_order_receipt, name="download_order_receipt"),
    path("logout/", views.logout_view, name="logout"),
    path("portal-admin/", views.staff_admin_dashboard, name="staff_admin_dashboard"),
    path("portal-admin/report/", views.download_admin_report, name="download_admin_report"),
]
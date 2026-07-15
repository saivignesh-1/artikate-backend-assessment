from django.urls import path

from orders import views

urlpatterns = [
    path("summary/", views.orders_summary, name="orders-summary"),
    path("summary/broken/", views.orders_summary_broken, name="orders-summary-broken"),
]

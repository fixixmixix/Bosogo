from django.contrib import admin
from django.urls import path
from django.views.generic import RedirectView

from bookings import views


urlpatterns = [
    path("", RedirectView.as_view(pattern_name="demo", permanent=False)),
    path("demo/", views.demo, name="demo"),
    path("healthz", views.health, name="health"),
    path("admin/", admin.site.urls),
    path("cottages/<slug:slug>/", views.storefront, name="storefront"),
    path("reservation/<uuid:reference>/", views.reservation, name="reservation"),
]

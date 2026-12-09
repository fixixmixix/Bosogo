from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path
from django.views.generic import RedirectView

from bookings import dashboard, promise_views, views


urlpatterns = [
    path("", RedirectView.as_view(pattern_name="demo", permanent=False)),
    path("demo/", views.demo, name="demo"),
    path("healthz", views.health, name="health"),
    path("admin/", admin.site.urls),
    path("cottages/<slug:slug>/", views.storefront, name="storefront"),
    path("reservation/<uuid:reference>/", views.reservation, name="reservation"),
    path("owner/", dashboard.home, name="owner_home"),
    path("owner/tasks/", dashboard.tasks, name="owner_tasks"),
    path("owner/setup/", dashboard.owner_setup, name="owner_setup"),
    path("owner/exports/", dashboard.owner_exports, name="owner_exports"),
    path("owner/exports/<int:organization_id>/<slug:report>/", dashboard.download_owner_export,
         name="owner_download_export"),
    path("owner/cottages/new/", dashboard.add_cottage, name="owner_add_cottage"),
    path("owner/cottages/<int:cottage_id>/settings/", dashboard.cottage_settings, name="owner_cottage_settings"),
    path("owner/calendar/", dashboard.calendar, name="owner_calendar"),
    path("owner/calendar/blocks/", dashboard.calendar_blocks, name="owner_calendar_blocks"),
    path("owner/calendar/blocks/<int:block_id>/reopen/", dashboard.reopen_calendar_block,
         name="owner_reopen_block"),
    path("owner/incidents/photo/<str:token>/", dashboard.incident_photo, name="owner_incident_photo"),
    path("owner/statistics/", dashboard.statistics, name="owner_statistics"),
    path("owner/resources/", promise_views.resources, name="owner_resources"),
    path("owner/resources/<int:resource_id>/", promise_views.edit_resource, name="owner_resource_edit"),
    path("owner/resources/<int:resource_id>/slots/<int:slot_id>/reopen/",
         promise_views.reopen_resource_slot, name="owner_reopen_resource_slot"),
    path("owner/resources/cottages/<int:cottage_id>/", promise_views.edit_resource, name="owner_cottage_resource"),
    path("owner/simulations/", promise_views.simulate, name="owner_simulation"),
    path("owner/login/", auth_views.LoginView.as_view(
        template_name="bookings/owner_login.html", redirect_authenticated_user=True,
    ), name="owner_login"),
    path("owner/logout/", auth_views.LogoutView.as_view(), name="owner_logout"),
    path("owner/telegram/", dashboard.telegram_settings, name="owner_telegram"),
    path("owner/telegram/delivery/", dashboard.telegram_delivery, name="owner_telegram_delivery"),
    path("owner/telegram/delivery/<int:notice_id>/retry/", dashboard.retry_telegram_delivery,
         name="owner_retry_telegram_delivery"),
    path("owner/bookings/new/", dashboard.add_booking, name="owner_add_booking"),
    path("owner/bookings/<uuid:reference>/", dashboard.booking_detail, name="owner_booking"),
    path("owner/bookings/<uuid:reference>/promises/", promise_views.booking_promises, name="owner_booking_promises"),
    path("owner/bookings/<uuid:reference>/payments/new/", dashboard.add_payment, name="owner_add_payment"),
    path("owner/bookings/<uuid:reference>/deposit/new/", dashboard.add_deposit_movement,
         name="owner_add_deposit_movement"),
    path("owner/bookings/<uuid:reference>/late-transfer/", dashboard.late_transfer,
         name="owner_late_transfer"),
    path("owner/bookings/<uuid:reference>/dates/", dashboard.change_dates, name="owner_change_dates"),
    path("owner/bookings/<uuid:reference>/anonymize/", dashboard.anonymize_guest, name="owner_anonymize_guest"),
    path("owner/bookings/<uuid:reference>/<slug:action>/", dashboard.booking_action,
         name="owner_booking_action"),
]

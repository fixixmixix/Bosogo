from django.contrib import admin

from .models import Booking, Cottage, Membership, Organization


admin.site.register([Cottage, Membership, Organization])


@admin.register(Booking)
class BookingAdmin(admin.ModelAdmin):
    list_display = ("cottage", "check_in", "check_out", "status", "hold_expires_at")
    list_filter = ("status", "cottage")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

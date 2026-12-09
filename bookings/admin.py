from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils.html import format_html

from .models import Booking, Cottage, Membership, Organization, OrganizationSubscription, SubscriptionPayment
from .subscription_payments import PaymentRejected, confirm_payment


admin.site.register([Cottage, Membership, Organization])


class SubscriptionPaymentForm(forms.Form):
    reference = forms.CharField(label="Номер полученной операции", max_length=100)
    amount = forms.IntegerField(label="Получено, сом", min_value=1, max_value=2**63 - 1)
    period_start = forms.DateField(label="Период с", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    period_end = forms.DateField(label="Период по", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))


@admin.register(OrganizationSubscription)
class OrganizationSubscriptionAdmin(admin.ModelAdmin):
    list_display = ("organization", "plan_name", "trial_ends_on", "paid_through", "pause_public_on_expiry")
    list_select_related = ("organization",)
    search_fields = ("organization__name", "plan_name")

    def get_readonly_fields(self, request, obj=None):
        return ("paid_from", "paid_through", "organization") if obj else ("paid_from",)

    def save_model(self, request, obj, form, change):
        if change:
            # Do not overwrite dates advanced concurrently by a confirmed payment.
            obj.save(update_fields=[
                "plan_name", "monthly_price_per_cottage", "trial_ends_on", "grace_days", "pause_public_on_expiry",
            ])
        else:
            super().save_model(request, obj, form, change)

    def get_list_display(self, request):
        if self.has_change_permission(request) and request.user.has_perm("bookings.add_subscriptionpayment"):
            return (*self.list_display, "payment_link")
        return self.list_display

    @admin.display(description="Оплата")
    def payment_link(self, subscription):
        url = reverse("admin:bookings_subscription_confirm_payment", args=[subscription.pk])
        return format_html('<a href="{}">Подтвердить оплату</a>', url)

    def get_urls(self):
        return [
            path("<int:object_id>/confirm-payment/", self.admin_site.admin_view(self.confirm_payment_view),
                 name="bookings_subscription_confirm_payment"),
        ] + super().get_urls()

    def confirm_payment_view(self, request, object_id):
        subscription = self.get_object(request, object_id)
        if subscription is None:
            raise Http404
        if not self.has_change_permission(request, subscription) or not request.user.has_perm("bookings.add_subscriptionpayment"):
            raise PermissionDenied
        form = SubscriptionPaymentForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            try:
                _, created = confirm_payment(subscription.pk, actor_id=request.user.pk, **form.cleaned_data)
            except PaymentRejected as error:
                form.add_error(None, str(error))
            else:
                message = "Оплата подтверждена." if created else "Оплата уже была подтверждена."
                self.message_user(request, message, level=messages.SUCCESS)
                return redirect("admin:bookings_organizationsubscription_changelist")
        return render(request, "admin/confirm_subscription_payment.html", {
            **self.admin_site.each_context(request),
            "title": f"Подтвердить оплату · {subscription.organization}",
            "form": form,
        })


@admin.register(SubscriptionPayment)
class SubscriptionPaymentAdmin(admin.ModelAdmin):
    list_display = ("subscription", "reference", "amount", "period_start", "period_end", "confirmed_at", "confirmed_by")
    list_select_related = ("subscription__organization", "confirmed_by")
    search_fields = ("reference", "subscription__organization__name")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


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

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import OrganizationSubscription


class PaymentRejected(ValueError):
    pass


@transaction.atomic
def confirm_payment(subscription_id, *, reference, amount, period_start, period_end, actor_id):
    subscription = OrganizationSubscription.objects.select_for_update().get(pk=subscription_id)
    reference = reference.strip()
    prior = subscription.payments.filter(reference=reference).first()
    if prior:
        if (prior.amount, prior.period_start, prior.period_end) == (amount, period_start, period_end):
            return prior, False
        raise PaymentRejected(_("Оплата с этим номером уже записана с другой суммой или периодом."))
    if not 1 <= len(reference) <= 100 or not 1 <= amount <= 2**63 - 1 or period_start > period_end:
        raise PaymentRejected(_("Укажите номер, положительную сумму и корректные даты периода."))
    today = timezone.localdate()
    previous_end = subscription.paid_through
    if previous_end and period_start <= previous_end:
        raise PaymentRejected(_("Оплачиваемый период пересекается с уже учтённым периодом."))
    follows_paid = previous_end is not None and (period_start - previous_end).days == 1
    trial_end = subscription.trial_ends_on
    covered_by_trial = (
        (previous_end is None or previous_end < today)
        and trial_end is not None and trial_end >= today and (period_start - trial_end).days <= 1
    )
    covered_by_paid = follows_paid and previous_end >= today
    if period_start > today and not (covered_by_paid or covered_by_trial):
        raise PaymentRejected(_("До начала нового периода есть разрыв. Укажите период, который уже начался."))

    payment = subscription.payments.create(
        reference=reference, amount=amount, period_start=period_start, period_end=period_end, confirmed_by_id=actor_id,
    )
    if not follows_paid:
        subscription.paid_from = period_start
    subscription.paid_through = period_end
    subscription.save(update_fields=["paid_from", "paid_through"])
    return payment, True

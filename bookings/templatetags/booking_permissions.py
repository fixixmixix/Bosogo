from django import template

from bookings.models import Membership


register = template.Library()


@register.simple_tag
def can_manage_telegram(user):
    return Membership.objects.filter(user=user, role=Membership.Role.OWNER).exists()

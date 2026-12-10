from django import template
from django.conf import settings

from bookings.models import Membership


register = template.Library()


@register.simple_tag
def is_organization_owner(user):
    return Membership.objects.filter(user=user, role=Membership.Role.OWNER).exists()


@register.simple_tag
def promise_engine_enabled():
    return settings.BOSOGO_PROMISE_ENGINE_ENABLED

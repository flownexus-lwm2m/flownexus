#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Members, API tokens, sites, users, and endpoint moves of the Settings page.

Views decide who may call these functions (site Admin or superuser); every change is
audited here. Endpoints move between two sites by superusers or by Admins of both sites,
for example from the default site that new endpoints join.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Prefetch, Q, QuerySet
from django.utils import timezone
from django.utils.translation import ngettext

from api.models import ApiToken
from core import audit
from core.logging import log_audit
from sensordata.live_events import publish_site_transfer
from sensordata.models import Endpoint, Site, SiteMembership

Role = SiteMembership.Role
User = get_user_model()

EXPIRING = timedelta(days=14)
ROLE_RANK = {Role.ADMIN: 0, Role.OPERATOR: 1, Role.VIEWER: 2}


def can_move(user, source: Site, target: Site) -> bool:
    """Superusers and Admins of both sites move endpoints from source to target."""
    return source != target and len(admin_sites(user, [source, target])) == 2


def move_targets(user, source: Site) -> list[Site]:
    """The other active sites to which the user may move endpoints of source."""
    if not admin_sites(user, [source]):
        return []
    return admin_sites(user, Site.objects.filter(is_active=True).exclude(pk=source.pk))


def admin_sites(user, sites) -> list[Site]:
    """The sites among sites in which the user manages members and API tokens."""
    if user.is_superuser:
        return list(sites)
    admin_ids = set(
        SiteMembership.objects.filter(
            user=user, role=Role.ADMIN, fleet_access=True, site__in=sites
        ).values_list("site_id", flat=True)
    )
    return [site for site in sites if site.id in admin_ids]


# ---------- members ----------


def members(sites, *, q: str = "", role: str = "") -> list[SiteMembership]:
    """Memberships of the sites, Admins first, then by username."""
    rows = SiteMembership.objects.filter(site__in=sites).select_related("user", "site")
    if q:
        rows = rows.filter(Q(user__username__icontains=q) | Q(user__email__icontains=q))
    if role:
        rows = rows.filter(role=role)
    return sorted(
        rows, key=lambda m: (ROLE_RANK.get(m.role, 9), m.user.username.lower(), m.site.name)
    )


def candidates(site: Site) -> QuerySet:
    """Active users without a membership in the site."""
    return (
        User.objects.filter(is_active=True)
        .exclude(site_memberships__site=site)
        .order_by("username")
    )


def add_member(site: Site, user, role: str, fleet_access: bool) -> SiteMembership:
    membership = SiteMembership.objects.create(
        site=site, user=user, role=role, fleet_access=fleet_access
    )
    audit.membership_event("created", membership)
    return membership


def change_member(membership: SiteMembership, role: str, fleet_access: bool) -> None:
    membership.role = role
    membership.fleet_access = fleet_access
    membership.save(update_fields=["role", "fleet_access"])
    audit.membership_event("updated", membership)


def remove_member(membership: SiteMembership) -> None:
    membership.delete()
    audit.membership_event("revoked", membership)


# ---------- API tokens ----------


@dataclass(frozen=True)
class TokenRow:
    token: ApiToken
    state: str
    usable: bool
    left: str = ""
    on: datetime | None = None


def token_row(token: ApiToken, now: datetime) -> TokenRow:
    if token.revoked_at is not None:
        return TokenRow(token, "revoked", False, on=token.revoked_at)
    if token.expires_at is None:
        return TokenRow(token, "active", True)
    left = token.expires_at - now
    if left <= timedelta(0):
        return TokenRow(token, "expired", False, on=token.expires_at)
    if left > EXPIRING:
        return TokenRow(token, "active", True, on=token.expires_at)
    days = max(1, -(-left // timedelta(days=1)))
    text = ngettext("%(count)d day", "%(count)d days", days) % {"count": days}
    return TokenRow(token, "expiring", True, left=text, on=token.expires_at)


def tokens(sites) -> list[TokenRow]:
    """API tokens of the sites, usable first, then newest first."""
    rows = ApiToken.objects.filter(site__in=sites).select_related("site", "created_by")
    now = timezone.now()
    return sorted(
        (token_row(token, now) for token in rows),
        key=lambda row: (not row.usable, -row.token.created_at.timestamp()),
    )


def create_token(site: Site, user, *, name: str, scope: str, days: int | None):
    """Create a token and return it with the raw key, which is shown only once."""
    if scope in ApiToken.SUPERUSER_ONLY_SCOPES and not getattr(user, "is_superuser", False):
        raise PermissionDenied("Only superusers can grant the firmware management scope.")
    token = ApiToken(site=site, name=name, scope=scope, created_by=user)
    if days:
        token.expires_at = timezone.now() + timedelta(days=days)
    raw = token.generate_key()
    token.save()
    audit.api_token_created(token)
    return token, raw


def revoke_token(token: ApiToken) -> None:
    token.revoked_at = timezone.now()
    token.save(update_fields=["revoked_at"])
    audit.api_token_revoked(token)


# ---------- sites and users (superuser), endpoint moves ----------


def site_rows() -> QuerySet[Site]:
    now = timezone.now()
    usable = Q(api_tokens__revoked_at__isnull=True) & (
        Q(api_tokens__expires_at__isnull=True) | Q(api_tokens__expires_at__gt=now)
    )
    return (
        Site.objects.filter(is_active=True)
        .annotate(
            endpoint_count=Count("endpoints", distinct=True),
            member_count=Count("memberships", distinct=True),
            token_count=Count("api_tokens", filter=usable, distinct=True),
        )
        .order_by("-is_default", "name")
    )


def user_rows(q: str = "") -> QuerySet:
    rows = User.objects.order_by("username").prefetch_related(
        Prefetch(
            "site_memberships",
            queryset=SiteMembership.objects.filter(site__is_active=True)
            .select_related("site")
            .order_by("site__name"),
        )
    )
    if q:
        rows = rows.filter(Q(username__icontains=q) | Q(email__icontains=q))
    return rows


def create_site(name: str, description: str) -> Site:
    site = Site.objects.create(name=name, description=description)
    audit.site_created(site)
    return site


def update_site(site: Site, name: str, description: str) -> Site:
    old_name = site.name
    site.name, site.description = name, description
    site.save(update_fields=["name", "description"])
    if name != old_name:
        audit.site_renamed(site, old_name)
    return site


@transaction.atomic
def create_user(form, *, site: Site | None, role: str, fleet_access: bool, superuser: bool):
    """Save a user creation form and the optional first membership."""
    user = form.save(commit=False)
    user.is_superuser = user.is_staff = superuser
    user.save()
    log_audit(
        "admin.user_created",
        f"Created user {user.username}",
        target_user=user.username,
        is_superuser=user.is_superuser,
    )
    if site is not None:
        add_member(site, user, role, fleet_access)
    return user


def set_superuser(user, superuser: bool) -> None:
    """Grant or revoke superuser rights; granting also opens the Django admin."""
    user.is_superuser = superuser
    user.is_staff = user.is_staff or superuser
    user.save(update_fields=["is_superuser", "is_staff"])
    if superuser:
        log_audit(
            "admin.superuser_granted",
            f"Granted superuser rights to {user.username}",
            target_user=user.username,
        )
    else:
        log_audit(
            "admin.superuser_revoked",
            f"Revoked superuser rights of {user.username}",
            target_user=user.username,
        )


@transaction.atomic
def move_endpoints(source: Site, target: Site, names: list[str]) -> int:
    """Move the named endpoints of source to target; callers check can_move."""
    endpoints = list(
        Endpoint.objects.select_for_update()
        .filter(endpoint__in=names, site=source)
        .exclude(site=target)
        .order_by("pk")
        .values_list("pk", "endpoint")
    )
    ids = [pk for pk, _name in endpoints]
    if not ids:
        return 0
    Endpoint.objects.filter(pk__in=ids).update(site=target)
    event = "device.site_assigned" if source.is_default else "device.site_transferred"
    for _pk, name in endpoints:
        log_audit(
            event,
            f"Moved device {name} to site {target.name}",
            device_id=name,
            from_site=source.name,
            to_site=target.name,
        )
    transaction.on_commit(lambda: publish_site_transfer(ids, source.id, target.id))
    return len(ids)

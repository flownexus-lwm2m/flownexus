#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Settings: Members, API tokens, Sites & Users (superusers), and Audit (placeholder).

Admins manage the members and API tokens of the current site; "All sites" lists those of
every site the user administers, read-only. Sites & Users is global and superuser-only,
so it stays writable in "All sites". Users below Admin get a 403 page with an empty state.
Endpoint moves are posted from Sites & Users and from the Endpoints page of a site.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from api.models import ApiToken
from sensordata.models import Endpoint, Site, SiteMembership
from ui.views import ALL_SITES_KEY

from .. import administration
from ..access import capabilities, fleet_access_required
from ..forms import (
    DEFAULT_TOKEN_EXPIRY,
    TOKEN_EXPIRY_DAYS,
    MemberForm,
    MoveForm,
    SiteForm,
    TokenForm,
    UserCreateForm,
)
from .updates import fleet_next

Role = SiteMembership.Role
AUDIT_ITEMS = (
    gettext_lazy("Who did what, when, and from which token or address"),
    gettext_lazy("Filter by user, event and endpoint"),
    gettext_lazy("Export for reviews"),
)


@dataclass(frozen=True)
class Tab:
    key: str
    label: str
    url_name: str
    superuser: bool = False
    soon: bool = False


TABS = (
    Tab("members", gettext_lazy("Members"), "fleet:settings"),
    Tab("tokens", gettext_lazy("API tokens"), "fleet:settings-tokens"),
    Tab("sites", gettext_lazy("Sites & Users"), "fleet:settings-sites", superuser=True),
    Tab("audit", gettext_lazy("Audit"), "fleet:settings-audit", soon=True),
)


def _all_sites(request) -> bool:
    return request.current_site_key == ALL_SITES_KEY


def _scope(request) -> list[Site]:
    """The sites whose members and tokens the page lists."""
    if _all_sites(request):
        return administration.admin_sites(request.user, request.shell_sites)
    site = getattr(request, "site", None)
    return administration.admin_sites(request.user, [site]) if site is not None else []


def _scope_name(request) -> str:
    if _all_sites(request):
        return _("all sites")
    site = getattr(request, "site", None)
    return site.name if site is not None else _("no site")


def _writable(request) -> bool:
    """Members and tokens change only in a single site, by its Admins and superusers."""
    return (
        capabilities(request).can_admin
        and not _all_sites(request)
        and getattr(request, "site", None) is not None
    )


def _admin_site(request) -> Site:
    if not _writable(request):
        raise PermissionDenied
    return request.site


def _superuser(request) -> None:
    if not request.user.is_superuser:
        raise PermissionDenied


def _int_pk(value: str | None) -> int:
    if not value or not value.isdigit():
        raise Http404
    return int(value)


def _return_url(request, url_name: str) -> str:
    return request.get_full_path() if request.method == "GET" else reverse(url_name)


def _page(request, tab: str, context: dict, status: int = 200):
    if not capabilities(request).can_view_settings:
        context = {"scope_name": _scope_name(request)}
        return render(request, "fleet/settings_tabs/denied.html", context, status=403)
    superuser = request.user.is_superuser
    if tab == "sites" and not superuser:
        raise Http404
    default_site = Site.objects.filter(is_default=True).first() if superuser else None
    waiting = default_site.endpoints.count() if default_site is not None else 0
    context = {
        "tabs": [
            {
                "tab": item,
                "url": reverse(item.url_name),
                "active": item.key == tab,
                "count": waiting if item.key == "sites" else 0,
            }
            for item in TABS
            if superuser or not item.superuser
        ],
        "tab": tab,
        "scope_name": _scope_name(request),
        "all_sites": _all_sites(request),
        "has_site": getattr(request, "site", None) is not None,
        "writable": _writable(request),
        "default_site": default_site,
        "waiting": waiting,
        "next": request.get_full_path(),
        **context,
    }
    return render(request, f"fleet/settings_tabs/{tab}.html", context, status=status)


# ---------- Members ----------


def _member_text(membership: SiteMembership) -> dict[str, str]:
    return {
        "user": membership.user.get_username(),
        "site": membership.site.name,
        "role": membership.get_role_display(),
    }


def _members(request, member_form: MemberForm | None = None, status: int = 200):
    sites = _scope(request)
    q = (request.GET.get("q") or "").strip()
    role = request.GET.get("role", "")
    role = role if role in Role.values else ""
    writable = _writable(request)
    return _page(
        request,
        "members",
        {
            "rows": administration.members(sites, q=q, role=role),
            "total": SiteMembership.objects.filter(site__in=sites).count(),
            "q": q,
            "role": role,
            "roles": Role.choices,
            "filtered": bool(q or role),
            "candidates": administration.candidates(request.site) if writable else [],
            "member_form": member_form,
            "next": _return_url(request, "fleet:settings"),
        },
        status=status,
    )


@fleet_access_required
def settings(request):
    return _members(request)


@require_POST
@fleet_access_required
def member_save(request):
    site = _admin_site(request)
    next_url = fleet_next(request, reverse("fleet:settings"))
    membership_id = request.POST.get("membership", "")
    if membership_id:
        membership = get_object_or_404(
            SiteMembership.objects.select_related("user", "site"),
            pk=_int_pk(membership_id),
            site=site,
        )
        if membership.user_id == request.user.id:
            raise PermissionDenied
        form = MemberForm(request.POST, adding=False)
        if not form.is_valid():
            messages.error(request, _("The membership was not changed."))
            return redirect(next_url)
        administration.change_member(
            membership, form.cleaned_data["role"], form.cleaned_data["fleet_access"]
        )
        if membership.fleet_access:
            text = _("%(user)s in %(site)s: %(role)s.") % _member_text(membership)
        else:
            text = _("%(user)s in %(site)s: %(role)s, customer apps only.") % _member_text(
                membership
            )
        messages.success(request, text)
        return redirect(next_url)
    form = MemberForm(request.POST, candidates=administration.candidates(site))
    if not form.is_valid():
        return _members(request, member_form=form, status=400)
    data = form.cleaned_data
    membership = administration.add_member(site, data["user"], data["role"], data["fleet_access"])
    messages.success(
        request, _("%(user)s added to %(site)s as %(role)s.") % _member_text(membership)
    )
    return redirect(next_url)


@require_POST
@fleet_access_required
def member_remove(request):
    site = _admin_site(request)
    membership = get_object_or_404(
        SiteMembership.objects.select_related("user", "site"),
        pk=_int_pk(request.POST.get("membership")),
        site=site,
    )
    if membership.user_id == request.user.id:
        raise PermissionDenied
    administration.remove_member(membership)
    messages.success(request, _("%(user)s removed from %(site)s.") % _member_text(membership))
    return redirect(fleet_next(request, reverse("fleet:settings")))


# ---------- API tokens ----------


def _tokens(request, token_form: TokenForm | None = None, created=None, status: int = 200):
    sites = _scope(request)
    q = (request.GET.get("q") or "").strip()
    inactive = request.GET.get("inactive") == "1"
    every = administration.tokens(sites)
    shown = every if inactive else [row for row in every if row.usable]
    needle = q.lower()
    rows = [
        row
        for row in shown
        if needle in row.token.name.lower() or needle in row.token.prefix.lower()
    ]
    return _page(
        request,
        "tokens",
        {
            "rows": rows,
            "total": len(every),
            "shown_total": len(shown),
            "q": q,
            "inactive": inactive,
            "filtered": bool(q),
            "token_form": token_form,
            "created": created,
            "expiry_days": TOKEN_EXPIRY_DAYS,
            "default_expiry": DEFAULT_TOKEN_EXPIRY,
            "scopes": ApiToken.Scope.choices,
            "api_url": request.build_absolute_uri(reverse("api:endpoint-list")),
            "next": _return_url(request, "fleet:settings-tokens"),
            "reset_url": (
                f"{reverse('fleet:settings-tokens')}?inactive=1"
                if inactive
                else reverse("fleet:settings-tokens")
            ),
            "show_inactive_url": f"{reverse('fleet:settings-tokens')}?inactive=1",
        },
        status=status,
    )


@fleet_access_required
def settings_tokens(request):
    return _tokens(request)


@require_POST
@fleet_access_required
def token_create(request):
    site = _admin_site(request)
    form = TokenForm(request.POST)
    if not form.is_valid():
        return _tokens(request, token_form=form, status=400)
    token, raw = administration.create_token(
        site,
        request.user,
        name=form.cleaned_data["name"],
        scope=form.cleaned_data["scope"],
        days=form.cleaned_data["expires"],
    )
    # Rendered, not redirected: the raw key is stored nowhere and shown only in this response.
    response = _tokens(request, created={"token": token, "raw": raw})
    response["Cache-Control"] = "no-store"
    return response


@require_POST
@fleet_access_required
def token_revoke(request):
    site = _admin_site(request)
    token = get_object_or_404(ApiToken, pk=_int_pk(request.POST.get("token")), site=site)
    if token.revoked_at is None:
        administration.revoke_token(token)
        messages.success(request, _("Token %(name)s revoked.") % {"name": token.name})
    return redirect(fleet_next(request, reverse("fleet:settings-tokens")))


# ---------- Sites & Users ----------


def _sites(request, site_form=None, user_form=None, edit_form=None, status: int = 200):
    uq = (request.GET.get("uq") or "").strip() if request.method == "GET" else ""
    users = list(administration.user_rows(uq))
    endpoints = Endpoint.objects.filter(site__is_active=True).order_by("endpoint")
    return _page(
        request,
        "sites",
        {
            "sites": list(administration.site_rows()),
            "users": users,
            "user_total": get_user_model().objects.count() if uq else len(users),
            "uq": uq,
            "filtered": bool(uq),
            "move_endpoints": endpoints.values("endpoint", "site_id"),
            "site_form": site_form,
            "edit_form": edit_form,
            "user_form": user_form,
            "roles": Role.choices,
            "members_url": reverse("fleet:settings"),
            "next": reverse("fleet:settings-sites"),
        },
        status=status,
    )


@fleet_access_required
def settings_sites(request):
    return _sites(request)


@require_POST
@fleet_access_required
def site_create(request):
    _superuser(request)
    form = SiteForm(request.POST)
    if not form.is_valid():
        return _sites(request, site_form=form, status=400)
    site = administration.create_site(form.cleaned_data["name"], form.cleaned_data["description"])
    messages.success(
        request,
        _("Site %(name)s created. Assign endpoints and add members next.") % {"name": site.name},
    )
    return redirect("fleet:settings-sites")


@require_POST
@fleet_access_required
def site_edit(request):
    _superuser(request)
    site = get_object_or_404(Site, pk=_int_pk(request.POST.get("site")), is_active=True)
    old_name = site.name
    form = SiteForm(request.POST, instance=site)
    if not form.is_valid():
        return _sites(request, edit_form=form, status=400)
    administration.update_site(
        Site.objects.get(pk=site.pk), form.cleaned_data["name"], form.cleaned_data["description"]
    )
    if form.cleaned_data["name"] != old_name:
        text = _("Site %(old)s renamed to %(name)s.")
    else:
        text = _("Site %(name)s saved.")
    messages.success(request, text % {"old": old_name, "name": form.cleaned_data["name"]})
    return redirect("fleet:settings-sites")


@require_POST
@fleet_access_required
def user_create(request):
    _superuser(request)
    form = UserCreateForm(request.POST)
    if not form.is_valid():
        return _sites(request, user_form=form, status=400)
    data = form.cleaned_data
    site = data["site"]
    user = administration.create_user(
        form,
        site=site,
        role=data["role"],
        fleet_access=data["fleet_access"],
        superuser=data["is_superuser"],
    )
    if site is None:
        text = _("User %(user)s created.") % {"user": user.username}
    else:
        text = _("User %(user)s created and added to %(site)s.") % {
            "user": user.username,
            "site": site.name,
        }
    messages.success(request, text)
    return redirect("fleet:settings-sites")


@require_POST
@fleet_access_required
def user_superuser(request):
    _superuser(request)
    user = get_object_or_404(get_user_model(), pk=_int_pk(request.POST.get("user")))
    if user == request.user:
        raise PermissionDenied
    superuser = request.POST.get("superuser") == "1"
    if user.is_superuser != superuser:
        administration.set_superuser(user, superuser)
    if superuser:
        text = _("%(user)s is a superuser now.")
    else:
        text = _("%(user)s is no longer a superuser.")
    messages.success(request, text % {"user": user.get_username()})
    return redirect("fleet:settings-sites")


@require_POST
@fleet_access_required
def endpoints_move(request):
    next_url = fleet_next(request, reverse("fleet:settings-sites"))
    form = MoveForm(request.POST)
    if not form.is_valid():
        errors = [error for field in form.errors.values() for error in field]
        messages.error(request, " ".join(errors))
        return redirect(next_url)
    source, target = form.cleaned_data["source"], form.cleaned_data["target"]
    if not administration.can_move(request.user, source, target):
        raise PermissionDenied
    moved = administration.move_endpoints(source, target, form.cleaned_data["endpoints"])
    if not moved:
        messages.error(request, _("No endpoint was moved. Reload the page and try again."))
    else:
        text = ngettext(
            "%(count)d endpoint moved to %(site)s.",
            "%(count)d endpoints moved to %(site)s.",
            moved,
        )
        messages.success(request, text % {"count": moved, "site": target.name})
    return redirect(next_url)


# ---------- Audit ----------


@fleet_access_required
def settings_audit(request):
    return _page(request, "audit", {"audit_items": AUDIT_ITEMS})

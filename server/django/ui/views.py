#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.conf import settings
from django.contrib.auth import login
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, resolve_url
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.demo import is_demo_user, resolve_demo_user
from sensordata.models import Site, SiteMembership

from . import customer_apps
from .access import has_fleet_access, is_site_member

ALL_SITES_KEY = "all"


def home(request):
    """Redirect authenticated users to their shell: Fleet if permitted, else first customer app."""
    if has_fleet_access(request):
        return redirect("fleet:index")
    if is_site_member(request):
        if installed := customer_apps.installed():
            return redirect(installed[0].url)
    raise PermissionDenied


@require_POST
def switch_site(request):
    """Store the selected site in the session and return to the page of the form."""
    key = request.POST.get("site", "")
    user = request.user
    if key == ALL_SITES_KEY:
        if len(getattr(request, "available_sites", [])) > 1:
            request.session["current_site_id"] = ALL_SITES_KEY
    elif key.isdigit():
        sites = Site.objects.filter(id=int(key), is_active=True)
        if not user.is_superuser:
            sites = sites.filter(id__in=SiteMembership.objects.filter(user=user).values("site_id"))
        if site := sites.first():
            request.session["current_site_id"] = site.id

    next_url = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = "/"
    return redirect(next_url)


class LoginView(auth_views.LoginView):
    """Login page that offers the visitor login when the demo user is usable."""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["demo_login_enabled"] = resolve_demo_user(warn=False) is not None
        return context


@login_not_required
@require_POST
def demo_login(request):
    """Sign in as the read-only demo user without a password."""
    if not settings.DEMO_USER:
        raise Http404
    user = resolve_demo_user()
    if user is None:
        raise PermissionDenied
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    request.session.set_expiry(settings.DEMO_SESSION_AGE)
    next_url = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = resolve_url(settings.LOGIN_REDIRECT_URL)
    return redirect(next_url)


def password_change(request, *args, **kwargs):
    """The shared demo account keeps its password."""
    if is_demo_user(request.user):
        raise PermissionDenied
    return auth_views.PasswordChangeView.as_view()(request, *args, **kwargs)

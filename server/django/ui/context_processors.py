#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.urls import NoReverseMatch, reverse
from django.utils.translation import gettext as _

from core.demo import is_demo_user
from core.timezones import profile_time_zone
from sensordata.models import SiteMembership

from . import customer_apps
from .access import has_fleet_access, site_role
from .version import app_version
from .views import ALL_SITES_KEY


def _client_strings() -> dict[str, str]:
    return {
        "requestFailed": _("The request failed. The page shows the last loaded data."),
        "permissionDenied": _("You do not have permission for this action."),
        "networkError": _("The server cannot be reached. The page shows the last loaded data."),
        "close": _("Close"),
        "justNow": _("just now"),
        "liveStoppedSince": _("Live updates stopped since %(time)s"),
    }


def _site_choices(request, sites) -> list[tuple[str, str]]:
    """Offer "All sites" only when it covers exactly the sites of the shell."""
    choices = [(str(site.id), site.name) for site in sorted(sites, key=lambda s: s.name)]
    if len(sites) > 1 and len(sites) == len(getattr(request, "available_sites", sites)):
        choices.insert(0, (ALL_SITES_KEY, _("All sites")))
    return choices


def _shells(request, current_app) -> list[dict]:
    """Return the shell-switcher entries; only fleet users see the switcher."""
    installed = customer_apps.installed()
    if not installed or not has_fleet_access(request):
        return []
    try:
        fleet_url = reverse("fleet:index")
    except NoReverseMatch:
        return []
    namespaces = getattr(request.resolver_match, "namespaces", [])
    in_fleet = bool(namespaces) and namespaces[0] == "fleet"
    shells = [{"label": _("Fleet"), "url": fleet_url, "active": in_fleet}]
    shells += [
        {"label": app.verbose_name, "url": app.url, "active": app is current_app}
        for app in installed
    ]
    return shells


def _home_url(namespaces: list[str], current_app) -> str:
    if current_app is not None:
        return current_app.url
    if namespaces[:1] == ["fleet"]:
        try:
            return reverse("fleet:index")
        except NoReverseMatch:
            pass
    return "/"


def _profile_url(request) -> str:
    """Fleet users open the fleet profile; customer users change their password."""
    if has_fleet_access(request):
        try:
            return reverse("fleet:profile")
        except NoReverseMatch:
            pass
    return reverse("password_change")


def _preferences_url(request) -> str:
    if not has_fleet_access(request) or is_demo_user(request.user):
        return ""
    try:
        return reverse("fleet:profile") + "#preferences"
    except NoReverseMatch:
        return ""


def ui(request):
    """Provide shell, site, and role context to the templates of the ui base."""
    time_zone = profile_time_zone(request)
    context = {
        "ui_client_strings": _client_strings(),
        "ui_client_config": {"timeZone": time_zone},
        "ui_time_zone": time_zone,
        "ui_version": app_version(),
    }
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return context

    namespaces = getattr(getattr(request, "resolver_match", None), "namespaces", [])
    current_app = customer_apps.by_slug(namespaces[0]) if namespaces else None
    sites = getattr(request, "shell_sites", None)
    if sites is None:
        sites = getattr(request, "available_sites", [])
    choices = _site_choices(request, sites)
    current_key = getattr(request, "current_site_key", None) or ""
    current_label = dict(choices).get(current_key, _("No site"))
    role = site_role(request)
    if user.is_superuser:
        role_label = _("Global admin")
    else:
        role_label = SiteMembership.Role(role).label if role else ""

    context.update(
        {
            "ui_app": current_app,
            "ui_home_url": _home_url(namespaces, current_app),
            "ui_all_sites": current_key == ALL_SITES_KEY,
            "ui_profile_url": _profile_url(request),
            "ui_preferences_url": _preferences_url(request),
            "ui_is_demo_user": is_demo_user(user),
            "ui_site_choices": choices if len(choices) > 1 else [],
            "ui_current_site_key": current_key,
            "ui_current_site_label": current_label,
            "ui_role": role,
            "ui_role_label": role_label,
            "ui_shells": _shells(request, current_app),
        }
    )
    return context

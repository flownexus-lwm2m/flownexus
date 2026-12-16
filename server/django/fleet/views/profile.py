#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Profile: account, language and time zone, password change, and the user's sites and roles."""

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.utils import translation
from django.utils.translation import gettext as _

from core.demo import is_demo_user
from core.logging import log_audit
from sensordata.models import UserProfile

from ..access import fleet_access_required
from ..forms import ProfilePasswordForm, ProfilePreferencesForm

PREFERENCES = "preferences"


def _save_preferences(request, form):
    profile = form.save()
    # The new language applies from the next request; the message is shown there.
    language = profile.language or translation.get_language_from_request(request)
    with translation.override(language):
        messages.success(request, _("Language and time zone saved."))


@fleet_access_required
def profile(request):
    user = request.user
    if request.method == "POST" and is_demo_user(user):
        raise PermissionDenied
    status = 200
    stored = getattr(request, "user_profile", None) or UserProfile(user=user)
    password_form = ProfilePasswordForm(user=user)
    preferences_form = ProfilePreferencesForm(instance=stored)
    if request.method == "POST" and request.POST.get("form") == PREFERENCES:
        preferences_form = ProfilePreferencesForm(instance=stored, data=request.POST)
        if preferences_form.is_valid():
            _save_preferences(request, preferences_form)
            return redirect("fleet:profile")
        status = 400
    elif request.method == "POST":
        password_form = ProfilePasswordForm(user=user, data=request.POST)
        if password_form.is_valid():
            password_form.save()
            # Keeps this session; the new password hash ends the others.
            update_session_auth_hash(request, password_form.user)
            log_audit(
                "auth.password_changed",
                f"User {user.username} changed password",
                target_user=user.username,
            )
            messages.success(request, _("Password changed. Other sessions are signed out."))
            return redirect("fleet:profile")
        status = 400
    memberships = (
        user.site_memberships.filter(site__is_active=True)
        .select_related("site")
        .order_by("site__name")
    )
    return render(
        request,
        "fleet/profile.html",
        {
            "form": password_form,
            "preferences_form": preferences_form,
            "memberships": memberships,
        },
        status=status,
    )

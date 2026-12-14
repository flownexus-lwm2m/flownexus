#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Profile: account, password change, and the user's sites and roles."""

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from core.logging import log_audit

from ..access import fleet_access_required
from ..forms import ProfilePasswordForm


@fleet_access_required
def profile(request):
    user = request.user
    status = 200
    if request.method == "POST":
        form = ProfilePasswordForm(user=user, data=request.POST)
        if form.is_valid():
            form.save()
            # Keeps this session; the new password hash ends the others.
            update_session_auth_hash(request, form.user)
            log_audit(
                "auth.password_changed",
                f"User {user.username} changed password",
                target_user=user.username,
            )
            messages.success(request, _("Password changed. Other sessions are signed out."))
            return redirect("fleet:profile")
        status = 400
    else:
        form = ProfilePasswordForm(user=user)
    memberships = (
        user.site_memberships.filter(site__is_active=True)
        .select_related("site")
        .order_by("site__name")
    )
    return render(
        request,
        "fleet/profile.html",
        {"form": form, "memberships": memberships},
        status=status,
    )

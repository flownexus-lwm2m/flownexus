#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.shortcuts import render
from django.urls import path
from django.utils import timezone

from core.events import site_topic
from ui.access import site_member_required


@site_member_required
def index(request):
    site = getattr(request, "site", None)
    context = {
        "topics": site_topic(site.id, "endpoints") if site else "",
        "now": timezone.now(),
    }
    return render(request, "sample_app/index.html", context)


urlpatterns = [
    path("", index, name="index"),
]

#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.shortcuts import render

from ..access import fleet_access_required


@fleet_access_required
def index(request):
    return render(request, "fleet/index.html")

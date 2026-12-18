#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponse
from django.template import loader
from django.urls import include, path
from django.views.generic.base import RedirectView
from django.views.static import serve

from core.logging import get_request_id
from core.sse import event_stream
from ui import customer_apps
from ui import views as ui_views


@login_not_required
def healthz(_request):
    """Quiet liveness probe for container healthchecks."""
    return HttpResponse("ok", content_type="text/plain")


def server_error(request):
    """Render 500 page with request_id and no stack trace or internal hostname."""
    request_id = getattr(request, "request_id", None) or get_request_id()
    try:
        body = loader.render_to_string("500.html", {"request_id": request_id})
        return HttpResponse(body, status=500, content_type="text/html")
    except Exception:
        msg = (
            f"Internal Server Error (request_id={request_id})"
            if request_id
            else "Internal Server Error"
        )
        return HttpResponse(msg, status=500, content_type="text/plain")


handler500 = "core.urls.server_error"


urlpatterns = [
    path("healthz", healthz, name="healthz"),
    path(
        "favicon.ico",
        login_not_required(
            RedirectView.as_view(
                url=f"{settings.STATIC_URL}img/flownexus_favicon.svg",
                permanent=True,
            )
        ),
    ),
    path("admin/", admin.site.urls),
    path("events/", event_stream, name="events"),
    path("flownexus/ingest/", include("sensordata.urls")),
    path("fleet/", include("fleet.urls")),
    *customer_apps.urlpatterns(),
    path("", include("api.urls")),
    path("", include("ui.urls")),
    path("accounts/login/", ui_views.LoginView.as_view(), name="login"),
    path("accounts/demo-login/", ui_views.demo_login, name="demo-login"),
    path("account/", ui_views.account, name="account"),
    path("accounts/password_change/", ui_views.password_change, name="password_change"),
    path("accounts/", include("django.contrib.auth.urls")),
]

# Serve static firmware files
urlpatterns += static(
    settings.MEDIA_URL, view=login_not_required(serve), document_root=settings.MEDIA_ROOT
)

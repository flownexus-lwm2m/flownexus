#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from dataclasses import asdict

from django.conf import settings
from django.utils.translation import gettext as _

from .access import capabilities
from .navigation import navigation


def security_warnings() -> list[dict[str, str]]:
    """Deployment settings that weaken device security; shown on every fleet page."""
    warnings = []
    if settings.ALLOW_PLAINTEXT_COAP:
        warnings.append(
            {
                "title": _("Unencrypted CoAP is enabled."),
                "text": _(
                    "Devices can register without DTLS on port 5683. Disable it once all "
                    "devices use DTLS."
                ),
            }
        )
    if not settings.FW_REQUIRE_MTLS:
        warnings.append(
            {
                "title": _("The firmware host does not require client certificates."),
                "text": _("Anyone who knows an image URL can download the image."),
            }
        )
    return warnings


def fleet(request):
    """Provide capability flags and navigation to the templates of the fleet UI only."""
    match = getattr(request, "resolver_match", None)
    user = getattr(request, "user", None)
    if (
        not match
        or match.namespaces[:1] != ["fleet"]
        or not getattr(user, "is_authenticated", False)
    ):
        return {}
    caps = capabilities(request)
    return {
        **asdict(caps),
        "fleet_nav": navigation(request, caps),
        "security_warnings": security_warnings(),
    }

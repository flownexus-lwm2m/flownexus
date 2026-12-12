#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import UTC

from django import template
from django.utils.html import format_html

register = template.Library()


@register.simple_tag
def ui_time(value, style="datetime"):
    """Render a timestamp that ui.js shows in the browser timezone; UTC without JavaScript."""
    if value is None:
        return ""
    value = value.astimezone(UTC)
    return format_html(
        '<time datetime="{}" data-ui-time="{}">{} UTC</time>',
        value.isoformat().replace("+00:00", "Z"),
        style,
        value.strftime("%Y-%m-%d %H:%M"),
    )

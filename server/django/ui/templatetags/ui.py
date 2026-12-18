#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import json
from datetime import UTC

from django import template
from django.templatetags.static import static
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _

from ui import formatting, listing, states

register = template.Library()

ICON_SPRITE = "vendor/tabler-icons/tabler-sprite.svg"
# Server fallback text per kind; ui.js replaces it with browser-local time.
TIME_FORMATS = {
    "recent": "%Y-%m-%d %H:%M",
    "event": "%Y-%m-%d %H:%M:%S",
    "date": "%Y-%m-%d",
    "clock": "%H:%M:%S",
}


@register.simple_tag
def icon(name, css_class="", label=""):
    """Render a Tabler icon from the vendored sprite; with a label it is announced as an image."""
    a11y = (
        format_html('role="img" aria-label="{}"', label)
        if label
        else mark_safe('aria-hidden="true"')
    )
    return format_html(
        '<svg class="icon{}" {} focusable="false"><use href="{}#tabler-{}"></use></svg>',
        f" {css_class}" if css_class else "",
        a11y,
        static(ICON_SPRITE),
        name,
    )


@register.simple_tag
def ui_time(value, kind="event", css_class=""):
    """Render a timestamp that ui.js formats in the browser timezone; UTC without JavaScript.

    Kinds: recent (relative under 24 h), event (absolute to the second), date, clock.
    """
    if value is None:
        return ""
    if kind not in TIME_FORMATS:
        raise template.TemplateSyntaxError(f"ui_time: unknown kind {kind!r}")
    value = value.astimezone(UTC)
    text = value.strftime(TIME_FORMATS[kind])
    return format_html(
        '<time datetime="{}" data-ui-time="{}" title="{} UTC"{}>{}</time>',
        value.isoformat().replace("+00:00", "Z"),
        kind,
        value.strftime("%Y-%m-%d %H:%M:%S"),
        format_html(' class="{}"', css_class) if css_class else "",
        text if kind == "date" else f"{text} UTC",
    )


@register.simple_tag
def state_badge(kind, key, variant="status", **context):
    """Render a state from ui.states: a status pill, a badge, or an icon for dense tables."""
    state = states.resolve(kind, key, **context)
    if variant == "icon":
        return format_html(
            '<span class="fnx-st fnx-tone-{}" title="{}: {}">{}<span class="visually-hidden">{}'
            "</span></span>",
            state.tone,
            state.label,
            state.help,
            icon(state.icon),
            state.label,
        )
    if variant not in ("status", "badge"):
        raise template.TemplateSyntaxError(f"state_badge: unknown variant {variant!r}")
    return format_html(
        '<span class="{} fnx-tone-{}" title="{}">{}{}</span>',
        variant,
        state.tone,
        state.help,
        icon(state.icon),
        state.label,
    )


@register.simple_tag
def missing(reason=""):
    """Render a missing value: a muted dash with the reason in the tooltip."""
    return format_html(
        '<span class="fnx-muted" title="{}">—</span>', reason or _("Not reported by the device")
    )


@register.filter
def percent(part, total):
    return formatting.percent(part, total)


@register.simple_tag(takes_context=True)
def query_url(context, **changes):
    """Return the current URL with changed query parameters; the cursor is reset."""
    return listing.query_url(context["request"], **changes)


@register.inclusion_tag("ui/partials/empty.html")
def empty_state(
    icon,
    title,
    text="",
    *,
    items=(),
    note="",
    actions=(),
    soon=False,
    size="card",
    colspan=1,
    tone="",
    action_url="",
    action_label="",
    action_icon="",
    action_primary=False,
):
    """Render an empty state; size is card (own card), row (table row), or widget.

    Views pass actions as dicts with url, label, icon, and primary; templates can pass
    one action through the action_* arguments.
    """
    if size not in ("card", "row", "widget"):
        raise template.TemplateSyntaxError(f"empty_state: unknown size {size!r}")
    actions = list(actions)
    if action_url:
        actions.append(
            {
                "url": action_url,
                "label": action_label,
                "icon": action_icon,
                "primary": action_primary,
            }
        )
    return {
        "icon": icon,
        "title": title,
        "text": text,
        "items": items,
        "note": note,
        "actions": actions[:2],
        "soon": soon,
        "size": size,
        "colspan": colspan,
        "tone": tone,
    }


@register.simple_tag
def chart(spec, css_class=""):
    """Render a ui.charts.Chart for ui/chart.js; the label is the accessible summary."""
    return format_html(
        '<div class="fnx-chart fnx-chart-{}{}" data-ui-chart="{}" role="img" aria-label="{}">'
        "</div>",
        spec.kind,
        (" fnx-chart-zoomable" if spec.zoom else "") + (f" {css_class}" if css_class else ""),
        json.dumps(spec.spec(), separators=(",", ":")),
        spec.label,
    )

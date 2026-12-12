#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Customer apps: Django apps that register under the `flownexus.apps` entry point group.

An entry point names the app module or its AppConfig, for example
`pump_monitor = "pump_monitor"`. The AppConfig subclasses CustomerAppConfig;
the app is mounted at /apps/<slug>/ with its urlconf as the URL namespace <slug>.
"""

import re

from django.apps import AppConfig, apps
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.urls import get_script_prefix, include, path

from .app_discovery import discover

SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
RESERVED_SLUGS = {"accounts", "admin", "api", "apps", "events", "fleet", "frontend", "ui"}


class CustomerAppConfig(AppConfig):
    """Base AppConfig of a customer app.

    Subclasses set slug and verbose_name, and default = True, because the
    imported base class is a second AppConfig candidate in the apps module.
    """

    slug: str = ""
    urlconf: str = ""
    theme_primary: str = ""
    theme_base: str = ""
    logo: str = ""

    def ready(self):
        if not SLUG_RE.fullmatch(self.slug) or self.slug in RESERVED_SLUGS:
            raise ImproperlyConfigured(
                f"Customer app {self.name!r} needs a slug like 'pump-monitor'."
            )
        if not self.urlconf:
            self.urlconf = f"{self.name}.urls"

    @property
    def url(self) -> str:
        return f"{get_script_prefix()}apps/{self.slug}/"


def installed() -> list[CustomerAppConfig]:
    found = sorted(
        (config for config in apps.get_app_configs() if isinstance(config, CustomerAppConfig)),
        key=lambda config: config.slug,
    )
    slugs = [config.slug for config in found]
    if len(slugs) != len(set(slugs)):
        raise ImproperlyConfigured(f"Customer app slugs must be unique: {slugs}")
    return found


def by_slug(slug: str) -> CustomerAppConfig | None:
    return next((config for config in installed() if config.slug == slug), None)


def urlpatterns() -> list:
    return [
        path(f"apps/{config.slug}/", include((config.urlconf, config.slug)))
        for config in installed()
    ]


def _config_for_entry(entry: str) -> AppConfig | None:
    for config in apps.get_app_configs():
        if entry in (config.name, f"{type(config).__module__}.{type(config).__qualname__}"):
            return config
    return None


def check_registered_apps(**kwargs) -> list[checks.CheckMessage]:
    """Report entry points whose app does not load as a CustomerAppConfig."""
    return [
        checks.Error(
            f"Customer app {entry!r} does not load a CustomerAppConfig subclass.",
            hint="Set default = True on the CustomerAppConfig subclass in its apps module.",
            id="ui.E001",
        )
        for entry in discover()
        if not isinstance(_config_for_entry(entry), CustomerAppConfig)
    ]

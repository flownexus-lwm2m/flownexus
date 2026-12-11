#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core import audit
from sensordata.models import Site

from ...models import ApiToken


class Command(BaseCommand):
    help = "Create an API token for a site and print it (shown only once)."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="Site name")
        parser.add_argument("--name", required=True, help="What the token is used for")
        parser.add_argument("--scope", choices=ApiToken.Scope.values, default=ApiToken.Scope.READ)
        parser.add_argument("--expires-days", type=int, help="Expire after this many days")

    def handle(self, *args, **options):
        site = Site.objects.filter(name=options["site"]).first()
        if site is None:
            raise CommandError(f"Site {options['site']!r} does not exist.")
        expires_days = options["expires_days"]
        if expires_days is not None and expires_days < 1:
            raise CommandError("--expires-days must be at least 1.")
        token = ApiToken(site=site, name=options["name"], scope=options["scope"])
        if expires_days:
            token.expires_at = timezone.now() + timedelta(days=expires_days)
        raw = token.generate_key()
        token.save()
        audit.api_token_created(token, actor="system:cli")
        self.stdout.write(raw)

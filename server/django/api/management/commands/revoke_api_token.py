#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core import audit

from ...models import ApiToken


class Command(BaseCommand):
    help = "Revoke an API token by its prefix (fnx_ and the next 8 characters)."

    def add_arguments(self, parser):
        parser.add_argument("prefix")

    def handle(self, *args, **options):
        tokens = ApiToken.objects.filter(prefix=options["prefix"], revoked_at__isnull=True)
        if tokens.count() != 1:
            raise CommandError(f"No single active token with prefix {options['prefix']!r}.")
        token = tokens.select_related("site").get()
        token.revoked_at = timezone.now()
        token.save(update_fields=["revoked_at"])
        audit.api_token_revoked(token, actor="system:cli")
        self.stdout.write(f"Revoked {token.prefix}")

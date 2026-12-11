#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from pathlib import Path

import yaml
from django.core.management.base import BaseCommand
from drf_spectacular.generators import SchemaGenerator

from api.schema import public_schema


def internal_schema() -> dict:
    return SchemaGenerator().get_schema(request=None, public=True)


class Command(BaseCommand):
    help = "Generates the OpenAPI schema of the internal ingest API or the public API"

    def add_arguments(self, parser):
        parser.add_argument(
            "-o",
            type=str,
            help="File path where the OpenAPI schema should be saved",
            default="openapi-schema.yaml",
        )
        parser.add_argument(
            "--api",
            choices=("internal", "public"),
            default="internal",
            help="internal: /flownexus/ingest/, public: /api/v1/",
        )

    def handle(self, *args, **options):
        output_path = Path(options["o"])
        output_path.parent.mkdir(parents=True, exist_ok=True)

        schema = public_schema() if options["api"] == "public" else internal_schema()
        with output_path.open("w") as file:
            file.write(yaml.dump(schema, default_flow_style=False))

        self.stdout.write(self.style.SUCCESS(f"Exported OpenAPI schema to {output_path}"))

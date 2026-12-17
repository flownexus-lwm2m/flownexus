#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from sensordata.lwm2m_models import ModelError, load_models, registration_resources
from sensordata.models import ResourceType

FIELDS = ("name", "object_name", "operations", "units")


class Command(BaseCommand):
    help = (
        "Sync ResourceType rows from the built-in OMA object model XML files, the optional "
        "FLOWNEXUS_LWM2M_MODELS_DIR, and the internal registration events object 10240"
    )

    def handle(self, *args, **options):
        try:
            objects = load_models()
        except ModelError as exc:
            raise CommandError(str(exc)) from exc
        resources = [res for obj in objects for res in obj.resources]
        resources += registration_resources()

        created = updated = 0
        with transaction.atomic():
            existing = {
                (rt.object_id, rt.resource_id): rt
                for rt in ResourceType.objects.select_for_update()
            }
            drift = [
                f"{res.object_id}/{res.resource_id}: {rt.data_type} -> {res.data_type}"
                for res in resources
                if (rt := existing.get((res.object_id, res.resource_id)))
                and rt.data_type != res.data_type
            ]
            if drift:
                raise CommandError(
                    "Object models change the data type of existing resource types: "
                    + "; ".join(drift)
                )
            new, changed = [], []
            for res in resources:
                values = {field: getattr(res, field) for field in FIELDS}
                rt = existing.get((res.object_id, res.resource_id))
                if rt is None:
                    new.append(
                        ResourceType(
                            object_id=res.object_id,
                            resource_id=res.resource_id,
                            data_type=res.data_type,
                            **values,
                        )
                    )
                elif any(getattr(rt, field) != value for field, value in values.items()):
                    for field, value in values.items():
                        setattr(rt, field, value)
                    changed.append(rt)
            ResourceType.objects.bulk_create(new)
            ResourceType.objects.bulk_update(changed, FIELDS)
            created, updated = len(new), len(changed)

        self.stdout.write(
            f"Synced {len(objects)} object models: {created} resource types created, "
            f"{updated} updated, {len(resources) - created - updated} unchanged"
        )

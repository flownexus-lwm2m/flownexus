#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import io
import re
from pathlib import Path
from typing import Any, cast

import yaml
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from sensordata import latest, services
from sensordata.actors import Actor
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    Firmware,
    FirmwareUpdate,
    LatestResource,
    Resource,
    ResourceType,
    Site,
    SiteMembership,
)
from sensordata.scenario_config import (
    ScenarioConfigError,
    offset_time,
    parse_lwm2m_path,
    resolve_time,
    validate_scenario_config,
)

User = get_user_model()


class Command(BaseCommand):
    help = "Load a scenario configuration into the database"

    def add_arguments(self, parser):
        parser.add_argument(
            "--config",
            type=str,
            default="default",
            help="Name of the scenario config file (without .yaml extension)",
        )
        parser.add_argument(
            "--config-dir",
            type=str,
            default=None,
            help="Directory containing scenario configs (default: devtools/mock/scenarios)",
        )

    def handle(self, *args, **options):
        config_name = options["config"]
        config = self._load_config(config_name, options["config_dir"])
        self._validate_config(config, config_name)
        with cast(Any, transaction.atomic)():
            self._apply_config(config)

        scenario_name = config.get("scenario_name", config_name)
        self.stdout.write(f"Successfully loaded scenario '{scenario_name}'")

    def _apply_config(self, config):
        now = timezone.now()
        sites_map = self._load_sites(config.get("sites", []))
        users_map = self._load_users(config.get("users", []), sites_map)
        firmware_map = self._load_firmware(config.get("firmware", []), now)
        if config.get("endpoints"):
            self._load_endpoints(config["endpoints"], sites_map, users_map, firmware_map, now)
        else:
            self._assign_devices_to_sites(
                config.get("device_assignments", {}), sites_map, config.get("devices", {})
            )

    def _load_config(self, config_name, config_dir):
        if config_dir is None:
            config_dir = Path(__file__).resolve().parents[5] / "devtools" / "mock" / "scenarios"
        else:
            config_dir = Path(config_dir)

        config_file = config_dir / f"{config_name}.yaml"
        if not config_file.exists():
            raise CommandError(f"Config file not found: {config_file}")

        with config_file.open(encoding="utf-8") as handle:
            return yaml.safe_load(handle) or {}

    def _validate_config(self, config, config_name):
        try:
            validate_scenario_config(config, config_name)
        except ScenarioConfigError as exc:
            raise CommandError(str(exc)) from exc

    def _ensure_resource_types(self):
        if not ResourceType._default_manager.exists():
            call_command("load_initial_resource_types", stdout=io.StringIO())

    def _load_sites(self, sites_config):
        sites_map = {}
        for site_data in sites_config:
            name = site_data.get("name")
            if not name:
                raise CommandError("Each site must define a name")

            site, _ = Site._default_manager.update_or_create(
                name=name,
                defaults={
                    "description": site_data.get("description", ""),
                    "is_active": True,
                },
            )
            sites_map[name] = site
            self.stdout.write(f"  Loaded site: {name}")
        return sites_map

    def _load_users(self, users_config, sites_map):
        users_map = {}
        for user_data in users_config:
            username = user_data.get("username")
            password = user_data.get("password")
            if not username or not password:
                raise CommandError("Each user must define username and password")

            is_superuser = bool(user_data.get("is_superuser", False))
            user, _ = User.objects.update_or_create(
                username=username,
                defaults={
                    "is_superuser": is_superuser,
                    "is_staff": is_superuser,
                },
            )
            user.set_password(password)
            user.save(update_fields=["password", "is_superuser", "is_staff"])
            users_map[username] = user
            self.stdout.write(f"  Loaded user: {username}")

            if is_superuser:
                SiteMembership._default_manager.filter(user=user).delete()
                continue

            desired_site_names = set()
            for membership_data in user_data.get("sites", []):
                site_name = membership_data.get("name")
                if site_name not in sites_map:
                    raise CommandError(f"Unknown site '{site_name}' for user '{username}'")

                desired_site_names.add(site_name)
                role = membership_data.get("role", SiteMembership.Role.VIEWER)
                if role not in SiteMembership.Role.values:
                    raise CommandError(f"Unknown role '{role}' for user '{username}'")
                SiteMembership._default_manager.update_or_create(
                    user=user,
                    site=sites_map[site_name],
                    defaults={
                        "role": role,
                        "fleet_access": bool(membership_data.get("fleet_access", True)),
                    },
                )
                self.stdout.write(f"    Loaded membership: {username} -> {site_name} ({role})")

            SiteMembership._default_manager.filter(user=user).exclude(
                site__name__in=desired_site_names
            ).delete()
        return users_map

    def _load_firmware(self, firmware_config, now):
        firmware_map = {}
        for image_data in firmware_config:
            version = image_data["version"]
            deleted = bool(image_data.get("deleted", False))
            content = image_data.get("content", f"flownexus mock firmware {version}\n").encode(
                "utf-8"
            )

            firmware = Firmware.objects.filter(version=version).first()
            if firmware is None:
                firmware = Firmware(version=version)
            firmware.is_deleted = deleted

            storage = firmware.binary.storage
            old_name = firmware.binary.name if firmware.binary else ""
            if old_name and storage.exists(old_name):
                storage.delete(old_name)
            filename = self._firmware_filename(version)
            firmware.binary.save(filename, ContentFile(content), save=False)
            firmware.save()

            created_at = offset_time(now, image_data, "age_seconds", default=0)
            Firmware.objects.filter(pk=firmware.pk).update(created_at=created_at)
            firmware.refresh_from_db(fields=["created_at"])
            firmware_map[version] = firmware
            self.stdout.write(f"  Loaded firmware: {version}")
        return firmware_map

    @staticmethod
    def _firmware_filename(version):
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", version).strip("._") or "firmware"
        return f"{safe[:80]}.bin"

    def _load_endpoints(self, endpoints_config, sites_map, users_map, firmware_map, now):
        if any(entry.get("resources") or entry.get("operations") for entry in endpoints_config):
            self._ensure_resource_types()

        for endpoint_data in endpoints_config:
            endpoint_name = endpoint_data["endpoint"]
            site_name = endpoint_data.get("site")
            site = sites_map[site_name] if site_name is not None else Site.default()
            if site_name is not None and site is None:
                raise CommandError(f"Unknown site '{site_name}' for endpoint '{endpoint_name}'")

            defaults = {
                "site": site,
                "registered": bool(endpoint_data.get("registered", False)),
                "lifetime": endpoint_data.get("lifetime"),
                "binding_mode": endpoint_data.get("binding_mode", ""),
                "last_registration_event_at": resolve_time(
                    endpoint_data,
                    "last_registration_event_at",
                    "last_registration_age_seconds",
                    label=f"endpoint '{endpoint_name}'",
                    now=now,
                ),
                "last_seen_at": resolve_time(
                    endpoint_data,
                    "last_seen_at",
                    "last_seen_age_seconds",
                    label=f"endpoint '{endpoint_name}'",
                    now=now,
                ),
                "firmware_version": "",
                "firmware_version_key": "",
            }
            endpoint, _ = Endpoint._default_manager.update_or_create(
                endpoint=endpoint_name, defaults=defaults
            )

            FirmwareUpdate._default_manager.filter(endpoint=endpoint).delete()
            EndpointOperation._default_manager.filter(endpoint=endpoint).delete()
            Resource._default_manager.filter(endpoint=endpoint).delete()
            LatestResource._default_manager.filter(endpoint=endpoint).delete()

            self._load_resources(endpoint, endpoint_data.get("resources", []), now)
            self._load_operations(endpoint, endpoint_data.get("operations", []), users_map, now)
            self._load_firmware_updates(
                endpoint,
                endpoint_data.get("firmware_updates", []),
                users_map,
                firmware_map,
                now,
            )
            self.stdout.write(f"  Loaded endpoint: {endpoint_name}")

    def _load_resources(self, endpoint, resources_config, now):
        resources = []
        for resource_data in resources_config:
            path = resource_data["path"]
            object_id, instance_id, resource_id, resource_instance_id = parse_lwm2m_path(
                path, label=f"endpoint '{endpoint.endpoint}' resource {path}"
            )
            resource_type = ResourceType.objects.filter(
                object_id=object_id, resource_id=resource_id
            ).first()
            if resource_type is None:
                raise CommandError(
                    f"Unknown resource type {object_id}/{resource_id} for endpoint "
                    f"'{endpoint.endpoint}'; run load_initial_resource_types first"
                )
            value_field = resource_type.get_value_field()
            if value_field is None:
                raise CommandError(
                    f"Resource /{object_id}/{instance_id}/{resource_id} is executable and "
                    f"cannot store a value"
                )
            try:
                value_kwargs = services.parse_operation_value(resource_type, resource_data["value"])
            except services.InvalidRequest as exc:
                raise CommandError(
                    f"Invalid value for {path} on endpoint '{endpoint.endpoint}': {exc.errors}"
                ) from exc
            timestamp = resolve_time(
                resource_data,
                "timestamp",
                "age_seconds",
                label=f"endpoint '{endpoint.endpoint}' resource {path}",
                now=now,
            )
            resources.append(
                Resource(
                    endpoint=endpoint,
                    resource_type=resource_type,
                    instance_id=instance_id,
                    resource_instance_id=resource_instance_id,
                    timestamp_created=timestamp or now,
                    **value_kwargs,
                )
            )
        if resources:
            Resource.objects.bulk_create(resources)
            latest.record(resources)

    def _load_operations(self, endpoint, operations_config, users_map, now):
        for operation_data in operations_config:
            path = operation_data["path"]
            object_id, instance_id, resource_id, _ = parse_lwm2m_path(
                path, label=f"endpoint '{endpoint.endpoint}' operation {path}", levels=(3,)
            )
            resource_type = ResourceType.objects.filter(
                object_id=object_id, resource_id=resource_id
            ).first()
            if resource_type is None:
                raise CommandError(
                    f"Unknown resource type {object_id}/{resource_id} for endpoint "
                    f"'{endpoint.endpoint}'; run load_initial_resource_types first"
                )

            op_type = operation_data.get("type", operation_data.get("operation_type"))
            executable = resource_type.get_value_field() is None
            if op_type == "execute" and not executable:
                raise CommandError(f"Resource {path} is not executable")
            if op_type != "execute" and executable:
                raise CommandError(f"Resource {path} is executable; use type 'execute'")
            try:
                value_kwargs = services.parse_operation_value(
                    resource_type, operation_data.get("value")
                )
            except services.InvalidRequest as exc:
                raise CommandError(
                    f"Invalid operation value for {path} on endpoint "
                    f"'{endpoint.endpoint}': {exc.errors}"
                ) from exc

            actor_fields = self._actor_fields(
                operation_data.get("actor"), users_map, endpoint.site_id
            )
            created_at = offset_time(now, operation_data, "age_seconds", default=0)
            last_attempt = offset_time(now, operation_data, "last_attempt_age_seconds")
            confirmed_at = offset_time(now, operation_data, "confirmed_age_seconds")
            if operation_data.get("status", "QUEUED") == "CONFIRMED" and confirmed_at is None:
                confirmed_at = created_at
            operation = EndpointOperation.objects.create(
                endpoint=endpoint,
                resource_type=resource_type,
                instance_id=instance_id,
                operation_type=op_type,
                status=operation_data.get("status", "QUEUED"),
                transmit_counter=operation_data.get("transmit_counter", 0),
                **value_kwargs,
                **actor_fields,
            )
            EndpointOperation._default_manager.filter(pk=operation.pk).update(
                timestamp_created=created_at,
                last_attempt=last_attempt,
                timestamp_confirmed=confirmed_at,
            )

    def _load_firmware_updates(self, endpoint, updates_config, users_map, firmware_map, now):
        for update_data in updates_config:
            version = update_data["firmware"]
            firmware = firmware_map.get(version) or Firmware.objects.filter(version=version).first()
            if firmware is None:
                raise CommandError(
                    f"Unknown firmware '{version}' for endpoint '{endpoint.endpoint}'"
                )
            created_by = self._user_for(update_data.get("actor"), users_map)
            cancelled_by = self._user_for(update_data.get("cancelled_by"), users_map)
            created_at = offset_time(now, update_data, "age_seconds", default=0)
            completed_at = offset_time(now, update_data, "completed_age_seconds")
            update = FirmwareUpdate.objects.create(
                endpoint=endpoint,
                firmware=firmware,
                status=update_data.get("status", "PENDING"),
                state=update_data.get("state", 0),
                result=update_data.get("result", 0),
                failure_reason=update_data.get("failure_reason", ""),
                completed_at=completed_at,
                created_by=created_by,
                cancelled_by=cancelled_by,
            )
            FirmwareUpdate._default_manager.filter(pk=update.pk).update(
                timestamp_created=created_at,
                timestamp_updated=completed_at or created_at,
            )

    def _actor_fields(self, username, users_map, site_id):
        user = self._user_for(username, users_map)
        if user is None:
            return {}
        return Actor.for_user(user, site_id).operation_fields()

    @staticmethod
    def _user_for(username, users_map):
        if username is None:
            return None
        user = users_map.get(username)
        if user is None:
            raise CommandError(f"Unknown user '{username}' in scenario data")
        return user

    def _assign_devices_to_sites(self, device_assignments, sites_map, devices_config):
        """Create placeholder endpoints and assign them to sites.

        Creates endpoints for all devices in the scenario, assigning some to sites
        and leaving others in the default site.

        device_assignments format:
            Site Name:
                - 1  # IMEI ID
                - 2
            Another Site:
                - 3
        """
        total_devices = devices_config.get("count", 0)
        if total_devices == 0:
            return

        # Build set of all assigned device IDs
        assigned_device_ids = set()
        if device_assignments:
            for device_ids in device_assignments.values():
                assigned_device_ids.update(device_ids)

        # Create endpoints for assigned devices with their sites
        total_assigned = 0
        if device_assignments:
            for site_name, device_ids in device_assignments.items():
                if site_name not in sites_map:
                    self.stdout.write(
                        f"  Unknown site '{site_name}' in device_assignments, skipping"
                    )
                    continue

                site = sites_map[site_name]
                for device_id in device_ids:
                    endpoint_id = f"urn:imei:{device_id}"
                    endpoint, created = Endpoint.objects.get_or_create(
                        endpoint=endpoint_id, defaults={"site": site, "registered": False}
                    )
                    if not created:
                        endpoint.site = site
                        endpoint.save(update_fields=["site"])
                    total_assigned += 1

                self.stdout.write(f"  Assigned {len(device_ids)} devices to {site_name}")

        default_site = Site.default()
        unassigned_count = 0
        for device_id in range(1, total_devices + 1):
            if device_id not in assigned_device_ids:
                endpoint_id = f"urn:imei:{device_id}"
                Endpoint.objects.get_or_create(
                    endpoint=endpoint_id, defaults={"site": default_site, "registered": False}
                )
                unassigned_count += 1

        self.stdout.write(
            f"  Total: {total_assigned} devices assigned, "
            f"{unassigned_count} in the default site {default_site.name}"
        )

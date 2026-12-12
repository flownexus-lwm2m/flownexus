#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import re

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

BEFORE = [("sensordata", "0004_endpoint_reachability")]
AFTER = [("sensordata", "0005_sitemembership_roles")]


def _migrate(targets):
    executor = MigrationExecutor(connection)
    executor.migrate(targets)
    return executor.loader.project_state(targets).apps


@pytest.mark.django_db(transaction=True)
def test_permission_flags_map_to_roles_with_fleet_access(capsys):
    old_apps = _migrate(BEFORE)
    try:
        User = old_apps.get_model("auth", "User")
        Site = old_apps.get_model("sensordata", "Site")
        Membership = old_apps.get_model("sensordata", "SiteMembership")
        site = Site.objects.create(name="Migration Site")
        legacy = {
            "admin": {"role": "ADMIN", "can_manage_firmware": False},
            "operator": {"role": "USER", "can_perform_operations": True},
            "uploader": {"role": "USER", "can_manage_firmware": True},
            "viewer": {"role": "USER", "can_view_firmware": True, "can_manage_devices": True},
            "no-read": {
                "role": "USER",
                "can_view_overview": False,
                "can_view_data_analysis": False,
            },
        }
        for username, fields in legacy.items():
            user = User.objects.create(username=username)
            Membership.objects.create(user=user, site=site, **fields)

        new_apps = _migrate(AFTER)

        Membership = new_apps.get_model("sensordata", "SiteMembership")
        roles = {
            m.user.username: (m.role, m.fleet_access)
            for m in Membership.objects.select_related("user")
        }
        assert roles == {
            "admin": ("ADMIN", True),
            "operator": ("OPERATOR", True),
            "uploader": ("VIEWER", True),
            "viewer": ("VIEWER", True),
            "no-read": ("VIEWER", True),
        }
        reviewed = set(re.findall(r"review (\S+) in", capsys.readouterr().out))
        assert reviewed == {"admin", "uploader", "no-read"}
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

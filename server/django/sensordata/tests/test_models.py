#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from django.apps import apps as django_apps
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, models, transaction

from sensordata.factories import (
    EndpointFactory,
    EventFactory,
    ResourceFactory,
    ResourceTypeFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    Resource,
    ResourceType,
    Site,
    SiteMembership,
)


@pytest.mark.django_db
class TestModels:
    def test_endpoint_str(self):
        endpoint = EndpointFactory(endpoint="urn:imei:12345")
        assert str(endpoint) == "urn:imei:12345"

    def test_resource_type_str(self):
        rt = ResourceTypeFactory(object_id=3303, resource_id=5700, name="Temp")
        assert str(rt) == "3303/5700 - Temp"

    def test_resource_creation(self):
        resource = ResourceFactory(float_value=25.5)
        assert resource.get_value() == 25.5
        assert resource.timestamp_created is not None

    def test_resource_type_unique_together(self):
        ResourceTypeFactory(object_id=3303, resource_id=5700)
        with pytest.raises(IntegrityError):
            ResourceType.objects.create(
                object_id=3303, resource_id=5700, name="Duplicate", data_type=ResourceType.FLOAT
            )


@pytest.mark.django_db
class TestSiteModel:
    def test_site_creation(self):
        site = SiteFactory(name="Test Site")
        assert str(site) == "Test Site"
        assert site.is_active is True

    def test_site_ordering(self):
        SiteFactory(name="Charlie Site")
        SiteFactory(name="Alpha Site")
        SiteFactory(name="Bravo Site")

        sites = list(Site.objects.all())
        assert sites[0].name == "Alpha Site"
        assert sites[1].name == "Bravo Site"
        assert sites[2].name == "Charlie Site"


@pytest.mark.django_db
class TestSiteMembershipModel:
    def test_site_membership_creation(self):
        user = UserFactory()
        site = SiteFactory()
        membership = SiteMembershipFactory(user=user, site=site, role=SiteMembership.Role.VIEWER)

        assert membership.user == user
        assert membership.site == site
        assert membership.role == SiteMembership.Role.VIEWER
        assert membership.is_admin() is False

    def test_site_membership_admin_role(self):
        user = UserFactory()
        site = SiteFactory()
        membership = SiteMembershipFactory(user=user, site=site, role=SiteMembership.Role.ADMIN)

        assert membership.is_admin() is True

    def test_site_membership_global_admin(self):
        user = UserFactory()
        user.is_superuser = True
        user.save()
        site = SiteFactory()
        membership = SiteMembershipFactory(user=user, site=site)

        assert membership.is_global_admin() is True

    def test_site_membership_unique_together(self):
        user = UserFactory()
        site = SiteFactory()
        SiteMembershipFactory(user=user, site=site)

        with pytest.raises(IntegrityError):
            SiteMembership.objects.create(user=user, site=site, role=SiteMembership.Role.VIEWER)

    def test_default_role_is_viewer_without_fleet_access(self):
        membership = SiteMembership.objects.create(user=UserFactory(), site=SiteFactory())

        assert membership.role == SiteMembership.Role.VIEWER
        assert membership.fleet_access is False

    @pytest.mark.parametrize(
        ("role", "operator", "admin"),
        [("VIEWER", False, False), ("OPERATOR", True, False), ("ADMIN", True, True)],
    )
    def test_roles_include_lower_roles(self, role, operator, admin):
        membership = SiteMembershipFactory(role=role)

        assert membership.has_role(SiteMembership.Role.VIEWER) is True
        assert membership.has_role(SiteMembership.Role.OPERATOR) is operator
        assert membership.has_role(SiteMembership.Role.ADMIN) is admin

    @pytest.mark.parametrize(
        ("role", "operations", "manage_firmware"),
        [("VIEWER", False, False), ("OPERATOR", True, False), ("ADMIN", True, True)],
    )
    def test_legacy_permissions_follow_role(self, role, operations, manage_firmware):
        membership = SiteMembershipFactory(role=role)

        assert membership.can_view_overview is True
        assert membership.can_view_firmware is True
        assert membership.can_view_data_analysis is True
        assert membership.can_perform_operations is operations
        assert membership.can_manage_firmware is manage_firmware

    def test_site_membership_str(self):
        user = UserFactory(username="testuser")
        site = SiteFactory(name="Test Site")
        membership = SiteMembershipFactory(user=user, site=site, role=SiteMembership.Role.ADMIN)

        assert str(membership) == "testuser - Test Site (ADMIN)"


@pytest.mark.django_db
class TestEndpointSiteAssignment:
    def test_endpoint_site_assignment(self):
        site = SiteFactory()
        endpoint = EndpointFactory(site=site)

        assert endpoint.site == site
        assert site.endpoints.count() == 1
        assert site.endpoints.first() == endpoint

    def test_endpoint_joins_default_site(self):
        endpoint = EndpointFactory()

        assert endpoint.site == Site.default()
        assert endpoint.site.is_default
        assert endpoint.site.name == "Default"

    def test_single_active_default_site(self):
        default = Site.default()
        with pytest.raises(IntegrityError), transaction.atomic():
            SiteFactory(is_default=True)
        default.is_active = False
        with pytest.raises(ValidationError):
            default.full_clean()
        with pytest.raises(IntegrityError), transaction.atomic():
            default.save()


@pytest.mark.django_db
class TestTimescaleSchemaAndConstraints:
    def test_endpoint_uses_integer_primary_key_and_unique_name(self):
        endpoint = EndpointFactory(endpoint="urn:imei:pk-check")
        assert isinstance(endpoint.id, int)
        assert endpoint.pk == endpoint.id
        assert endpoint.last_registration_event_at is None
        with pytest.raises(IntegrityError), transaction.atomic():
            Endpoint.objects.create(site=Site.default(), endpoint="urn:imei:pk-check")

    def test_resource_hypertable_exists_in_timescaledb(self):
        from datetime import timedelta

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT hypertable_name, num_dimensions "
                "FROM timescaledb_information.hypertables "
                "WHERE hypertable_name = 'sensordata_resource'"
            )
            row = cursor.fetchone()
            cursor.execute(
                "SELECT column_name, time_interval "
                "FROM timescaledb_information.dimensions "
                "WHERE hypertable_name = 'sensordata_resource'"
            )
            dim = cursor.fetchone()
        assert row == ("sensordata_resource", 1)
        assert dim == ("timestamp_created", timedelta(days=1))

    def test_resource_composite_primary_key_and_no_inbound_fks(self):
        assert isinstance(Resource._meta.pk, models.CompositePrimaryKey)
        assert Resource._meta.pk.field_names == (
            "endpoint",
            "resource_type",
            "instance_id",
            "resource_instance_id",
            "timestamp_created",
        )
        assert Resource not in admin.site._registry
        for model in django_apps.get_app_config("sensordata").get_models():
            for field in model._meta.local_fields:
                if isinstance(field, models.ForeignKey):
                    assert field.related_model is not Resource

    @pytest.mark.parametrize("bad_instance", [-1, 65535])
    def test_resource_instance_id_check_constraint(self, bad_instance):
        ep = EndpointFactory()
        rt = ResourceTypeFactory()
        with pytest.raises(IntegrityError), transaction.atomic():
            Resource.objects.create(
                endpoint=ep,
                resource_type=rt,
                instance_id=bad_instance,
                float_value=1.0,
            )

    @pytest.mark.parametrize("bad_res_inst", [-2, 65535])
    def test_resource_resource_instance_id_check_constraint(self, bad_res_inst):
        ep = EndpointFactory()
        rt = ResourceTypeFactory()
        with pytest.raises(IntegrityError), transaction.atomic():
            Resource.objects.create(
                endpoint=ep,
                resource_type=rt,
                resource_instance_id=bad_res_inst,
                float_value=1.0,
            )

    def test_resource_allows_boundary_instance_ids_and_multi_instance_rows(self):
        ep = EndpointFactory()
        rt = ResourceTypeFactory(
            object_id=3, resource_id=7, name="power_source_v", data_type=ResourceType.INTEGER
        )
        ts = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        r0 = Resource.objects.create(
            endpoint=ep,
            resource_type=rt,
            instance_id=65534,
            resource_instance_id=0,
            int_value=3700,
            timestamp_created=ts,
        )
        r1 = Resource.objects.create(
            endpoint=ep,
            resource_type=rt,
            instance_id=65534,
            resource_instance_id=65534,
            int_value=5000,
            timestamp_created=ts,
        )
        assert r0.pk != r1.pk
        assert (
            Resource.objects.filter(endpoint=ep, resource_type=rt, timestamp_created=ts).count()
            == 2
        )

    def test_resource_at_most_one_value_check_constraint(self):
        ep = EndpointFactory()
        rt = ResourceTypeFactory()
        with pytest.raises(IntegrityError), transaction.atomic():
            Resource.objects.create(
                endpoint=ep,
                resource_type=rt,
                int_value=1,
                float_value=2.0,
            )

    def test_resource_supports_long_text_and_64bit_int_and_nullable_event(self):
        ep = EndpointFactory()
        rt_str = ResourceTypeFactory(
            object_id=3, resource_id=14, name="utc_offset", data_type=ResourceType.STRING
        )
        rt_int = ResourceTypeFactory(
            object_id=10240, resource_id=0, name="ep_registered", data_type=ResourceType.INTEGER
        )
        long_text = "x" * 2048
        big_int = 2**62
        event = EventFactory(endpoint=ep)
        r_str = Resource.objects.create(
            endpoint=ep, resource_type=rt_str, str_value=long_text, event=event
        )
        r_int = Resource.objects.create(
            endpoint=ep, resource_type=rt_int, int_value=big_int, event=None
        )
        assert r_str.str_value == long_text
        assert r_str.event == event
        assert list(event.resources.all()) == [r_str]
        assert r_int.int_value == big_int
        assert r_int.event is None

    def test_resource_timestamp_created_not_null(self):
        assert Resource._meta.get_field("timestamp_created").null is False
        ep = EndpointFactory()
        rt = ResourceTypeFactory()
        with pytest.raises(IntegrityError), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO sensordata_resource "
                    "(endpoint_id, resource_type_id, instance_id, resource_instance_id, "
                    "float_value, timestamp_created) "
                    "VALUES (%s, %s, 0, -1, 1.0, NULL)",
                    [ep.id, rt.id],
                )

    def test_endpoint_operation_constraints_and_value(self):
        ep = EndpointFactory()
        rt = ResourceTypeFactory(
            object_id=3, resource_id=14, name="utc_offset", data_type=ResourceType.STRING
        )
        op = EndpointOperation.objects.create(
            endpoint=ep, resource_type=rt, instance_id=1, str_value="+02:00", operation_type="write"
        )
        assert op.get_value() == "+02:00"
        with pytest.raises(IntegrityError), transaction.atomic():
            EndpointOperation.objects.create(
                endpoint=ep,
                resource_type=rt,
                instance_id=65535,
                str_value="+02:00",
                operation_type="write",
            )
        with pytest.raises(IntegrityError), transaction.atomic():
            EndpointOperation.objects.create(
                endpoint=ep,
                resource_type=rt,
                int_value=1,
                str_value="+02:00",
                operation_type="write",
            )


def test_database_model_diagram_matches_django_models():
    """Ensure doc/source/diagrams/database_model.mgram stays in sync with sensordata models."""
    repo_root = Path(__file__).resolve().parents[4]
    diagram = (repo_root / "doc/source/diagrams/database_model.mgram").read_text(encoding="utf-8")

    id_to_model = {
        m.group(1): m.group(2)
        for m in re.finditer(r"^class\s+(\w+)\b[^:\n]*:\s*(\w+)", diagram, re.MULTILINE)
    }
    diagram_edges = {
        (id_to_model[m.group(1)], id_to_model[m.group(2)])
        for m in re.finditer(
            r"^directed\s+(\w+)(?:\.\w+)?\s*->\s*(\w+)(?:\.\w+)?\b", diagram, re.MULTILINE
        )
    }

    sensordata_models = list(django_apps.get_app_config("sensordata").get_models())
    expected_edges = {
        (model.__name__, field.related_model.__name__)
        for model in sensordata_models
        for field in (*model._meta.local_fields, *model._meta.local_many_to_many)
        if isinstance(field, (models.ForeignKey, models.ManyToManyField))
    }
    expected_models = {model.__name__ for model in sensordata_models} | {
        dst for _, dst in expected_edges
    }

    assert set(id_to_model.values()) == expected_models
    assert diagram_edges == expected_edges

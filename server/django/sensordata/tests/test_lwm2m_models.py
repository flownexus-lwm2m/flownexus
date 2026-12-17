#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import io
from pathlib import Path

import pytest
from django.apps import apps
from django.core.management import CommandError, call_command

from sensordata.lwm2m_models import (
    MODELS_DIR_ENV,
    ModelError,
    builtin_models_dir,
    load_models,
    parse_file,
)
from sensordata.models import ResourceType

OBJECT = """<?xml version="1.0" encoding="utf-8"?>
<LWM2M>
  <Object ObjectType="MODefinition">
    <Name>{name}</Name>
    <ObjectID>{object_id}</ObjectID>
    <ObjectVersion>1.0</ObjectVersion>
    <MultipleInstances>Multiple</MultipleInstances>
    <Mandatory>Optional</Mandatory>
    <Resources>
      <Item ID="0">
        <Name>{resource}</Name>
        <Operations>{operations}</Operations>
        <MultipleInstances>Single</MultipleInstances>
        <Mandatory>Mandatory</Mandatory>
        <Type>{data_type}</Type>
        <Units>{units}</Units>
      </Item>
      <Item ID="1">
        <Name>Trigger</Name>
        <Operations>E</Operations>
        <MultipleInstances>Single</MultipleInstances>
        <Mandatory>Optional</Mandatory>
        <Type></Type>
      </Item>
    </Resources>
  </Object>
</LWM2M>
"""


def model(directory: Path, object_id=33000, filename=None, **fields) -> Path:
    values = {
        "name": "Pump",
        "object_id": object_id,
        "resource": "Flow Rate",
        "operations": "R",
        "data_type": "Float",
        "units": "l/min",
    } | fields
    path = directory / (filename or f"{object_id}.xml")
    path.write_text(OBJECT.format(**values), encoding="utf-8")
    return path


def sync():
    out = io.StringIO()
    call_command("sync_lwm2m_models", stdout=out)
    return out.getvalue()


class TestParse:
    def test_builtin_catalogue(self):
        objects = {obj.object_id: obj for obj in load_models([builtin_models_dir()])}
        assert {0, 1, 2, 3, 4, 5, 6, 7, 19, 20, 3303, 3304}.issubset(objects)
        device = {res.resource_id: res for res in objects[3].resources}
        assert (device[3].name, device[3].data_type, device[3].operations) == (
            "Firmware Version",
            ResourceType.STRING,
            "R",
        )
        assert (device[4].data_type, device[4].operations) == (ResourceType.NONE, "E")
        assert (device[7].units, device[7].multiple) == ("mV", True)
        assert device[22].data_type == ResourceType.OBJLNK
        temperature = {res.resource_id: res for res in objects[3303].resources}
        assert (temperature[5700].name, temperature[5700].object_name) == (
            "Sensor Value",
            "Temperature",
        )
        signal = {res.resource_id: res for res in objects[4].resources}[2]
        assert (signal.data_type, signal.units) == (ResourceType.INTEGER, "dBm")

    def test_custom_object(self, tmp_path):
        obj = parse_file(model(tmp_path))
        assert (obj.object_id, obj.name) == (33000, "Pump")
        flow, trigger = obj.resources
        assert (flow.name, flow.data_type, flow.operations, flow.units) == (
            "Flow Rate",
            ResourceType.FLOAT,
            "R",
            "l/min",
        )
        assert (trigger.data_type, trigger.operations) == (ResourceType.NONE, "E")

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            ({"data_type": "Decimal"}, "type 'Decimal'"),
            ({"operations": "RX"}, "operations 'RX'"),
            ({"object_id": "abc"}, "invalid ObjectID"),
            ({"object_id": 70000}, "out of range"),
        ],
    )
    def test_invalid_object(self, tmp_path, fields, message):
        with pytest.raises(ModelError, match=message):
            parse_file(model(tmp_path, filename="bad.xml", **fields))

    def test_dtd_is_rejected(self, tmp_path):
        path = tmp_path / "x.xml"
        path.write_text('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><LWM2M>&a;</LWM2M>')
        with pytest.raises(ModelError, match="DTD"):
            parse_file(path)

    def test_parse_is_cached_until_the_file_changes(self, tmp_path):
        path = model(tmp_path)
        first = parse_file(path)
        assert parse_file(path) is first
        model(tmp_path, name="Valve with a longer name")
        assert parse_file(path).name == "Valve with a longer name"

    def test_duplicate_object_id(self, tmp_path):
        model(tmp_path, filename="a.xml")
        model(tmp_path, filename="b.xml")
        with pytest.raises(ModelError, match="Object ID 33000 defined by both"):
            load_models([tmp_path])

    def test_reserved_registration_object(self, tmp_path):
        model(tmp_path, object_id=10240)
        with pytest.raises(ModelError, match="reserved"):
            load_models([tmp_path])


@pytest.mark.django_db
class TestSync:
    def test_sync_is_idempotent_and_seeds_registration_events(self):
        assert "resource types created" in sync()
        count = ResourceType.objects.count()
        assert ", 0 updated" in sync() and " 0 resource types created" in sync()
        assert ResourceType.objects.count() == count
        rt = ResourceType.objects.get(object_id=10240, resource_id=1)
        assert (rt.name, rt.data_type, rt.operations) == ("ep_unregistered", "INTEGER", "")
        rt = ResourceType.objects.get(object_id=3, resource_id=4)
        assert (rt.executable, rt.writable) == (True, False)
        rt = ResourceType.objects.get(object_id=3, resource_id=14)
        assert (rt.executable, rt.writable) == (False, True)

    def test_metadata_is_updated(self):
        ResourceType.objects.create(
            object_id=3, resource_id=3, name="firmware_version", data_type="STRING"
        )
        assert "1 updated" in sync()
        rt = ResourceType.objects.get(object_id=3, resource_id=3)
        assert (rt.name, rt.object_name, rt.operations) == ("Firmware Version", "Device", "R")

    def test_data_type_drift_fails_and_changes_nothing(self):
        ResourceType.objects.create(
            object_id=3, resource_id=13, name="current_time", data_type="INTEGER"
        )
        with pytest.raises(CommandError, match=r"3/13: INTEGER -> TIME"):
            sync()
        assert ResourceType.objects.count() == 1
        assert ResourceType.objects.get().name == "current_time"

    def test_custom_models_dir(self, tmp_path, monkeypatch):
        model(tmp_path)
        monkeypatch.setenv(MODELS_DIR_ENV, str(tmp_path))
        sync()
        rt = ResourceType.objects.get(object_id=33000, resource_id=0)
        assert (rt.name, rt.object_name, rt.units, rt.data_type) == (
            "Flow Rate",
            "Pump",
            "l/min",
            "FLOAT",
        )

    def test_empty_custom_models_dir_variable_is_unset(self, monkeypatch):
        monkeypatch.setenv(MODELS_DIR_ENV, " ")
        sync()
        assert ResourceType.objects.filter(object_id=3303).exists()

    def test_missing_custom_models_dir_fails(self, tmp_path, monkeypatch):
        monkeypatch.setenv(MODELS_DIR_ENV, str(tmp_path / "missing"))
        with pytest.raises(CommandError, match="not a readable directory"):
            sync()
        assert not ResourceType.objects.exists()

    def test_custom_object_colliding_with_builtin_fails(self, tmp_path, monkeypatch):
        model(tmp_path, object_id=3303)
        monkeypatch.setenv(MODELS_DIR_ENV, str(tmp_path))
        with pytest.raises(CommandError, match="Object ID 3303 defined by both"):
            sync()

    def test_objlnk_migration_normalizes_old_rows(self):
        from importlib import import_module

        migration = import_module("sensordata.migrations.0014_resourcetype_oma_metadata")
        ResourceType.objects.create(
            object_id=3, resource_id=22, name="ext_dev_info", data_type="objlnk"
        )
        migration.normalize_objlnk(apps, None)
        assert ResourceType.objects.get().data_type == "OBJLNK"
        sync()

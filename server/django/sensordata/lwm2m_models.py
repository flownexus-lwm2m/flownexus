#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""OMA LwM2M object model XML files: the source of ResourceType rows."""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from xml.parsers import expat

from django.conf import settings

from .models import ResourceType

MODELS_DIR_ENV = "FLOWNEXUS_LWM2M_MODELS_DIR"
OPERATIONS = ("", "R", "W", "RW", "E")
XML_TYPES = {
    "String": ResourceType.STRING,
    "Integer": ResourceType.INTEGER,
    "Unsigned Integer": ResourceType.UNSIGNED_INTEGER,
    "Float": ResourceType.FLOAT,
    "Boolean": ResourceType.BOOLEAN,
    "Opaque": ResourceType.OPAQUE,
    "Time": ResourceType.TIME,
    "Objlnk": ResourceType.OBJLNK,
    "Corelnk": ResourceType.CORELINK,
    "": ResourceType.NONE,
}

# Registration lifecycle events, stored as resources; never on the wire, so not in XML.
REGISTRATION_OBJECT_ID = 10240
REGISTRATION_OBJECT_NAME = "Registration Events"
REGISTRATION_RESOURCES = {
    0: "ep_registered",
    1: "ep_unregistered",
    2: "ep_registration_update",
}


class ModelError(Exception):
    """An object model directory or XML file that cannot be used."""


@dataclass(frozen=True)
class ResourceModel:
    object_id: int
    resource_id: int
    name: str
    object_name: str
    data_type: str
    operations: str
    units: str
    multiple: bool


@dataclass(frozen=True)
class ObjectModel:
    object_id: int
    name: str
    version: str
    source: Path
    resources: tuple[ResourceModel, ...]


def builtin_models_dir() -> Path:
    """contract/lwm2m-models of the repository; the image keeps the same relative layout."""
    return Path(settings.BASE_DIR).resolve().parent.parent / "contract" / "lwm2m-models"


def custom_models_dir() -> Path | None:
    raw = os.environ.get(MODELS_DIR_ENV, "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
        raise ModelError(f"{MODELS_DIR_ENV}={raw} is not a readable directory")
    return path


def model_dirs() -> list[Path]:
    builtin = builtin_models_dir()
    if not builtin.is_dir():
        raise ModelError(f"Built-in object model directory {builtin} not found")
    custom = custom_models_dir()
    return [builtin] if custom is None else [builtin, custom]


def _forbid_dtd(*_args):
    raise ModelError("DTD and entity declarations are not allowed")


def _text(element: ET.Element, tag: str, source: Path) -> str:
    child = element.find(tag)
    if child is None:
        raise ModelError(f"{source}: missing <{tag}>")
    return (child.text or "").strip()


def _int(element: ET.Element, tag: str, source: Path, maximum: int) -> int:
    raw = element.get("ID") if tag == "@ID" else _text(element, tag, source)
    try:
        value = int(raw or "")
    except ValueError as exc:
        raise ModelError(f"{source}: invalid {tag} {raw!r}") from exc
    if not 0 <= value <= maximum:
        raise ModelError(f"{source}: {tag} {value} out of range [0, {maximum}]")
    return value


def parse_file(source: Path) -> ObjectModel:
    """Parse one OMA object model XML file (LWM2M.xsd) holding exactly one object."""
    stat = source.stat()
    return _parse_file(source, stat.st_ino, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=512)
def _parse_file(source: Path, _ino: int, _mtime_ns: int, _size: int) -> ObjectModel:
    """Cached by file identity, so unchanged files are parsed once per process."""
    data = source.read_bytes()
    guard = expat.ParserCreate()
    guard.StartDoctypeDeclHandler = _forbid_dtd
    guard.EntityDeclHandler = _forbid_dtd
    try:
        guard.Parse(data, True)
        root = ET.fromstring(data)
    except (expat.ExpatError, ET.ParseError) as exc:
        raise ModelError(f"{source}: {exc}") from exc
    except ModelError as exc:
        raise ModelError(f"{source}: {exc}") from exc
    objects = root.findall("Object")
    if root.tag != "LWM2M" or len(objects) != 1:
        raise ModelError(f"{source}: expected <LWM2M> with exactly one <Object>")
    obj = objects[0]
    object_id = _int(obj, "ObjectID", source, 65535)
    object_name = _text(obj, "Name", source)
    resources = []
    seen = set()
    for item in obj.findall("Resources/Item"):
        resource_id = _int(item, "@ID", source, 65535)
        if resource_id in seen:
            raise ModelError(f"{source}: resource {object_id}/{resource_id} defined twice")
        seen.add(resource_id)
        xml_type = _text(item, "Type", source)
        if xml_type not in XML_TYPES:
            raise ModelError(f"{source}: resource {object_id}/{resource_id} type {xml_type!r}")
        operations = _text(item, "Operations", source).upper()
        if operations not in OPERATIONS:
            raise ModelError(
                f"{source}: resource {object_id}/{resource_id} operations {operations!r}"
            )
        resources.append(
            ResourceModel(
                object_id=object_id,
                resource_id=resource_id,
                name=_text(item, "Name", source),
                object_name=object_name,
                data_type=XML_TYPES[xml_type],
                operations=operations,
                units=(item.findtext("Units") or "").strip(),
                multiple=(item.findtext("MultipleInstances") or "").strip() == "Multiple",
            )
        )
    return ObjectModel(
        object_id=object_id,
        name=object_name,
        version=(obj.findtext("ObjectVersion") or "1.0").strip() or "1.0",
        source=source,
        resources=tuple(resources),
    )


def load_models(dirs: list[Path] | None = None) -> list[ObjectModel]:
    """All objects of the directories, sorted by Object ID; one file per Object ID."""
    by_id: dict[int, ObjectModel] = {}
    for directory in model_dirs() if dirs is None else dirs:
        for source in sorted(directory.glob("*.xml")):
            model = parse_file(source)
            if model.object_id == REGISTRATION_OBJECT_ID:
                raise ModelError(
                    f"{source}: Object ID {REGISTRATION_OBJECT_ID} is reserved for registration "
                    "events"
                )
            if model.object_id in by_id:
                raise ModelError(
                    f"Object ID {model.object_id} defined by both "
                    f"{by_id[model.object_id].source} and {source}"
                )
            by_id[model.object_id] = model
    return [by_id[object_id] for object_id in sorted(by_id)]


def registration_resources() -> list[ResourceModel]:
    return [
        ResourceModel(
            object_id=REGISTRATION_OBJECT_ID,
            resource_id=resource_id,
            name=name,
            object_name=REGISTRATION_OBJECT_NAME,
            data_type=ResourceType.INTEGER,
            operations="",
            units="ms",
            multiple=False,
        )
        for resource_id, name in REGISTRATION_RESOURCES.items()
    ]

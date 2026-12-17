#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import random
from datetime import timedelta

import factory
from django.contrib.auth.models import User
from django.utils import timezone
from factory.django import DjangoModelFactory

from .latest import record
from .models import (
    Endpoint,
    EndpointOperation,
    Event,
    Firmware,
    Resource,
    ResourceType,
    Site,
    SiteMembership,
)


class UserFactory(DjangoModelFactory):
    class Meta:
        model = User
        skip_postgeneration_save = True

    username = factory.Faker("user_name")
    email = factory.Faker("email")

    @factory.post_generation
    def password(self, create, extracted, **kwargs):
        if not create:
            return
        self.set_password(extracted or "password123")
        self.save()


class EndpointFactory(DjangoModelFactory):
    class Meta:
        model = Endpoint

    endpoint = factory.Sequence(lambda n: f"urn:imei:10000000000000{n}")
    registered = True
    site = factory.LazyFunction(Site.default)


class ResourceTypeFactory(DjangoModelFactory):
    class Meta:
        model = ResourceType
        django_get_or_create = ("object_id", "resource_id")

    object_id = 3303
    resource_id = 5700
    name = "Sensor Value"
    object_name = "Temperature"
    data_type = ResourceType.FLOAT
    operations = factory.LazyAttribute(lambda o: "E" if o.data_type == ResourceType.NONE else "RW")


class ResourceFactory(DjangoModelFactory):
    class Meta:
        model = Resource

    endpoint = factory.SubFactory(EndpointFactory)
    resource_type = factory.SubFactory(ResourceTypeFactory)
    instance_id = 0
    resource_instance_id = -1
    int_value = None
    str_value = None
    binary_value = None
    float_value = factory.LazyAttribute(
        lambda o: (
            round(random.uniform(15.0, 30.0), 1)
            if o.int_value is None
            and o.str_value is None
            and o.binary_value is None
            and o.resource_type.data_type == ResourceType.FLOAT
            else None
        )
    )
    timestamp_created = factory.Sequence(
        lambda n: timezone.now() - timedelta(milliseconds=500) + timedelta(microseconds=n)
    )

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        resource = super()._create(model_class, *args, **kwargs)
        record([resource])
        return resource


class EventFactory(DjangoModelFactory):
    class Meta:
        model = Event

    endpoint = factory.SubFactory(EndpointFactory)
    event_type = "DATA_UPDATE"


class EndpointOperationFactory(DjangoModelFactory):
    class Meta:
        model = EndpointOperation

    endpoint = factory.SubFactory(EndpointFactory)
    resource_type = factory.SubFactory(ResourceTypeFactory)
    instance_id = 0
    operation_type = "write"
    status = EndpointOperation.Status.QUEUED


class FirmwareFactory(DjangoModelFactory):
    class Meta:
        model = Firmware

    version = factory.Sequence(lambda n: f"v1.0.{n}")
    binary = factory.django.FileField(filename="firmware.bin", data=b"binary content")


class SiteFactory(DjangoModelFactory):
    class Meta:
        model = Site

    name = factory.Sequence(lambda n: f"Site {n}")
    description = factory.Faker("text", max_nb_chars=200)
    is_active = True


class SiteMembershipFactory(DjangoModelFactory):
    class Meta:
        model = SiteMembership

    user = factory.SubFactory(UserFactory)
    site = factory.SubFactory(SiteFactory)
    role = SiteMembership.Role.VIEWER
    fleet_access = True

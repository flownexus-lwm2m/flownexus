#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet metric registry and the Overview *Fleet metrics* widget (P-021 phase 2)."""

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.urls import reverse

from fleet import metrics
from fleet.metrics import Metric
from sensordata.factories import EndpointFactory, SiteFactory, SiteMembershipFactory
from sensordata.models import Endpoint, LatestResource, ResourceType, SiteMembership
from sensordata.services import Principal

pytestmark = pytest.mark.django_db

OVERVIEW = reverse("fleet:index")


def latest(endpoint, object_id, resource_id, **value):
    rt = ResourceType.objects.get(object_id=object_id, resource_id=resource_id)
    return LatestResource.objects.create(
        endpoint=endpoint,
        resource_type=rt,
        instance_id=0,
        resource_instance_id=-1,
        timestamp_created=endpoint.last_seen_at or "2026-01-01T00:00Z",
        **value,
    )


@pytest.fixture
def fleet(client):
    call_command("load_initial_resource_types")
    site = SiteFactory(name="Depot")
    membership = SiteMembershipFactory(
        role=SiteMembership.Role.VIEWER, site=site, fleet_access=True
    )
    client.force_login(membership.user)
    endpoints = [EndpointFactory(endpoint=f"ep-{i}", site=site) for i in range(5)]
    return site, membership.user, endpoints


def test_registry_includes_builtins_and_customer_app_metrics():
    keys = [metric.key for metric in metrics.registered()]
    assert keys[:2] == ["battery", "signal"]
    assert "sample_models" in keys


def test_registered_sources_are_added_and_keys_stay_unique():
    def source():
        return [Metric("heartbeat_uptime", "Uptime", lambda endpoints: [], unit="s")]

    def duplicate():
        return [Metric("battery", "Again", "/3/0/9")]

    metrics.register_source(source)
    try:
        assert "heartbeat_uptime" in [metric.key for metric in metrics.registered()]
        metrics.register_source(duplicate)
        with pytest.raises(ImproperlyConfigured, match="unique"):
            metrics.registered()
    finally:
        metrics.unregister_source(source)
        metrics.unregister_source(duplicate)


def test_metric_definitions_are_validated():
    with pytest.raises(ImproperlyConfigured):
        Metric("x", "X", "/3/0/9", "histogram")
    with pytest.raises(ImproperlyConfigured):
        Metric("x", "X", "/3/0/9", metrics.DISTRIBUTION)
    with pytest.raises(ImproperlyConfigured):
        Metric("x", "X", "/3/0")
    with pytest.raises(ImproperlyConfigured, match="increasing"):
        Metric("x", "X", "/3/0/9", metrics.DISTRIBUTION, buckets=(80, 20))
    with pytest.raises(ImproperlyConfigured, match="top"):
        Metric("x", "X", "/3/0/1", metrics.TOP_N, top=0)


def test_summaries_of_each_aggregation():
    battery = metrics.summarize(metrics.BUILTIN[0], [10, 35, 35, 90, 120])
    assert battery.count == 5
    assert battery.buckets == [
        ("≤ 20 %", 1),
        ("20–40 %", 2),
        ("40–60 %", 0),
        ("60–80 %", 0),
        ("80–100 %", 1),
        ("> 100 %", 1),
    ]
    assert battery.stats[0][1] == "35 %"
    signal = metrics.summarize(metrics.BUILTIN[1], [-110, -100, -90, -80, -70])
    assert [name for name, _ in signal.stats] == ["p10", "p50", "p90"]
    assert signal.stats[1][1] == "-90 dBm"
    stats = metrics.summarize(Metric("t", "T", "/3/0/9", unit="°C"), [1, 2, 6])
    assert [value for _, value in stats.stats] == ["1 °C", "3 °C", "6 °C"]
    top = metrics.summarize(Metric("m", "M", "/3/0/1", metrics.TOP_N, top=2), ["a", "b", "a"])
    assert top.buckets == [("a", 2), ("b", 1)]


def test_fleet_metrics_reads_latest_values_in_scope(fleet):
    site, user, endpoints = fleet
    for endpoint, level in zip(endpoints, (5, 25, 45, 65, 85), strict=True):
        latest(endpoint, 3, 9, int_value=level)
    latest(endpoints[0], 3, 1, str_value="M1")
    outside = EndpointFactory(endpoint="outside", site=SiteFactory(name="Other"))
    latest(outside, 3, 9, int_value=1)

    summaries = metrics.fleet_metrics(Principal.for_user(user), scope=Endpoint.objects.all())

    by_key = {summary.metric.key: summary for summary in summaries}
    assert set(by_key) == {"battery", "sample_models"}
    assert by_key["battery"].count == 5
    assert [count for _, count in by_key["battery"].buckets] == [1, 1, 1, 1, 1]
    assert by_key["sample_models"].buckets == [("M1", 1)]


def test_metric_capability_limits_endpoints(fleet):
    site, user, endpoints = fleet
    latest(endpoints[0], 3, 9, int_value=50)
    admin_only = Metric("admin_battery", "Admin battery", "/3/0/9", capability=metrics.ADMIN)

    def source():
        return [admin_only]

    metrics.register_source(source)
    try:
        summaries = metrics.fleet_metrics(Principal.for_user(user), scope=Endpoint.objects.all())
    finally:
        metrics.unregister_source(source)
    assert "admin_battery" not in [summary.metric.key for summary in summaries]


def test_callable_source_gets_scoped_endpoints(fleet):
    site, user, endpoints = fleet
    seen = []

    def lengths(scoped):
        seen.extend(scoped.values_list("endpoint", flat=True))
        return [len(name) for name in seen]

    def source():
        return [Metric("name_length", "Name length", lengths)]

    metrics.register_source(source)
    try:
        summaries = metrics.fleet_metrics(
            Principal.for_user(user), scope=Endpoint.objects.filter(endpoint="ep-1")
        )
    finally:
        metrics.unregister_source(source)
    assert seen == ["ep-1"]
    assert [summary.metric.key for summary in summaries] == ["name_length"]


def test_overview_widget_renders_metrics_and_empty_state(client, fleet):
    site, user, endpoints = fleet

    empty = client.get(OVERVIEW).content.decode()
    assert "No metric values yet" in empty

    for endpoint, level in zip(endpoints, (5, 25, 45, 65, 85), strict=True):
        latest(endpoint, 3, 9, int_value=level)
    page = client.get(OVERVIEW).content.decode()

    assert "No metric values yet" not in page
    assert 'data-metric="battery"' in page
    assert "Battery level" in page
    assert "5 endpoints" in page
    assert "≤ 20 %: 1" in page

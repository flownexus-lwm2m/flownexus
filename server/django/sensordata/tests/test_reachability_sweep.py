#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Reachability expiry sweep and the throttled summary topic (P-004 step 3.5)."""

from datetime import timedelta

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from core import events
from sensordata.factories import EndpointFactory, SiteFactory
from sensordata.tasks import REACHABILITY_SWEEP_OVERLAP_SECONDS, publish_reachability_transitions


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(events, "send", lambda topic, ids: calls.append((topic, ids)))
    return calls


@pytest.mark.django_db
def test_reachability_sweep_publishes_expiry_and_sleeping_once(
    sent, django_capture_on_commit_callbacks
):
    now = timezone.now()
    site = SiteFactory()

    expired = EndpointFactory(
        endpoint="expired",
        site=site,
        lifetime=600,
        last_registration_event_at=now - timedelta(seconds=661),
        last_seen_at=now - timedelta(seconds=661),
    )
    sleeping = EndpointFactory(
        endpoint="sleeping",
        site=site,
        binding_mode="UQ",
        lifetime=3600,
        last_registration_event_at=now - timedelta(seconds=200),
        last_seen_at=now - timedelta(seconds=100),
    )
    EndpointFactory(
        endpoint="online",
        site=site,
        lifetime=3600,
        last_registration_event_at=now,
        last_seen_at=now,
    )
    EndpointFactory(endpoint="never", site=site, registered=False)

    with django_capture_on_commit_callbacks(execute=True):
        count = publish_reachability_transitions(now=now)

    assert count == 2
    assert sorted(sent) == sorted(
        [
            (f"site.{site.pk}.endpoints", sorted([expired.pk, sleeping.pk])),
            (f"site.{site.pk}.summary", []),
        ]
    )

    sent.clear()
    past_overlap = timedelta(seconds=30 + REACHABILITY_SWEEP_OVERLAP_SECONDS + 1)
    with django_capture_on_commit_callbacks(execute=True):
        assert publish_reachability_transitions(now=now + past_overlap) == 0
    assert sent == []


@pytest.mark.django_db
def test_reachability_sweep_overlap_catches_scheduler_jitter(
    sent, django_capture_on_commit_callbacks
):
    now = timezone.now()
    site = SiteFactory()
    # Expired 32 s ago: past the 30 s nominal schedule, inside the 5 s jitter overlap.
    jittered = EndpointFactory(
        endpoint="jittered",
        site=site,
        lifetime=600,
        last_registration_event_at=now - timedelta(seconds=692),
        last_seen_at=now - timedelta(seconds=692),
    )

    with django_capture_on_commit_callbacks(execute=True):
        count = publish_reachability_transitions(now=now)

    assert count == 1
    assert sorted(sent) == sorted(
        [
            (f"site.{site.pk}.endpoints", [jittered.pk]),
            (f"site.{site.pk}.summary", []),
        ]
    )


def test_summary_topic_coalesces_trailing_updates(settings):
    settings.EVENTS_SUMMARY_SECONDS = 0.25

    async def run():
        async with events.subscribe(["site.1.summary"]) as subscription:
            events.send("site.1.summary", [])
            assert await subscription.get(1) == [events.Event("site.1.summary", [])]
            events.send("site.1.summary", [])
            assert await subscription.get(0.05) == []
            assert await subscription.get(1) == [events.Event("site.1.summary", [])]

    async_to_sync(run)()

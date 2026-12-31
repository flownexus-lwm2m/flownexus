.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _dev-architecture:

System Architecture
===================

.. meta::
   :description: flownexus system architecture: a stateless Leshan LwM2M server,
      Django backend, Celery task queue, TimescaleDB storage, and fleet UI
      components.

flownexus separates protocol handling from application logic by placing a
stateless Eclipse Leshan LwM2M server in front of a Django backend and Celery
task queue.

.. mgram:: ../diagrams/overview.mgram
   :caption: flownexus runtime component interactions (select marked components for detail diagrams)

Components
----------

Leshan LwM2M Server
...................

The Leshan container runs Leshan 2.0.0-M18 on Jetty 12 and Java 25
(``eclipse-temurin:25-jre``). It manages Lightweight M2M (LwM2M) registrations
and translates between Constrained Application Protocol (CoAP) devices and
Django's internal HTTP interfaces (see :doc:`/reference/leshan_contract`):

- Contains no application-specific logic; all state, persistence, and workflow
  rules live in Django.
- Listens on fixed ports ``5684/udp`` (CoAP over DTLS), ``5683/udp`` (plaintext
  CoAP, only if enabled), and ``8080/tcp`` (command API).
  ``GET /health`` returns HTTP ``200`` when Jetty runs without reading the
  registration store.
- Raises Californium's ``MAX_RESOURCE_BODY_SIZE`` from 8 KB to 20480 bytes
  (20 KB) in ``server/leshan/src/main/java/lwm2m/LeshanSvr.java`` to support
  larger block-wise LwM2M Send payloads (see :ref:`lwm2m-matrix`). Increase this
  constant and rebuild the Leshan image if devices must send larger payloads.

Django Backend and Web Frontend
...............................

The Django container (``python:3.14-slim``) runs both the web server
(``uvicorn`` Asynchronous Server Gateway Interface (ASGI) workers via
``django_start.sh web``) and the Celery worker (``django_start.sh worker``).
Django owns:

- **TimescaleDB database:** PostgreSQL 17 with TimescaleDB
  (``timescale/timescaledb:2.32.3-pg17``). Django connects through ``psycopg`` 3
  using Django's built-in connection pool (``OPTIONS["pool"]``) bounded per
  process (default ``min_size=1``, ``max_size=6``, ``timeout=30`` s via
  ``DJANGO_DB_POOL_*``) so all worker processes stay within PostgreSQL's
  ``max_connections=30`` limit (see :ref:`ref-config-env`). SQLite is not
  supported.
- **Internal REST API:** Ingest endpoints under ``/flownexus/ingest/``
  authenticated by ``X-Flownexus-Token`` and host-local endpoint views
  restricted to Global Admins.
- **Access control and routing:** ``LoginRequiredMiddleware`` protects every
  web view except login, ``/healthz``, ``/favicon.ico``, and the ``DEBUG``
  media view for ``/binaries/``. ``SiteContextMiddleware`` resolves the active
  :term:`Site` per request. The ``sensordata.services`` layer enforces
  capabilities per :term:`Site` and principal, and ``POST`` handlers that
  require Global Admin access check ``request.user.is_superuser``.
- **UI shells:** The ``ui`` app owns ``ui/base.html`` (overridable blocks for
  branding, navigation, site switcher, user menu, and content), the login page,
  ``/`` home routing (``ui:home``), ``ui.js``, and the ``ui`` context
  processor. The fleet UI (``/fleet/``) and customer apps extend this base.
  ``fleet.access.fleet_access_required`` and ``fleet_role_required`` check
  ``fleet_access`` and the role in the current Site. A customer app is a Django
  app that registers under the ``flownexus.apps`` entry point group with a
  ``ui.customer_apps.CustomerAppConfig`` subclass (``slug``, ``verbose_name``,
  optional ``urlconf``, ``theme_css``, and ``logo``). The settings add it to
  ``INSTALLED_APPS``, and core mounts it at ``/apps/<slug>/``.

.. mgram:: ../diagrams/django_architecture.mgram

- **Live update client:** Partials refresh on ``hx-trigger="sse:<topic>,
  ui:resync from:body"``. ``ui.js`` fires ``ui:resync`` on a server
  ``resync`` event and after a stream reconnects. When a stream stays
  disconnected for 7 s (longer than the 5 s server ``retry``, so a normal
  stream rollover shows no indicator), it shows "Reconnecting…" and fires
  ``ui:resync`` every 30 s. After a 4xx / expired-session response or 5 min of
  failures, it stops retrying and shows "Live updates stopped since HH:MM" with
  a Reload button.

.. _dev-valkey:

Celery Worker and Valkey
........................

Because constrained LwM2M endpoints can take several seconds to answer CoAP
requests, Django never sends downlink commands synchronously inside web
requests. Celery runs with ``-P gevent -c 100`` backed by Valkey so many
in-flight HTTP calls to Leshan wait concurrently with low memory overhead.
Because tasks wait up to 10 s for Leshan HTTP responses, tasks release open
database connections back to the pool (``core.db.release_db_connections``,
outside ``transaction.atomic()``) before each Leshan call, and close pools on
``worker_shutdown``.

The worker touches ``/tmp/flownexus-celery-heartbeat`` every 10 s from its
event loop. The container healthcheck (``django_start.sh worker-healthcheck``)
fails when this file is missing or older than 120 s. In the Ansible deployment,
Podman kills the container after three consecutive failures and systemd restarts
it. The check detects a blocked event loop, but not a lost broker connection or
a worker that no longer consumes tasks.

Valkey has two roles:

- **Celery broker and result backend:** ``CELERY_BROKER_URL`` and
  ``CELERY_RESULT_BACKEND``.
- **Live update bus:** Django publishes events over pub/sub
  (``FLOWNEXUS_EVENTS_URL``, default: the broker URL; see
  :ref:`dev-live-updates`).

Valkey keeps no data on disk (``save ""``, ``appendonly no``) and rejects
writes at its 64 MB limit (``noeviction``), so it needs no backup. A restart
loses the queued Celery tasks, but not the operations: they stay in
:term:`EndpointOperation` and are sent at the next
``process_pending_operations`` run (see :ref:`dev-downlink`). Open streams get
a ``resync`` event and the browsers refetch their pages.

.. _dev-downlink:

Downlink Dispatch and Operation Lifecycle
-----------------------------------------

Leshan does not queue commands for sleeping Queue Mode devices. Django stores
every pending Read, Write, or Execute in :term:`EndpointOperation` and triggers
``process_pending_operations`` immediately on commit when an operation is
created, and again whenever Leshan forwards a ``registered`` or ``updated``
event.

.. mgram:: ../diagrams/operation_state_machine.mgram
   :caption: EndpointOperation status transitions driven by Celery tasks and FOTA reconciliation

``send_operation`` atomically claims a ``QUEUED`` row as ``SENDING``, sends the
HTTP request to Leshan's command API, and writes the final status only if the
row is still ``SENDING`` (preserving mid-flight operator cancellations). For
the exact HTTP/CoAP response mapping, retry counts, and timeouts, see
:ref:`ref-command-mapping`. The same dispatch runs ``reconcile_observations``,
which makes Leshan observe the wanted paths (see :ref:`ref-observe-reconcile`).

If a worker crashes mid-request, ``process_pending_operations`` recovers rows
stuck in ``SENDING`` longer than ``STALE_SENDING_SECONDS`` (35 s) using the
same rules: ``AMBIGUOUS`` for execute commands and non-empty Firmware
Over-the-Air (FOTA) ``5/0/1`` writes, ``FAILED`` at 3 attempts, or ``QUEUED``
otherwise.

.. _dev-live-updates:

Live Updates
------------

Pages update through Server-Sent Events (SSE): the browser keeps one stream
open on ``/events/`` and refetches the part of the page that changed. An event
carries only a topic and endpoint IDs, never data.

.. mgram:: ../diagrams/live_updates.mgram
   :caption: Path of a change from ingest to the browser

- **Publish:** Django publishes an event when the transaction of a change
  commits. Topics have the form ``site.<site id>.<kind>``, with the kinds
  ``endpoints``, ``data``, ``operations``, ``firmware``, and ``summary``.
  Users can subscribe only to topics of their sites.
- **Overview:** ``summary`` events are coalesced per site and stream (15 s by
  default) and let the Overview refresh aggregates instead of refetching on
  every data change. A Celery beat sweep publishes ``endpoints`` events for
  online to sleeping/offline transitions that no device report triggers.
- **Fan-out:** Each uvicorn worker keeps one Valkey subscription and sends at
  most one message per topic per second to each open stream (or once per
  ``FLOWNEXUS_EVENTS_SUMMARY_SECONDS`` for ``summary`` topics).
- **No replay:** Valkey keeps no event history. After a Valkey outage, each
  stream gets a ``resync`` event and the browser refetches all data. The
  browser also refetches once after a stream first opens, because events
  published between page render and stream open are lost.
- **Limits:** Each open stream holds one thread in its worker, so a worker
  accepts at most 500 streams and nginx at most 30 per IP address. A stream
  ends after about 10 minutes, and the browser reconnects with a new
  permission check. At 1000 Overview clients on one site, the 15 s summary
  throttle bounds refetches to about 67 page requests per second; other Fleet
  pages receive at most one event per topic per second per stream.

Move ``/events/`` to a separate async endpoint without the Django request
handler only if a worker regularly has more than about 500 open streams.

.. _dev-database:

Database Model
--------------

The ``sensordata`` schema models LwM2M generically so new objects and resources
can be ingested by adding :term:`ResourceType` rows without database migrations
(see :ref:`ref-lwm2m-custom`). All TimescaleDB-specific DDL (extension
creation, hypertable conversion, compression, and continuous aggregates) lives
in Django ``RunSQL`` migrations. TimescaleDB-specific queries (``time_bucket``
bucketing, continuous aggregate reads, and ``LATERAL`` latest-value lookups)
live in ``sensordata/queries.py``; the rest of the application uses standard
Django ORM queries.

.. mgram:: ../diagrams/database_model.mgram
   :caption: Database model of the sensordata Django app

See :doc:`/reference/glossary` for definitions of every model in the diagram.
``server/django/sensordata/tests/test_models.py`` verifies that
``doc/source/diagrams/database_model.mgram`` stays synchronized with the Django
models.

Hypertable and Composite Primary Key
....................................

``Endpoint`` uses an integer ``BigAutoField`` primary key (``id``) with a
unique ``endpoint`` name so foreign keys from telemetry rows store 8 bytes
instead of up to 255 bytes.

``Resource`` is a TimescaleDB hypertable partitioned on ``timestamp_created``
with no surrogate ``id``. Its natural ``CompositePrimaryKey`` is
``(endpoint, resource_type, instance_id, resource_instance_id,
timestamp_created)``:

- **Full LwM2M path:** ``instance_id`` (``0–65534``) identifies the object
  instance, and ``resource_instance_id`` (``-1`` for single resources,
  ``0–65534`` for multi-instance resources) completes the path without storing
  ``NULL`` in a primary key column.
- **Typed value columns:** Values live in ``int_value`` (``BigIntegerField``),
  ``float_value``, ``str_value`` (``TextField``), or ``binary_value`` with a
  ``CheckConstraint`` (``num_nonnulls(...) <= 1``) enforcing at most one
  non-null value per row.
- **Direct event link:** Correlated multi-path or multi-timestamp Sends set
  the nullable ``Resource.event`` foreign key directly to :term:`Event`;
  single-value Sends leave ``event`` null.
- **Idempotent ingest:** Ingest writes rows with
  ``bulk_create(..., ignore_conflicts=True)`` (``ON CONFLICT DO NOTHING``), so
  retried device-timestamped Sends keep the first stored value and drop the
  duplicate.
- **No incoming foreign keys:** Django does not allow foreign keys to a
  ``CompositePrimaryKey`` model or admin registration for one, so no table
  references ``Resource`` and ``Resource`` is excluded from Django admin.
  :term:`EndpointOperation` stores its own target (``endpoint``,
  ``resource_type``, ``instance_id``) and typed value directly because
  downlink commands are control data, not reported device telemetry.

Compression and Continuous Aggregates
.....................................

The ``0003_timescaledb_optimization`` migration configures ``Resource`` as
follows. flownexus sets no retention policy, so ``Resource`` keeps its full
history:

- **Chunk interval:** 7 days.
- **Compression:** ``segmentby`` is ``endpoint_id, resource_type_id,
  instance_id, resource_instance_id``, ``orderby`` is ``timestamp_created
  DESC``, and a policy compresses chunks older than 7 days. Cached Sends that
  reach compressed chunks insert with ``ON CONFLICT DO NOTHING``.
- **Continuous aggregates:** ``sensordata_resource_hourly`` (value count and
  last seen per endpoint and hour, refreshed every 15 minutes) and
  ``sensordata_resource_daily`` (built on the hourly aggregate, refreshed
  hourly). Both aggregate in real time and use ``start_offset => NULL`` so late
  cached Sends refresh regardless of age. The dashboard reads the last 4 hours
  in 5-minute buckets directly from ``Resource``.
- **Latest values:** ``LatestResource`` caches the latest value per endpoint
  and resource path for fast fleet and endpoint detail queries. The default
  ``timestamp_created`` index and ``resource_endpoint_time_idx`` support
  fleet-wide and per-endpoint time queries.

LwM2M-First Registration Lifecycle Modeling
...........................................

Registration lifecycle events (``registered``, ``unregistered``, ``updated``)
are stored in ``Resource`` under internal LwM2M Object ``10240`` (see
:ref:`ref-lwm2m-types`) rather than in a separate table. Keeping lifecycle
events in the same schema as device telemetry follows flownexus's LwM2M-first
modeling philosophy and simplifies dashboard queries, data exports, hypertable
compression, and future public APIs.

To stay O(1) and idempotent on TimescaleDB, ``Endpoint`` caches
``last_registration_event_at``. The ingest code (``sensordata/ingest.py``) locks
the ``Endpoint`` row with ``select_for_update()`` for the stale-event check
instead of scanning ``Resource``, and sets ``Resource.timestamp_created`` to the
event time so primary-key deduplication drops Leshan retries without re-triggering
side effects.

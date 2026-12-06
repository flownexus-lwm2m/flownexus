.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _dev-architecture:

System Architecture
===================

flownexus separates protocol handling from application logic by placing a
stateless Eclipse Leshan LwM2M server in front of a Django backend and Celery
task queue.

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
- Listens on fixed ports ``5683/udp`` (CoAP) and ``8080/tcp`` (command API).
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

- **SQLite database:** Configured in Write-Ahead Logging (WAL) mode with
  ``IMMEDIATE`` transactions.
- **Internal REST API:** Ingest endpoints under ``/flownexus/ingest/``
  authenticated by ``X-Flownexus-Token`` and host-local endpoint views
  restricted to Global Admins.
- **Tabler web frontend and access control:** ``LoginRequiredMiddleware``
  protects every web view except login, ``/healthz``, ``/favicon.ico``, and the
  ``DEBUG`` media view for ``/binaries/``. ``SiteContextMiddleware`` resolves
  the active :term:`Site` per request, ``site_context`` exposes template
  permission flags, and views enforce site permissions with
  ``core.permissions.has_site_permission``. Queries on ``Resource``, ``Event``,
  and ``FirmwareUpdate`` must filter on ``endpoint__site__in=...``, and
  ``POST`` handlers that require Global Admin access must check
  ``request.user.is_superuser`` themselves.

Celery Worker and Redis
.......................

Because constrained LwM2M endpoints can take several seconds to answer CoAP
requests, Django never sends downlink commands synchronously inside web
requests. Celery runs with ``-P gevent -c 100`` backed by Redis so many
in-flight HTTP calls to Leshan wait concurrently with low memory overhead.

.. _dev-downlink:

Downlink Dispatch and Operation Lifecycle
-----------------------------------------

Leshan does not queue commands for sleeping Queue Mode devices. Django stores
every pending Write or Execute in :term:`EndpointOperation` and triggers
``process_pending_operations`` immediately on commit when an operation is
created, and again whenever Leshan forwards a ``registered`` or ``updated``
event.

.. mgram:: ../diagrams/operation_state_machine.mgram
   :caption: EndpointOperation status transitions driven by Celery tasks and FOTA reconciliation

``send_operation`` atomically claims a ``QUEUED`` row as ``SENDING``, sends the
HTTP request to Leshan's command API, and writes the final status only if the
row is still ``SENDING`` (preserving mid-flight operator cancellations). For
the exact HTTP/CoAP response mapping, retry counts, and timeouts, see
:ref:`ref-command-mapping`.

If a worker crashes mid-request, ``process_pending_operations`` recovers rows
stuck in ``SENDING`` longer than ``STALE_SENDING_SECONDS`` (35 s) using the
same rules: ``AMBIGUOUS`` for execute commands and Firmware Over-the-Air (FOTA)
``5/0/1`` writes, ``FAILED`` at 3 attempts, or ``QUEUED`` otherwise.

.. _dev-database:

Database Model
--------------

The ``sensordata`` schema models LwM2M generically so new objects and resources
can be ingested by adding :term:`ResourceType` rows without database migrations
(see :ref:`ref-lwm2m-custom`). Correlated multi-path or multi-timestamp Sends
link individual :term:`Resource` rows into an :term:`Event` via
:term:`EventResource`.

.. mgram:: ../diagrams/database_model.mgram
   :caption: Database model of the sensordata Django app

See :doc:`/reference/glossary` for definitions of every model in the diagram.
``server/django/sensordata/tests/test_models.py`` verifies that
``doc/source/diagrams/database_model.mgram`` stays synchronized with the Django
models.

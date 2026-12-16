.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _admin-observability:

Observability and Logs
======================

.. meta::
   :description: Query flownexus operational and audit logs in VictoriaLogs
      through the localhost-only SSH tunnel and LogsQL proxy, with retention
      caps and the Vector pipeline.

flownexus collects structured operational logs and security audit events from
its infrastructure services into VictoriaLogs, separate from the device
telemetry database. For contributor logging conventions, JSON envelope fields,
and audit event names, see :ref:`dev-logging`.

.. _admin-log-pipeline:

Log Collection Pipeline
-----------------------

Production runs two rootless VictoriaLogs instances, a host Vector service, and
a localhost-only read-only nginx proxy. All flownexus containers
(``timescaledb``, ``django``, ``celery``, ``celery-beat``, ``leshan``, and
``valkey``), the
``flownexus-db-backup`` service, and the 5-minute ``flownexus-host-metrics``
snapshot timer (reporting RAM, swap, disk, database size, active/idle
connections, and chunk counts as structured JSON) write to ``journald``
(containers use ``LogDriver=journald``). Host nginx writes JSON access logs to
``/var/log/nginx/access.json.log`` and plain-text errors to
``/var/log/nginx/error.log``.

.. mgram:: ../diagrams/observability.mgram
   :caption: flownexus log collection, routing, and read-only operator access

Vector reads the eight ``flownexus-*`` user units from ``journald`` (plus systemd
lifecycle events for those units and both VictoriaLogs instances) and tails the
nginx log files. It parses JSON lines into native fields, wraps plain-text
lines from ``timescaledb``, ``valkey``, ``db-backup``, and nginx ``error.log``
with ``service`` attached, sends all events (including ``category == "audit"``)
to ``victorialogs-ops`` so operational traces show a complete timeline, and
mirrors ``category == "audit"`` events to ``victorialogs-audit`` using
disk-buffered HTTP retries.

Retention and Storage Caps
..........................

The Ansible playbook applies fixed defaults without per-customer knobs:

.. list-table:: Fixed Observability Defaults
   :header-rows: 1
   :widths: 26 74

   * - Component
     - Default Behavior and Limits
   * - ``victorialogs-ops``
     - Listens on ``127.0.0.1:9428`` with prefix ``/ops``, 90-day retention,
       2 GiB disk cap, ``-memory.allowedBytes=128MiB``, and systemd
       ``MemoryMax=192M``. VictoriaLogs retains at least the latest 2 days of
       partitions regardless of disk cap, so keep ``LOG_LEVEL=DEBUG`` bursts
       brief. Vector buffers operational logs on disk up to 256 MiB with
       ``when_full: drop_newest``, so new operational logs are dropped if
       ``victorialogs-ops`` stays down long enough to fill the buffer.
   * - ``victorialogs-audit``
     - Listens on ``127.0.0.1:9429`` with prefix ``/audit``, 100-year retention
       with a 4 GiB safety disk cap (protecting the shared host disk from
       unbounded growth), ``-memory.allowedBytes=64MiB``, systemd
       ``MemoryMax=96M``, and dedicated data directory
       ``~flownexus/logs/audit`` for online partition snapshots. Vector buffers
       audit delivery on disk up to 256 MiB with ``when_full: block`` so audit
       events are not silently dropped; if ``victorialogs-audit`` remains down
       long enough to fill that buffer, back-pressure pauses the shared
       ``journald`` source until audit recovers.
   * - ``vector``
     - Runs as a host systemd service with ``MemoryMax=96M``.
   * - ``systemd-journald``
     - Capped at ``256M`` by ``/etc/systemd/journald.conf.d/flownexus.conf``.
   * - Application log levels
     - ``INFO`` for flownexus code (``core``, ``sensordata``, ``api``, ``ui``,
       ``lwm2m``) and ``WARNING`` for third-party libraries (Django internals,
       ``uvicorn.access``, ``urllib3``, Celery chatter, Leshan, Californium).
       Set ``LOG_LEVEL=DEBUG`` for temporary troubleshooting.

.. _admin-log-access:

Operator Log Access
-------------------

No log viewer is exposed on the public dashboard. Both VictoriaLogs instances
bind to ``127.0.0.1`` only, and host nginx serves a localhost-only read-only
proxy on ``127.0.0.1:9430``.

The proxy allows ``GET``, ``HEAD``, and ``POST`` only on ``/ops/select/*`` and
``/audit/select/*`` (with ``proxy_buffering off`` for live ``/tail`` streams),
plus ``GET`` and ``HEAD`` on ``/ops/health`` and ``/audit/health``. Requests to
``/insert/*``, ``/delete/*``, ``/internal/*``, ``/flags``, and all other paths
return HTTP ``403``.

Open an SSH local port forward from a workstation (see :ref:`sec-ssh-hardening`
to disable or harden SSH forwarding):

.. code-block:: console

   local:~$ ssh -N -L 9430:127.0.0.1:9430 flownexus@<DEPLOY_HOST>

Then open the VictoriaLogs web interface (``vmui``) in a browser:

- **Operational logs:** ``http://127.0.0.1:9430/ops/select/vmui/``
- **Audit logs:** ``http://127.0.0.1:9430/audit/select/vmui/``

Or query the LogsQL HTTP API directly:

.. code-block:: console

   local:~$ curl -sS http://127.0.0.1:9430/audit/select/logsql/query \
       -d 'query=device_id:"urn:imei:123456789012345" | sort by (_time) desc | limit 20'

   local:~$ curl -sS http://127.0.0.1:9430/ops/select/logsql/query \
       -d 'query=request_id:"<request_id>"'

To preview VictoriaLogs locally during development without a remote server,
use ``make run-mock`` (see :ref:`quickstart-mock`).

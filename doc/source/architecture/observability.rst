.. _architecture-observability:

Observability and Audit Logging
===============================

FlowNexus collects structured operational logs and security audit events from
its infrastructure services into VictoriaLogs, separate from the device
telemetry database.

Pipeline
--------

The deployment runs two rootless VictoriaLogs instances, a host Vector service,
and a localhost-only read-only nginx proxy. All FlowNexus containers
(``django``, ``celery``, ``leshan``, and ``redis``) write to ``journald`` with
``LogDriver=journald``. Host nginx writes JavaScript Object Notation (JSON)
access logs to ``/var/log/nginx/access.json.log`` and plain-text errors to
``/var/log/nginx/error.log``.

.. mgram:: ../diagrams/observability.mgram
   :caption: FlowNexus log collection, routing, and read-only operator access

Vector reads the four ``flownexus-*`` user units from ``journald`` and tails
the nginx log files. It parses JSON lines into native fields, wraps plain-text
lines from ``redis`` and nginx ``error.log`` with ``service`` attached, sends
all events (including ``category == "audit"``) to ``victorialogs-ops`` so
operational traces show a complete timeline, and mirrors ``category == "audit"``
events to the dedicated ``victorialogs-audit`` store using disk-buffered HTTP
retries.

Fixed Defaults
--------------

The Ansible playbook sets these defaults on the host without per-customer
knobs:

.. list-table::
   :widths: 28 72
   :header-rows: 1

   * - Component
     - Default
   * - ``victorialogs-ops``
     - Listens on ``127.0.0.1:9428`` with prefix ``/ops``, 90-day retention,
       2 GiB disk cap, and 512 MiB memory limit. VictoriaLogs retains at least
       the latest 2 days of partitions regardless of disk cap, so keep
       ``LOG_LEVEL=DEBUG`` bursts brief.
   * - ``victorialogs-audit``
     - Listens on ``127.0.0.1:9429`` with prefix ``/audit``, 100-year retention
       with a 4 GiB safety disk cap (protecting the shared host disk from
       unbounded growth), 256 MiB memory limit, and dedicated data directory
       ``~flownexus/logs/audit`` for online partition snapshots. Vector buffers
       audit delivery on disk up to 256 MiB with ``when_full: block`` so audit
       events are not silently dropped; if ``victorialogs-audit`` remains down
       long enough to fill that buffer, back-pressure also pauses the shared
       ``journald`` source until audit recovers.
   * - ``systemd-journald``
     - Capped at ``256M`` by ``/etc/systemd/journald.conf.d/flownexus.conf``.
   * - Application log levels
     - ``INFO`` for FlowNexus code (``core``, ``sensordata``, ``frontend``,
       ``lwm2m``) and ``WARNING`` for third-party libraries (Django internals,
       ``uvicorn.access``, ``urllib3``, Celery chatter, Leshan, Californium).
       Set ``LOG_LEVEL=DEBUG`` for temporary troubleshooting.

Developer Logging Rules
-----------------------

Log Levels
..........

Use these severity levels consistently across Django, Celery, and Leshan:

.. list-table::
   :widths: 15 35 50
   :header-rows: 1

   * - Level
     - When to use
     - Examples
   * - ``ERROR``
     - Operation failed and requires attention.
     - Unhandled exception, database failure, gateway unreachable after retry,
       Firmware Over-the-Air (FOTA) failure or version mismatch, HTTP 5xx.
   * - ``WARNING``
     - Degraded or rejected condition handled by the system.
     - 504 or ``AMBIGUOUS`` device timeout, stale ``SENDING`` operation
       recovered, rejected API or ingest 4xx, duplicate FOTA start blocked,
       ingest retry scheduled.
   * - ``INFO``
     - Normal state transition (one line per event; never inside tight
       per-reading loops).
     - Device register or deregister, FOTA state change, command queued or
       confirmed, Celery task completion with ``duration_ms``, nginx request
       summary.
   * - ``DEBUG``
     - Opt-in troubleshooting via ``LOG_LEVEL=DEBUG``.
     - High-frequency ingest or polling requests, ``/healthz`` 200 responses,
       Lightweight M2M (LwM2M) Send and registration update traffic.

Security audit events always log at ``INFO`` with ``category: "audit"``.
Severity is orthogonal to category, and audit records cover both succeeded and
failed or denied actions.

JSON Envelope and Correlation IDs
.................................

Django, Celery, and Leshan emit one single-line JSON object per log record to
standard output across development, Continuous Integration (CI), and
production.

Every JSON log record includes these required fields:

- ``ts``: ISO-8601 timestamp (Coordinated Universal Time (UTC) with
  millisecond precision from Django, Celery, and Leshan; second precision with
  host timezone offset from nginx ``$time_iso8601``).
- ``level``: ``DEBUG``, ``INFO``, ``WARNING``, or ``ERROR``.
- ``service``: ``django``, ``celery``, ``leshan``, ``redis``, or ``nginx``.
- ``category``: ``ops`` or ``audit``.
- ``event``: Stable dot-separated ``snake_case`` identifier (for example
  ``fota.started``, ``command.timeout``, or ``auth.login_failed``).
- ``msg``: Human-readable summary message.

Completed HTTP requests, Celery tasks, and Leshan commands also include
``duration_ms``. Include these correlation identifiers whenever they are in
scope:

- ``request_id``: Generated by nginx (``$request_id``), validated against
  ``^[A-Za-z0-9._-]{1,64}$``, and propagated through the ``X-Request-ID``
  header from nginx to Django, across immediate Celery dispatch, and to the
  Leshan command API. For device-initiated Constrained Application Protocol
  (CoAP) traffic, Leshan generates a fresh ``X-Request-ID`` per ingest POST and
  passes it explicitly across asynchronous callbacks without relying on
  thread-local Mapped Diagnostic Context (MDC). Python stores it in
  ``contextvars`` because Celery runs with ``-P gevent``.
- ``device_id``: LwM2M endpoint name.
- ``fota_id``: ``FirmwareUpdate.id``.
- ``operation_id``: ``EndpointOperation.id``.
- ``actor``: ``user:<username>`` or ``system`` (required on all ``audit``
  events).

Healthchecks and Redaction
..........................

Container healthchecks query ``/healthz``, which returns ``200 OK`` with body
``ok`` and skips ``INFO`` request logs.

Never log passwords, session cookies, Cross-Site Request Forgery (CSRF) or API
tokens, ``Authorization`` headers, ``DJANGO_SECRET_KEY``, Transport Layer
Security (TLS) private keys, ``.env`` values, or raw firmware binaries. Log
only ``filename``, ``size_bytes``, and ``sha256`` for firmware uploads. Do not
dump raw ``request.data`` at ``ERROR`` on HTTP 400 validation failures. Both
the Python ``JsonFormatter`` and the Leshan ``JsonLogEncoder`` redact sensitive
keys and credentials as a defense-in-depth safeguard.

Audit Event Scope
.................

FlowNexus emits ``category: "audit"`` events for these domains:

- **FOTA lifecycle:** ``fota.started``, ``fota.start_rejected``,
  ``fota.uri_confirmed``, ``fota.execute_queued``, ``fota.execute_sent``,
  ``fota.execute_confirmed``, ``fota.succeeded``, ``fota.failed``, and
  ``fota.cancelled``.
- **Firmware management:** ``firmware.uploaded`` (version, filename, size, and
  SHA-256), ``firmware.deleted``, and ``firmware.delete_blocked``.
- **Device commands:** ``command.queued``, ``command.confirmed``,
  ``command.rejected``, ``command.ambiguous``, and ``command.failed``.
- **Access and administration:** ``auth.login_succeeded``,
  ``auth.login_failed``, ``auth.logout``, ``auth.permission_denied`` (HTTP
  403), ``auth.password_changed``, ``admin.user_created``,
  ``admin.site_created``, ``access.membership_created``,
  ``access.membership_updated``, ``access.membership_revoked``,
  ``device.site_assigned``, and ``device.site_transferred``.

Operator Access
---------------

No log viewer is exposed on the public dashboard. Both VictoriaLogs instances
bind to ``127.0.0.1`` only, and host nginx serves a localhost-only read-only
proxy on ``127.0.0.1:9430``.

The proxy allows ``GET``, ``HEAD``, and ``POST`` only on ``/ops/select/*`` and
``/audit/select/*`` (with ``proxy_buffering off`` for live ``/tail`` streams),
plus ``GET`` and ``HEAD`` on ``/ops/health`` and ``/audit/health``. Requests to
``/insert/*``, ``/delete/*``, ``/internal/*``, ``/flags``, and all other paths
return HTTP ``403``.

Open a Secure Shell (SSH) local port forward to inspect logs from a
workstation:

.. code-block:: console

   local:~$ ssh -N -L 9430:127.0.0.1:9430 flownexus@<DEPLOY_HOST>

Then open the VictoriaLogs web interface or query the LogsQL HTTP API locally:

- Operational logs UI: ``http://127.0.0.1:9430/ops/select/vmui/``
- Audit logs UI: ``http://127.0.0.1:9430/audit/select/vmui/``

.. code-block:: console

   local:~$ curl -sS http://127.0.0.1:9430/audit/select/logsql/query \
       -d 'query=device_id:"urn:imei:123456789012345" | sort by (_time) desc | limit 20'

   local:~$ curl -sS http://127.0.0.1:9430/ops/select/logsql/query \
       -d 'query=request_id:"<request_id>"'

Local Preview
-------------

``make run-mock`` (and ``make run-mock-multi-site``) starts local
``victorialogs-ops``, ``victorialogs-audit``, and ``vector`` containers
(defined in ``server/compose.observability.yml``) alongside the mock stack.
Open ``http://127.0.0.1:9428/ops/select/vmui/`` and
``http://127.0.0.1:9429/audit/select/vmui/`` to inspect live operational and
audit logs generated by the local dashboard and worker. Pass
``--no-observability`` to ``devtools/mock/run_full_stack.py`` to skip them.

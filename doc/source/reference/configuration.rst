.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-configuration:

flownexus Configuration
=======================

.. meta::
   :description: Canonical flownexus configuration reference: runtime
      environment variables, GitHub Actions settings, Ansible defaults, systemd
      Quadlets, and host paths.

This page is the canonical reference for environment variables, GitHub Actions
variables and secrets, Ansible role defaults, production systemd Quadlet units,
and host file locations.

.. _ref-config-env:

Runtime Environment Variables
-----------------------------

The tables below list runtime environment variables read by Django, Celery,
Leshan, Compose, and the test harnesses.

Django and Celery
.................

.. list-table:: Django and Celery Environment Variables
   :header-rows: 1
   :widths: 28 24 48

   * - Variable
     - Default
     - Purpose
   * - ``DJANGO_DEBUG``
     - ``True``
     - Enables debug mode. Set ``False`` in production (enforces fail-closed
       security checks; see :ref:`sec-boundaries`).
   * - ``DJANGO_SECRET_KEY``
     - Development insecure key
     - Django cryptographic signing key. Must not start with
       ``django-insecure-`` when ``DJANGO_DEBUG=False``.
   * - ``DJANGO_ALLOWED_HOSTS``
     - ``*``
     - Comma-separated allowed host names. Must be explicit without ``*`` when
       ``DJANGO_DEBUG=False``.
   * - ``DJANGO_CSRF_ORIGINS``
     - ``https://flownexus.org,...``
     - Comma-separated Cross-Site Request Forgery (CSRF) trusted origins.
   * - ``FLOWNEXUS_LESHAN_TOKEN``
     - Empty (``dev-leshan-token`` in Compose)
     - Shared secret sent in ``X-Flownexus-Token`` on ingest requests. Required
       when ``DJANGO_DEBUG=False`` and always required by Leshan.
   * - ``POSTGRES_HOST``
     - ``127.0.0.1``
     - PostgreSQL/TimescaleDB host name (``timescaledb`` in Compose,
       ``flownexus-timescaledb`` in Ansible).
   * - ``POSTGRES_PORT``
     - ``5432``
     - PostgreSQL/TimescaleDB TCP port.
   * - ``POSTGRES_DB``
     - ``flownexus``
     - Database name.
   * - ``POSTGRES_USER``
     - ``flownexus``
     - Database role name.
   * - ``POSTGRES_PASSWORD``
     - ``flownexus``
     - Database password. Must not be empty or ``flownexus`` when
       ``DJANGO_DEBUG=False``.
   * - ``DJANGO_DB_POOL_MIN_SIZE``
     - ``1``
     - Minimum connections kept in Django's ``psycopg`` 3 connection pool
       (``OPTIONS["pool"]["min_size"]``) per worker process.
   * - ``DJANGO_DB_POOL_MAX_SIZE``
     - ``6``
     - Maximum pooled connections per worker process
       (``OPTIONS["pool"]["max_size"]``). Set ``0`` to disable pooling.
   * - ``DJANGO_DB_POOL_TIMEOUT``
     - ``30``
     - Seconds to wait for a connection from the pool before raising a timeout.
   * - ``DJANGO_WORKERS``
     - ``2``
     - Number of ``uvicorn`` worker processes started by ``django_start.sh``.
   * - ``DJANGO_LIMIT_CONCURRENCY``
     - ``128``
     - Maximum active non-stream HTTP requests per ASGI worker before returning
       ``503 Service Unavailable``. ``/healthz`` and ``/events/`` are exempt;
       set ``0`` to disable.
   * - ``MEDIA_URL``
     - ``/binaries/``
     - URL path prefix for uploaded firmware binaries.
   * - ``MEDIA_ROOT``
     - ``<BASE_DIR>/media/binaries``
     - Directory storing firmware binaries (``/var/www/flownexus/binaries`` in
       containers).
   * - ``FIRMWARE_BASE_URL``
     - Empty
     - Base URL prepended to ``MEDIA_URL`` for ``5/0/1`` Package URIs. Ansible
       sets ``https://<FLOWNEXUS_FW_HOST>`` unless
       ``FLOWNEXUS_FIRMWARE_RELATIVE_URI=true`` (see :ref:`lwm2m-fota-uri`).
   * - ``FLOWNEXUS_ALLOW_PLAINTEXT_COAP``
     - ``false``
     - Set to Leshan's value. ``true`` shows a warning banner in the fleet UI
       (see :ref:`sec-device-migration`). ``server/compose.yml`` sets ``true``
       for local development; this is not the production default.
   * - ``FLOWNEXUS_FW_REQUIRE_MTLS``
     - ``true``
     - Set to ``false`` when ``flownexus_fw_host`` does not require client
       certificates; the fleet UI then shows a warning banner.
   * - ``LESHAN_URI``
     - ``http://0.0.0.0:8080``
     - Base URL of the Leshan command API.
   * - ``CELERY_BROKER_URL``
     - ``redis://localhost:6379/0``
     - Valkey broker URL for Celery. The URL keeps the ``redis://`` scheme
       because Celery and Kombu select the Redis Serialization Protocol (RESP)
       driver by URL scheme and have no ``valkey://`` scheme.
   * - ``CELERY_RESULT_BACKEND``
     - ``redis://localhost:6379/0``
     - Valkey result backend URL for Celery (``redis://`` scheme, as for
       ``CELERY_BROKER_URL``).
   * - ``FLOWNEXUS_EVENTS_URL``
     - ``CELERY_BROKER_URL``
     - Valkey URL for live update events over pub/sub (see
       :ref:`dev-live-updates`). Set an empty value to keep events in one
       process (tests only).
   * - ``FLOWNEXUS_EVENTS_STREAM_MAX_SECONDS``
     - ``600``
     - Maximum lifetime of a live update stream in seconds. The browser then
       reconnects, which repeats authentication and authorization.
   * - ``FLOWNEXUS_EVENTS_MAX_STREAMS_PER_WORKER``
     - ``500``
     - Maximum number of open live update streams per uvicorn worker. Requests
       above it get ``503``, and the browser falls back to polling.
   * - ``FLOWNEXUS_EVENTS_SUMMARY_SECONDS``
     - ``15``
     - Minimum interval between ``site.<id>.summary`` events. The Overview
       refreshes its aggregates on this topic instead of on every data change.
   * - ``FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS``
     - ``93``
     - Queue Mode awake window in seconds used for reachability (minimum ``1``).
       Set the same value on Leshan so sleeping devices return ``503`` instead
       of timing out.
   * - ``FLOWNEXUS_REACHABILITY_SWEEP_SECONDS``
     - ``30``
     - Interval of the Celery beat reachability sweep. Each sweep checks a
       slightly wider comparison window (interval + 5 s overlap) so minor
       scheduler jitter does not miss online to sleeping/offline transitions.
   * - ``FLOWNEXUS_FLEET_SNAPSHOT_SECONDS``
     - ``900``
     - Interval of the Celery beat fleet snapshot. Each snapshot stores the
       endpoint count per fleet state and per firmware version of every active
       site. The Overview charts *Online rate* and *Firmware versions → Over
       time* read these snapshots; TimescaleDB drops them after 90 days.
   * - ``FLOWNEXUS_FOTA_DEADLINE_SWEEP_SECONDS``
     - ``60``
     - Interval in seconds of the Celery beat FOTA deadline sweep
       (``sweep_fota_deadlines``).
   * - ``FLOWNEXUS_FOTA_TIMEOUT_URI_SENT_SECONDS``
     - ``900``
     - Base inactivity deadline in seconds for ``URI_SENT``. Queue Mode devices
       use at least ``2 × lifetime`` for all five ``FLOWNEXUS_FOTA_TIMEOUT_*``
       deadlines.
   * - ``FLOWNEXUS_FOTA_TIMEOUT_DOWNLOADING_SECONDS``
     - ``3600``
     - Base inactivity deadline in seconds for ``DOWNLOADING``.
   * - ``FLOWNEXUS_FOTA_TIMEOUT_DOWNLOADED_SECONDS``
     - ``3600``
     - Base inactivity deadline in seconds for ``DOWNLOADED``.
   * - ``FLOWNEXUS_FOTA_TIMEOUT_UPDATING_SECONDS``
     - ``3600``
     - Base inactivity deadline in seconds for ``UPDATING``.
   * - ``FLOWNEXUS_FOTA_TIMEOUT_VERIFYING_SECONDS``
     - ``86400``
     - Base inactivity deadline in seconds for ``VERIFYING``.
   * - ``FLOWNEXUS_DEMO_USER``
     - Empty
     - Username of the read-only visitor account. When set, the login page
       offers *Continue as visitor*, which signs in as this user without a
       password. The button and ``POST /accounts/demo-login/`` work only if
       the user is active, neither staff nor superuser, has fleet access to an
       active site, and holds only ``Viewer`` roles; otherwise the endpoint
       returns ``403``. Empty disables the feature (``404``).
   * - ``FLOWNEXUS_DEMO_SESSION_AGE``
     - ``3600``
     - Session lifetime in seconds for visitor logins (minimum ``60``).
   * - ``LOG_LEVEL``
     - ``INFO``
     - Log level for flownexus loggers (``core``, ``sensordata``, ``api``,
       ``ui``, ``lwm2m``). Set ``DEBUG`` briefly for troubleshooting.
   * - ``FLOWNEXUS_LWM2M_MODELS_DIR``
     - Empty
     - Directory of custom OMA object model XML files that
       ``sync_lwm2m_models`` loads in addition to the built-in files (see
       :ref:`dev-custom-lwm2m-objects`). Empty means no custom directory. A
       path that is not a readable directory stops the sync.

Leshan and Development Tooling
..............................

.. list-table:: Leshan and Development Environment Variables
   :header-rows: 1
   :widths: 28 24 48

   * - Variable
     - Default
     - Purpose
   * - ``DATA_SENDER_URI``
     - ``http://0.0.0.0:8000``
     - Django base URL used by Leshan to post ingest requests.
   * - ``INGEST_MAX_CONCURRENCY``
     - ``32``
     - Maximum concurrent in-flight HTTP ingest requests from Leshan to Django
       across all devices. Excess requests wait in a bounded in-memory queue
       (10000 items, prioritizing registrations).
   * - ``INGEST_BATCH_MAX_SIZE``
     - ``50``
     - Maximum number of Sends and notifications, or of registration events, in
       one ingest request, from ``1`` to ``500``. ``1`` disables batching.
   * - ``INGEST_BATCH_FLUSH_MS``
     - ``100``
     - Time in milliseconds that Leshan collects events for a batch that is not
       full, from ``1`` to ``10000``. The time starts with the first event of the
       batch. If ``INGEST_MAX_CONCURRENCY`` requests are in flight at its end, the
       batch continues to grow until it is full or Leshan can send it. An event
       can wait longer than this time, for example for an earlier request of its
       device.
   * - ``FLOWNEXUS_LESHAN_TOKEN``
     - Required (no default)
     - Shared ingest token. Leshan exits at startup if unset or blank.
   * - ``LOG_LEVEL``
     - ``INFO``
     - Log level for the ``lwm2m`` logger in Leshan.
   * - ``FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS``
     - ``93``
     - Queue Mode client awake window in seconds configured on Leshan's
       ``StaticClientAwakeTimeProvider`` (minimum ``1``). Match Django's
       ``FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS``.
   * - ``FLOWNEXUS_PKI_DIR``
     - ``/etc/flownexus/pki``
     - Directory with ``leshan.key``, ``leshan-chain.pem``, and
       ``ca-root.pem`` (see :ref:`sec-device-pki`). Leshan always serves DTLS on
       ``5684/udp`` and exits at startup if a file is missing, the key is not
       ECDSA P-256, or the chain does not validate against the Root CA.
   * - ``FLOWNEXUS_ALLOW_PLAINTEXT_COAP``
     - ``false``
     - ``true`` also serves plaintext CoAP on ``5683/udp`` (see
       :ref:`sec-device-migration`). ``server/compose.yml`` defaults to
       ``true``. Set the same value on Django for the fleet UI warning.
   * - ``FLOWNEXUS_LWM2M_MODELS_DIR``
     - Empty
     - Directory of custom OMA object model XML files that Leshan loads in
       addition to the built-in files. Leshan exits at startup if the path is
       not a readable directory, if two files define the same Object ID, or if a
       file defines the reserved Object ``10240``.
   * - ``FLOWNEXUS_LWM2M_BUILTIN_MODELS_DIR``
     - ``/app/lwm2m-models``
     - Directory of the built-in object model XML files in the Leshan image.
       Override it only to run Leshan outside the image.
   * - ``CONTAINER_RUNTIME``
     - ``podman``
     - Container runtime used by ``Makefile`` targets (for example ``docker``).
   * - ``TIMESCALEDB_DATA_HOST_PATH``
     - ``flownexus-timescaledb-data``
     - Named volume or host path mounted into ``timescaledb`` at
       ``/var/lib/postgresql/data`` by ``server/compose.yml``.
   * - ``FIRMWARE_STORAGE_HOST_PATH``
     - ``flownexus-firmware-data``
     - Named volume or host path mounted at ``/var/www/flownexus/binaries`` by
       ``server/compose.yml``.
   * - ``FLOWNEXUS_PKI_HOST_PATH``
     - ``../devtools/test-pki/server``
     - Host directory mounted at ``/etc/flownexus/pki`` in Leshan by
       ``server/compose.yml``. The default is the test-only PKI.
   * - ``LWM2M_MODELS_HOST_PATH``
     - ``./lwm2m-models``
     - Host directory of custom object models, mounted into Leshan and Django
       at ``/etc/flownexus/lwm2m-models`` by ``server/compose.yml``.
   * - ``FLOWNEXUS_DJANGO_IMAGE``
     - ``localhost/flownexus-django:latest``
     - Image of Django, Celery, and Celery beat in ``server/compose.yml``.
   * - ``DJANGO_BIND``
     - ``127.0.0.1``
     - Host address of the Django port 8000 in ``server/compose.yml``.
   * - ``CUSTOMER_APPS``
     - Empty
     - Customer app directories installed by ``make server-run``,
       ``make run-mock``, and ``make run-mock-multi-site`` (see
       :ref:`customer-apps-local`). For ``make server-run``, sets
       ``FLOWNEXUS_DJANGO_IMAGE`` and ``LWM2M_MODELS_HOST_PATH``.
   * - ``TEST_DB_PORT``
     - ``5439``
     - Localhost TCP port published by ``devtools/test-db`` for the ephemeral
       ``tmpfs``-backed TimescaleDB test container.
   * - ``TEST_DB_CONTAINER``
     - ``flownexus-test-timescaledb``
     - Container name managed by ``devtools/test-db``.
   * - ``TIMESCALEDB_IMAGE``
     - Pinned image in ``server/compose.yml``
     - TimescaleDB image used by ``devtools/test-db``.
   * - ``FLOWNEXUS_LESHAN_IMAGE``
     - ``localhost/flownexus-leshan:latest``
     - Leshan container image used by contract and End-to-End (E2E) suites.
   * - ``FLOWNEXUS_ZEPHYR_BINARY``
     - Built by ``make build-native_sim``
     - Prebuilt ``native_sim`` binary path for ``make test-contract`` and
       ``make test-e2e``.
   * - ``FLOWNEXUS_E2E_ARTIFACT_ROOT``
     - Pytest temporary directory
     - Root directory for retained E2E logs and ``run.json`` artifacts.

.. _ref-config-github:

GitHub Actions Deployment Settings
----------------------------------

Configure these under *Settings → Secrets and variables → Actions*. Variables
must be repository variables because ``.github/workflows/release.yml`` reads
``FLOWNEXUS_DASHBOARD_HOST`` before selecting the ``production`` environment.
Secrets can be repository secrets or ``production`` environment secrets.

.. list-table:: Required GitHub Settings
   :header-rows: 1
   :widths: 30 12 58

   * - Name
     - Kind
     - Purpose
   * - ``FLOWNEXUS_DASHBOARD_HOST``
     - variable
     - Dashboard host name; enables production deployment.
   * - ``FLOWNEXUS_FW_HOST``
     - variable
     - Firmware download host name.
   * - ``SSH_KNOWN_HOSTS``
     - variable
     - SSH host key lines for ``DEPLOY_HOST``.
   * - ``SSH_PRIVATE_KEY``
     - secret
     - Private SSH key of the deploy user.

.. list-table:: Optional GitHub Settings
   :header-rows: 1
   :widths: 32 12 56

   * - Name
     - Kind
     - Purpose
   * - ``FLOWNEXUS_ALLOW_PLAINTEXT_COAP``
     - variable
     - Set to ``true`` to also serve plaintext CoAP on ``5683/udp``
       (``flownexus_allow_plaintext_coap``). Default: ``false``.
   * - ``FLOWNEXUS_FW_REQUIRE_MTLS``
     - variable
     - Set to ``false`` to serve the firmware host without client
       certificates and with the Let's Encrypt certificate
       (``flownexus_fw_require_mtls``). Any other value keeps mTLS.
       Default: ``true``.
   * - ``FLOWNEXUS_PKI_ROOT_CA``
     - variable
     - PEM of the public deployment Root CA certificate (``ca-root.pem``,
       not a key). The release check verifies the mTLS firmware host against
       it; without it, the check skips server verification with a warning.
   * - ``FLOWNEXUS_FIRMWARE_RELATIVE_URI``
     - variable
     - Set to ``true`` to leave ``FIRMWARE_BASE_URL`` empty and send relative
       ``/binaries/...`` Package URIs for legacy firmware. Default: ``false``.
   * - ``FLOWNEXUS_DEMO_USER``
     - variable
     - Username of the read-only visitor account (``FLOWNEXUS_DEMO_USER`` in
       ``django.env``). Empty disables the visitor login. Create the user and
       its ``Viewer`` membership after deployment.
   * - ``FLOWNEXUS_CUSTOMER_APPS``
     - variable
     - JSON list of customer apps for ``flownexus_customer_apps``, for
       example ``[{"repo": "https://github.com/flownexus-lwm2m/waterlevel_monitor.git",
       "ref": "<commit>"}]``. Empty deploys no customer apps.
   * - ``FLOWNEXUS_LANDING_HOST``
     - variable
     - Landing page host name; empty disables the site.
   * - ``FLOWNEXUS_LANDING_ALIASES``
     - variable
     - Optional comma- or space-separated host names (for example
       ``www.example.org``) added to the TLS certificate and 301-redirected to
       ``FLOWNEXUS_LANDING_HOST``. Ignored when ``FLOWNEXUS_LANDING_HOST`` is
       empty.
   * - ``FLOWNEXUS_DOCS_HOST``
     - variable
     - Documentation host name; empty disables the site and skips doc build.
   * - ``DEPLOY_HOST``
     - variable
     - SSH host. Default: ``FLOWNEXUS_DASHBOARD_HOST``.
   * - ``DEPLOY_USER``
     - variable
     - SSH user. Default: ``flownexus``.
   * - ``FLOWNEXUS_TLS_CERT_NAME``
     - variable
     - Let's Encrypt certificate lineage name. Default:
       ``FLOWNEXUS_DASHBOARD_HOST``.
   * - ``LETSENCRYPT_EMAIL``
     - variable
     - Contact email for Let's Encrypt registration.
   * - ``DJANGO_SECRET_KEY``
     - secret
     - Django secret key. If unset, the first deployment generates and persists
       one on the server.

.. _ref-config-ansible:

Ansible Role Defaults and Production Services
---------------------------------------------

``deploy/ansible/roles/flownexus/defaults/main.yml`` defines the lowest-precedence
Ansible variables. The GitHub Actions ``Release`` workflow maps repository
variables onto these keys automatically. The table below lists the primary
overrides for manual inventories.

.. list-table:: Key Ansible Overrides
   :header-rows: 1
   :widths: 36 22 42

   * - Variable
     - Default
     - Purpose
   * - ``flownexus_manage_firewall``
     - ``true``
     - Set ``false`` to keep an existing host firewall configuration.
   * - ``flownexus_manage_ssh_observability``
     - ``true``
     - Set ``false`` to stop managing the scoped SSH forwarding drop-in (see
       :ref:`sec-ssh-hardening`).
   * - ``flownexus_observability_proxy_port``
     - ``9430``
     - Localhost port for the read-only nginx VictoriaLogs proxy.
   * - ``flownexus_swap_size_mb``
     - ``1024``
     - Swapfile size in MiB (``0`` disables swapfile management).
   * - ``flownexus_backup_keep``
     - ``30``
     - Number of ``pg_dump`` backups retained in ``~/backups/``.
   * - ``flownexus_backup_calendar``
     - ``*-*-* 03:00:00``
     - Systemd ``OnCalendar`` schedule for ``flownexus-db-backup.timer``.
   * - ``flownexus_timescaledb_image``
     - Pinned ``2.32.3-pg17`` digest
     - TimescaleDB container image (tag and SHA-256 digest).
   * - ``flownexus_db_name`` / ``_user``
     - ``flownexus``
     - Database and role name written to ``db.env``.
   * - ``flownexus_db_password``
     - Empty (generated)
     - Database password; when empty, the first deployment generates a
       64-character password in ``db.env`` and keeps it across upgrades.
   * - ``flownexus_db_shm_size``
     - ``256m``
     - ``ShmSize`` passed to ``flownexus-timescaledb.container``.
   * - ``flownexus_db_pool_min_size`` / ``_max_size`` / ``_timeout``
     - ``1`` / ``6`` / ``30``
     - Per-process ``DJANGO_DB_POOL_*`` values written to ``django.env``.
   * - ``flownexus_postgres_args``
     - 2 GB host flags (below)
     - PostgreSQL command-line flags passed to ``flownexus-timescaledb``.
   * - ``flownexus_django_workers``
     - ``2``
     - ``DJANGO_WORKERS`` written to ``django.env``.
   * - ``flownexus_demo_user``
     - Empty
     - ``FLOWNEXUS_DEMO_USER`` written to ``django.env``; empty disables the
       visitor login.
   * - ``flownexus_leshan_java_opts``
     - ``-Xms64m -Xmx192m``
     - ``JAVA_TOOL_OPTIONS`` passed to ``flownexus-leshan``.
   * - ``flownexus_leshan_memory_max``
     - ``320M``
     - Systemd ``MemoryMax`` for ``flownexus-leshan``.
   * - ``flownexus_django_memory_max``
     - ``384M``
     - Systemd ``MemoryMax`` for ``flownexus-django``.
   * - ``flownexus_celery_memory_max``
     - ``256M``
     - Systemd ``MemoryMax`` for ``flownexus-celery``.
   * - ``flownexus_celery_beat_memory_max``
     - ``160M``
     - Systemd ``MemoryMax`` for ``flownexus-celery-beat``.
   * - ``flownexus_timescaledb_memory_max``
     - ``512M``
     - Systemd ``MemoryMax`` for ``flownexus-timescaledb``.
   * - ``flownexus_valkey_memory_max``
     - ``128M``
     - Systemd ``MemoryMax`` for ``flownexus-valkey``.
   * - ``flownexus_log_level``
     - ``INFO``
     - ``LOG_LEVEL`` written to ``django.env`` and Leshan.
   * - ``flownexus_queue_mode_awake_seconds``
     - ``93``
     - ``FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS`` written to ``django.env`` and
       Leshan.
   * - ``flownexus_lwm2m_models_host_path``
     - Empty
     - Host directory of custom OMA object model XML files. When set, the
       Django, Celery, and Leshan containers mount it read-only at
       ``flownexus_lwm2m_models_dir`` (``/etc/flownexus/lwm2m-models``) and get
       ``FLOWNEXUS_LWM2M_MODELS_DIR``. The deployment stops if the directory is
       not readable.
   * - ``flownexus_customer_apps``
     - ``[]``
     - Customer apps installed into the Django image, as a list of
       ``{repo, ref, name}``. ``repo`` is a git URL that the host can
       clone, ``ref`` a commit, tag, or branch, and ``name`` (optional,
       default: the repository name) the checkout directory. See
       :ref:`admin-customer-apps`.
   * - ``flownexus_customer_apps_dir``
     - ``~/.local/state/flownexus/apps``
     - Checkouts, Containerfile, and merged LwM2M models of the customer apps.
   * - ``flownexus_pki_dir``
     - ``~/.config/flownexus/pki``
     - Host-local server bundle of the deployment PKI (see
       :ref:`admin-pki-bundle`). The playbook checks it and never writes it.
   * - ``flownexus_allow_plaintext_coap``
     - ``false``
     - ``true`` publishes and opens ``5683/udp`` for plaintext CoAP;
       ``false`` removes the ``ufw`` rule (see :ref:`sec-device-migration`).
   * - ``flownexus_fw_require_mtls``
     - ``true``
     - Firmware host requires a device certificate of the deployment PKI and
       serves ``fw-chain.pem``; certbot then skips the firmware host.
   * - ``flownexus_fw_ssl_certificate`` / ``flownexus_fw_ssl_certificate_key``
     - ``fw-chain.pem`` / ``fw.key`` with mTLS, else Let's Encrypt
     - Override for another firmware host certificate.

Default PostgreSQL Tuning (2 GB Host)
.....................................

Both ``deploy/ansible/roles/flownexus/defaults/main.yml``
(``flownexus_postgres_args``) and ``server/compose.yml`` pass these flags to
TimescaleDB with ``NO_TS_TUNE=1``, ``TIMESCALEDB_TELEMETRY=off``, and
``shm_size=256m`` so the stack fits inside 2 GB RAM (see
:ref:`admin-requirements`):

.. code-block:: text

   shared_buffers=256MB
   effective_cache_size=512MB
   work_mem=4MB
   maintenance_work_mem=64MB
   max_connections=30
   wal_buffers=8MB
   min_wal_size=64MB
   max_wal_size=512MB
   checkpoint_completion_target=0.9
   random_page_cost=1.1
   max_parallel_workers_per_gather=0
   max_parallel_workers=1
   timescaledb.max_background_workers=6
   timescaledb.telemetry_level=off
   log_min_duration_statement=1000

Production Systemd Quadlets and Timers
......................................

The playbook installs eight rootless Podman Quadlets in
``~flownexus/.config/containers/systemd/``, the ``flownexus-db-backup``
systemd user service and timer in ``~flownexus/.config/systemd/user/``, and the
host ``vector`` systemd service:

- ``flownexus-timescaledb``: TimescaleDB (PostgreSQL 17) database on
  ``podman-flownexus-network`` (not published on the host), reading
  ``~flownexus/.config/flownexus/db.env``.
- ``flownexus-valkey``: Valkey Celery broker.
- ``flownexus-leshan``: Lightweight M2M (LwM2M) server, publishes
  ``5684/udp`` (DTLS) and, with ``flownexus_allow_plaintext_coap``,
  ``5683/udp``. It mounts ``flownexus_pki_dir`` read-only and maps the
  host user to the container user (``UserNS=keep-id:uid=10001``).
- ``flownexus-django``: Web application (``web`` command of the Django image),
  mapping the host user to the container user
  (``UserNS=keep-id:uid=10001,gid=10001``) for firmware storage.
- ``flownexus-celery``: Celery worker (``worker`` command of the Django image),
  with the same ``UserNS`` mapping for firmware storage.
- ``flownexus-celery-beat``: Celery beat scheduler (``beat`` command of the
  Django image), running the reachability sweep, fleet snapshots, and FOTA
  deadline sweep.
- ``flownexus-victorialogs-ops``: Operational log store on ``127.0.0.1:9428``
  (90-day retention, 2 GiB cap).
- ``flownexus-victorialogs-audit``: Security audit log store on
  ``127.0.0.1:9429`` (100-year retention, 4 GiB safety cap).
- ``flownexus-db-backup.timer`` / ``.service``: Daily ``pg_dump -Fc`` backup
  running ``~flownexus/.local/bin/flownexus-db-backup daily``.

.. _ref-host-paths:

Production Host File Locations
------------------------------

.. list-table:: Production Host Paths
   :header-rows: 1
   :widths: 32 68

   * - Content
     - Location
   * - TimescaleDB data directory
     - ``~flownexus/data/postgres/pgdata``
   * - Database backups
     - ``~flownexus/backups/`` (``db_<time>_<label>.dump``, mode ``0600``)
   * - Database backup script
     - ``~flownexus/.local/bin/flownexus-db-backup`` (mode ``0700``)
   * - Database backup systemd units
     - ``~flownexus/.config/systemd/user/flownexus-db-backup.{service,timer}``
   * - Operational and audit log stores
     - ``~flownexus/logs/ops/``, ``~flownexus/logs/audit/``
   * - Vector configuration
     - ``/etc/vector/vector.yaml``
   * - nginx JSON access log
     - ``/var/log/nginx/access.json.log``
   * - Firmware binaries
     - ``/var/www/flownexus/binaries/``
   * - Django static assets
     - ``/var/www/flownexus/static/`` (synced from the Django image for nginx)
   * - Optional static sites
     - ``/var/www/flownexus/landing/``, ``/var/www/flownexus/docs/``
   * - Database credentials
     - ``~flownexus/.config/flownexus/db.env`` (mode ``0600``)
   * - Django settings and secret key
     - ``~flownexus/.config/flownexus/django.env``, ``env`` (mode ``0600``)
   * - Shared Leshan ingest token
     - ``~flownexus/.config/flownexus/leshan.env`` (mode ``0600``)
   * - Deployment PKI server bundle
     - ``~flownexus/.config/flownexus/pki/`` (directory mode ``0700``,
       ``*.key`` mode ``0600``)
   * - Systemd Quadlets
     - ``~flownexus/.config/containers/systemd/``
   * - Release record
     - ``~flownexus/.local/state/flownexus/release.json``, ``releases.log``
   * - nginx site configuration
     - ``/etc/nginx/sites-enabled/flownexus.conf``
   * - SSH observability forwarding drop-in
     - ``/etc/ssh/sshd_config.d/99-flownexus-observability.conf``
   * - TLS certificate
     - ``/etc/letsencrypt/live/<FLOWNEXUS_TLS_CERT_NAME>/``

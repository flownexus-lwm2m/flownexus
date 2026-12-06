.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-configuration:

flownexus Configuration
=======================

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
   * - ``FLOWNEXUS_GATEWAY_TOKEN``
     - Empty (``dev-gateway-token`` in Compose)
     - Shared secret sent in ``X-Flownexus-Token`` on ingest requests. Required
       when ``DJANGO_DEBUG=False`` and always required by Leshan.
   * - ``DJANGO_DB_PATH``
     - ``<BASE_DIR>/dev.sqlite3``
     - Path to the SQLite database file (``/data/db.sqlite3`` in containers).
   * - ``DJANGO_WORKERS``
     - ``2``
     - Number of ``uvicorn`` worker processes started by ``django_start.sh``.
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
   * - ``LESHAN_URI``
     - ``http://0.0.0.0:8080``
     - Base URL of the Leshan command API.
   * - ``CELERY_BROKER_URL``
     - ``redis://localhost:6379/0``
     - Redis broker URL for Celery.
   * - ``CELERY_RESULT_BACKEND``
     - ``redis://localhost:6379/0``
     - Redis result backend URL for Celery.
   * - ``LOG_LEVEL``
     - ``INFO``
     - Log level for flownexus loggers (``core``, ``sensordata``, ``frontend``,
       ``lwm2m``). Set ``DEBUG`` briefly for troubleshooting.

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
   * - ``FLOWNEXUS_GATEWAY_TOKEN``
     - Required (no default)
     - Shared ingest token. Leshan exits at startup if unset or blank.
   * - ``LOG_LEVEL``
     - ``INFO``
     - Log level for the ``lwm2m`` logger in Leshan.
   * - ``CONTAINER_RUNTIME``
     - ``podman``
     - Container runtime used by ``Makefile`` targets (for example ``docker``).
   * - ``FLOWNEXUS_LESHAN_IMAGE``
     - ``localhost/flownexus-leshan:latest``
     - Leshan container image used by contract and End-to-End (E2E) suites.
   * - ``FLOWNEXUS_ZEPHYR_BINARY``
     - Built by ``make build-sim``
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
   * - ``FLOWNEXUS_FIRMWARE_RELATIVE_URI``
     - variable
     - Set to ``true`` to leave ``FIRMWARE_BASE_URL`` empty and send relative
       ``/binaries/...`` Package URIs for legacy firmware. Default: ``false``.
   * - ``FLOWNEXUS_LANDING_HOST``
     - variable
     - Landing page host name; empty disables the site.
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
     - Number of pre-migration SQLite backups retained in ``~/backups/``.
   * - ``flownexus_django_workers``
     - ``2``
     - ``DJANGO_WORKERS`` written to ``django.env``.
   * - ``flownexus_log_level``
     - ``INFO``
     - ``LOG_LEVEL`` written to ``django.env`` and Leshan.
   * - ``flownexus_fw_ssl_certificate`` / ``_key``
     - Shared Let's Encrypt files
     - Override to serve the firmware host with a private CA certificate.

Production Systemd Quadlets
...........................

The playbook installs six rootless Podman Quadlets in
``~flownexus/.config/containers/systemd/`` plus the host ``vector`` systemd
service:

- ``flownexus-redis``: Celery broker.
- ``flownexus-leshan``: Lightweight M2M (LwM2M) server, publishes
  ``5683/udp``.
- ``flownexus-django``: Web application (``web`` command of the Django image).
- ``flownexus-celery``: Celery worker (``worker`` command of the Django image).
- ``flownexus-victorialogs-ops``: Operational log store on ``127.0.0.1:9428``
  (90-day retention, 2 GiB cap).
- ``flownexus-victorialogs-audit``: Security audit log store on
  ``127.0.0.1:9429`` (100-year retention, 4 GiB safety cap).

.. _ref-host-paths:

Production Host File Locations
------------------------------

.. list-table:: Production Host Paths
   :header-rows: 1
   :widths: 32 68

   * - Content
     - Location
   * - SQLite database
     - ``~flownexus/data/db.sqlite3``
   * - Database backups
     - ``~flownexus/backups/``
   * - Operational and audit log stores
     - ``~flownexus/logs/ops/``, ``~flownexus/logs/audit/``
   * - Vector configuration
     - ``/etc/vector/vector.yaml``
   * - nginx JSON access log
     - ``/var/log/nginx/access.json.log``
   * - Firmware binaries
     - ``/var/www/flownexus/binaries/``
   * - Optional static sites
     - ``/var/www/flownexus/landing/``, ``/var/www/flownexus/docs/``
   * - Django settings and secret key
     - ``~flownexus/.config/flownexus/django.env``, ``env`` (mode ``0600``)
   * - Shared Leshan ingest token
     - ``~flownexus/.config/flownexus/gateway.env`` (mode ``0600``)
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

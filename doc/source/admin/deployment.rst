.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _admin-deployment:

Production Deployment
=====================

.. meta::
   :description: Deploy flownexus to a single Debian host with Ansible, rootless
      Podman containers, systemd Quadlets, nginx TLS, and Let's Encrypt
      certificates.

GitHub Actions deploys flownexus to a single Debian server with an Ansible
playbook (``deploy/ansible``). The host runs CI-built container images from
GitHub Container Registry (GHCR) as rootless Podman containers managed by
systemd Quadlets, behind nginx with a Let's Encrypt certificate. The server
builds no images and needs no git checkout, except for customer apps (see
:ref:`admin-customer-apps`).

See :ref:`dev-release-flow` for the tag-driven release pipeline and
:ref:`ref-configuration` for all GitHub settings, Ansible defaults, Quadlet
units, and host paths.

.. _admin-routing:

Sites and Traffic Routing
-------------------------

nginx serves up to four HTTPS virtual hosts configured through GitHub
repository variables (see :ref:`ref-config-github`). No host name is fixed, and
the host names need not share a domain.

.. mgram:: ../diagrams/production_routing.mgram
   :caption: Production host traffic routing across nginx sites and Leshan

A typical customer deployment enables only ``FLOWNEXUS_DASHBOARD_HOST`` (reverse
proxy to Django on ``127.0.0.1:8000``) and ``FLOWNEXUS_FW_HOST`` (firmware
downloads from ``/var/www/flownexus/binaries``). Leaving the optional
``FLOWNEXUS_LANDING_HOST`` or ``FLOWNEXUS_DOCS_HOST`` variables empty skips
their nginx server blocks and skips building documentation during release.

Lightweight M2M (LwM2M) Constrained Application Protocol (CoAP) traffic
(``5684/udp`` DTLS, optional plaintext ``5683/udp``) goes directly to the
Leshan container and bypasses nginx.

IoT-Safe Firmware TLS Record Sizing
...................................

The firmware server block (``FLOWNEXUS_FW_HOST``) sets ``ssl_buffer_size 1370``
in nginx to keep TLS records inside a single TCP segment (1500-byte MTU minus
IP, TCP, and TLS overhead).

Constrained cellular modems such as the Nordic nRF9160 enforce a 2048-byte
receive buffer for offloaded TLS records. Servers that use dynamic TLS record
sizing up to 16 KB cause the modem to abort downloads with ``NRF_EMSGSIZE``
(errno 122). HTTP/2 and gzip compression are also disabled on the firmware
virtual host because HTTP/2 framing can push record sizes over modem limits and
firmware binaries are not compressible.

By default (``FLOWNEXUS_FW_REQUIRE_MTLS``), the firmware host serves
``fw-chain.pem`` of the deployment PKI and accepts only clients with a
certificate signed by the deployment Root CA (``ssl_verify_client on``).
Requests without one fail with HTTP ``400``. Let's Encrypt then does not
cover the firmware host, and no DNS name check by certbot applies to it.

See :ref:`lwm2m-fota-uri` for ``FIRMWARE_BASE_URL`` and
``FLOWNEXUS_FIRMWARE_RELATIVE_URI``.

.. _admin-requirements:

Minimum Host Requirements
-------------------------

A single-host deployment targets fewer than 10,000 devices on one Virtual
Private Server (VPS):

- **Minimum host:** 1 CPU, 2 GB RAM, Debian 13.
- **Database memory limits:** ``flownexus-timescaledb`` applies conservative
  PostgreSQL limits (``shared_buffers=256MB``, ``effective_cache_size=512MB``,
  ``work_mem=4MB``, ``maintenance_work_mem=64MB``, ``max_connections=30``,
  ``ShmSize=256m``, ``NO_TS_TUNE=1``; full list in :ref:`ref-config-ansible`)
  plus a 1024 MiB swapfile (``flownexus_swap_size_mb``) so the full stack fits
  within 2 GB RAM.
- **Container memory limits:** Each application Quadlet sets systemd
  ``MemoryMax``, and ``flownexus-leshan`` caps the Java Virtual Machine (JVM)
  heap via ``flownexus_leshan_java_opts`` (default ``-Xms64m -Xmx192m``). These
  defaults keep the stack inside 2 GB RAM without pushing working memory into
  swap.

Scaling and Sizing Hints
........................

Override the Ansible defaults in :ref:`ref-config-ansible` when moving to a
larger host or higher device count:

- **More CPU cores or dashboard concurrency:** Increase
  ``flownexus_django_workers`` (roughly 1–2 workers per CPU core) and raise
  ``flownexus_django_memory_max`` proportionally (~150 MiB per worker).
- **More connected LwM2M devices:** Increase ``flownexus_leshan_java_opts``
  (for example ``-Xms128m -Xmx512m``) and ``flownexus_leshan_memory_max``
  (leave ~128 MiB above ``-Xmx`` for JVM metaspace and native buffers).
- **Higher ingest or query volume:** Scale ``shared_buffers`` (~25% of host
  RAM), ``effective_cache_size`` (~50% of host RAM), ``flownexus_db_shm_size``,
  and ``flownexus_timescaledb_memory_max`` together. Keep ``max_connections``
  above ``(flownexus_django_workers + 2) * flownexus_db_pool_max_size`` plus
  headroom for background jobs and backups.
- **Larger fleets:** Plan for at least 4 GB RAM once larger fleets or device
  observability logs and metrics are enabled.

.. _admin-server-setup:

Initial Server Setup
--------------------

The playbook installs host packages, ``ufw`` firewall rules, directories,
nginx, Vector, and the Let's Encrypt certificate. A new server requires five
manual steps:

1. Install Debian 13 and create DNS A records (and AAAA records, if the host
   uses IPv6) for every enabled host. Certificate issuance fails if any host or
   existing AAAA record still points elsewhere, because Let's Encrypt prefers
   IPv6 when an AAAA record exists.
2. Create the deploy user and grant passwordless ``sudo`` for Ansible host
   tasks:

   .. code-block:: console

      vserver:~$ sudo useradd -m -s /bin/bash flownexus
      vserver:~$ echo 'flownexus ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/flownexus
      vserver:~$ sudo chmod 440 /etc/sudoers.d/flownexus && sudo visudo -cf /etc/sudoers.d/flownexus

3. Generate a passphrase-less SSH key pair for GitHub Actions, install the
   public key in ``~flownexus/.ssh/authorized_keys`` (owned by
   ``flownexus:flownexus``, mode ``0600``, directory ``0700``), and store the
   private key in the ``SSH_PRIVATE_KEY`` GitHub secret:

   .. code-block:: console

      local:~$ ssh-keygen -t ed25519 -C github-actions-deploy -f flownexus_deploy

   Capture ``SSH_KNOWN_HOSTS`` from a trusted connection:

   .. code-block:: console

      local:~$ ssh-keyscan -t ed25519 <DEPLOY_HOST>

   After verifying key-based login as ``flownexus``, disable SSH password
   authentication and root login manually (see :ref:`sec-ssh-hardening`).
4. Upload the server bundle of the deployment PKI (see :ref:`admin-pki-bundle`).
5. Configure the GitHub variables and secrets (:ref:`ref-config-github`), then
   cut a release (:ref:`dev-release-flow`) or run the ``Release`` workflow
   manually with a published ``tag``.

The playbook configures ``ufw`` and starts all services (see
:ref:`sec-boundaries` for firewall ports and :ref:`ref-config-ansible` to keep
an existing firewall). Migrations run in a one-off ``migrate`` container before
services restart. The playbook stops Leshan before Django and starts it after
Django is healthy, because Leshan acknowledges data before Django stores it.
Devices without an acknowledgement send their data again after the deployment.

After the first deployment, complete the first-boot checklist in
:ref:`sec-secrets` (change the default ``admin`` password immediately) and
verify that ``https://<FLOWNEXUS_DASHBOARD_HOST>/`` serves no debug pages.

.. _admin-pki-bundle:

Deployment PKI Server Bundle
............................

Leshan and the firmware host need the server bundle of the deployment PKI (see
:ref:`sec-device-pki`). Create the CA and the server certificates offline, on
the provisioning station, and copy only the bundle to the host:

.. code-block:: console

   local:~$ uv run devtools/pki.py init-ca --dir ~/flownexus-pki/ca --name <deployment>
   local:~$ uv run devtools/pki.py issue-server --dir ~/flownexus-pki/ca --role leshan --host <FLOWNEXUS_DASHBOARD_HOST>
   local:~$ uv run devtools/pki.py issue-server --dir ~/flownexus-pki/ca --role fw --host <FLOWNEXUS_FW_HOST>
   local:~$ uv run devtools/pki.py export-server-bundle --dir ~/flownexus-pki/ca --out bundle
   local:~$ ssh flownexus@<DEPLOY_HOST> 'install -d -m 700 ~/.config/flownexus/pki'
   local:~$ scp bundle/* flownexus@<DEPLOY_HOST>:.config/flownexus/pki/
   local:~$ ssh flownexus@<DEPLOY_HOST> 'chmod 600 ~/.config/flownexus/pki/*.key'

The bundle holds ``ca-root.pem``, ``ca-intermediate.pem``, ``leshan.key``,
``leshan-chain.pem``, ``fw.key``, and ``fw-chain.pem``. The playbook stops with
an error if a file is missing or not owned by ``flownexus``, if a key or the
directory is not private, if a key does not match its certificate, if a chain
does not verify against ``ca-root.pem``, or if the directory contains a CA
private key. It never generates, copies, or deletes these files, so they persist
across deployments. Restart ``flownexus-leshan`` and reload nginx after
replacing a certificate.

The playbook also reissues the Let's Encrypt certificate if a configured host is
missing, or to remove a firmware host that requires client certificates. Host
names added by hand stay on the certificate, so their DNS records must still
point to this server.

Leshan publishes the LwM2M ports on IPv4 only; devices must reach the LwM2M
host over IPv4.

**Upgrading an existing deployment:** releases with DTLS disable plaintext CoAP
and require client certificates on the firmware host by default. Upload the
server bundle before the first such release. Until every device registers over
DTLS with a deployment certificate, set ``FLOWNEXUS_ALLOW_PLAINTEXT_COAP=true``
and ``FLOWNEXUS_FW_REQUIRE_MTLS=false`` (see :ref:`sec-device-migration`),
then remove both variables.

.. _admin-manual-deploy:

Manual Deployment and Validation
--------------------------------

``make deploy`` runs the Ansible playbook from a workstation. Copy
``deploy/ansible/inventory.example.yml`` to ``deploy/ansible/inventory.yml``
(ignored by git), set the host names and image prefix, and run:

.. code-block:: console

   host:~/workspace/flownexus$ make deploy IMAGE_TAG=v0.2.0

Pass ``--check --diff --tags host,nginx`` to ``ansible-playbook`` to preview
host and nginx changes without applying them. The ``stack`` tag cannot run in
check mode because it requires the pulled images.

The playbook updates nginx atomically: it renders ``flownexus.conf``, runs
``nginx -t``, and reloads nginx only when the test passes. On failure, it
restores the previous configuration and stops deployment.

Validate the playbook and rendered nginx, Vector, and TimescaleDB stack
configurations locally in containers with ``make deploy-test`` (see
:ref:`dev-testing`).

.. _admin-customer-apps:

Customer Apps
-------------

``flownexus_customer_apps`` (GitHub variable ``FLOWNEXUS_CUSTOMER_APPS``)
adds :ref:`customer apps <customer-apps>` to a deployment without a separate
image pipeline:

.. code-block:: yaml

   flownexus_customer_apps:
     - repo: https://github.com/flownexus-lwm2m/waterlevel_monitor.git
       ref: <commit or tag>

For each release, the ``stack`` role does these steps on the host:

#. Clone each repository at ``ref`` into ``flownexus_customer_apps_dir``.
#. Build ``localhost/flownexus-django-apps:<hash>`` from the pinned
   ``flownexus-django`` digest with ``podman build``. The build installs
   the apps with the packages of the base image as constraints and runs
   ``collectstatic``. The tag is a hash of the Containerfile, the base image
   and the app commits, so a release without changes reuses the image.
#. Run ``flownexus-django``, ``flownexus-celery``, and
   ``flownexus-celery-beat`` from this image. Migrations and the static file
   sync use it too.
#. Copy the XML files from the ``lwm2m-models/`` directory of each app, and
   from ``flownexus_lwm2m_models_host_path``, into one directory. Leshan and
   Django mount it at ``flownexus_lwm2m_models_dir``. A file name in more
   than one source stops the deployment.

The Containerfile and the merge script are in
``deploy/ansible/roles/stack/files``. ``make server-run CUSTOMER_APPS=...``
uses them for a local stack (see :ref:`customer-apps-local`).

The role deletes the checkout of an app that is no longer in the list, while
its database tables stay in TimescaleDB until you drop them manually. The
image prune at the end of each release removes unused app images after 14
days.

To deploy a customer app update without cutting a new flownexus release,
update ``FLOWNEXUS_CUSTOMER_APPS`` and trigger the ``Release`` workflow
manually (``workflow_dispatch``) with the active release ``tag``. The workflow
reuses the published core images and rebuilds only the customer app image on
the host.

Pin ``ref`` to a commit or tag: a branch moves, so two deployments of the
same release can install different code. The host needs network access to the
git repositories and to the package index during the build. To deploy a
private repository, give the host user read access, for example with a deploy
key.

.. _admin-rollback:

Rollback, Backups, and Troubleshooting
--------------------------------------

To roll back or retry a failed deployment, trigger ``.github/workflows/release.yml``
manually (``workflow_dispatch``) with ``tag`` set to a previously published
Semantic Versioning (SemVer) tag (for example ``v0.2.0``) whose images remain
in GHCR. The workflow skips ``ci`` and ``publish`` and deploys those images
directly.

The playbook does not reverse database migrations. If an older release cannot
read the migrated schema, restore the pre-migration backup. If a backup or
migration fails mid-deploy, the playbook stops with Leshan, Django, and Celery
stopped while quadlets already reference the new images; roll back to the
previous tag and restore the backup if the migration altered the database.

Backups and Restore
...................

Ansible installs ``~flownexus/.local/bin/flownexus-db-backup``, which runs
``pg_dump -Fc`` inside ``flownexus-timescaledb`` and writes mode ``0600``
custom-format dumps to ``~flownexus/backups/db_<time>_<label>.dump``. The
script retains the newest 30 dumps (``flownexus_backup_keep``) and runs in two
ways:

- **Pre-migration:** Before each deployment runs Django migrations (when
  ``public`` tables already exist), with the release tag as ``<label>``.
- **Daily timer:** ``flownexus-db-backup.timer`` runs
  ``flownexus-db-backup.service`` daily (``flownexus_backup_calendar``, default
  ``*-*-* 03:00:00`` with a 15-minute randomized delay) with ``daily`` as
  ``<label>``.

To restore a custom-format dump on the server:

.. code-block:: console

   vserver:~$ systemctl --user stop flownexus-leshan flownexus-celery flownexus-celery-beat flownexus-django
   vserver:~$ podman exec flownexus-timescaledb sh -c \
       'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d postgres -v ON_ERROR_STOP=1 \
       -c "DROP DATABASE IF EXISTS \"$POSTGRES_DB\";" \
       -c "CREATE DATABASE \"$POSTGRES_DB\" OWNER \"$POSTGRES_USER\";"'
   vserver:~$ podman exec flownexus-timescaledb sh -c \
       'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 \
       -c "CREATE EXTENSION IF NOT EXISTS timescaledb;" \
       -c "SELECT timescaledb_pre_restore();"'
   vserver:~$ podman exec -i flownexus-timescaledb sh -c \
       'PGPASSWORD="$POSTGRES_PASSWORD" pg_restore -Fc -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
       < ~/backups/db_<time>_<tag>.dump
   vserver:~$ podman exec flownexus-timescaledb sh -c \
       'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 \
       -c "SELECT timescaledb_post_restore();"'
   vserver:~$ systemctl --user start flownexus-django flownexus-leshan flownexus-celery flownexus-celery-beat

.. _admin-sqlite-migration:

Migrating from SQLite
.....................

``devtools/migrate_sqlite_to_postgres.py`` imports a pre-TimescaleDB flownexus
SQLite database into a migrated TimescaleDB database. Run Django migrations on
the target first. Stop Django and Celery before the import. Then run:

.. code-block:: console

   host:~/workspace/flownexus$ uv run python devtools/migrate_sqlite_to_postgres.py \
       <sqlite_path> --dry-run
   host:~/workspace/flownexus$ uv run python devtools/migrate_sqlite_to_postgres.py \
       <sqlite_path> --truncate

The script applies these rules:

- Rows that collide on the ``Resource`` primary key keep the first row. The
  script reports the dropped rows per endpoint and path.
- Rows with ``timestamp_created`` NULL stop the script before it writes data.
- ``Resource`` rows that an ``EndpointOperation`` referenced become the target
  and value of the operation and are not imported as telemetry.
- ``EventResource`` rows become ``Resource.event_id``.
- Object ``10240`` rows take ``timestamp_created`` from ``int_value`` and set
  ``Endpoint.last_registration_event_at``.
- Endpoint names map to the new integer primary keys in all tables.
- The script rebuilds the data that ingest maintains: ``LatestResource`` and
  the reported firmware version of each ``Endpoint``.

.. list-table:: Migration Script Options
   :header-rows: 1
   :widths: 34 66

   * - Option
     - Purpose
   * - ``--postgres-dsn``
     - Connection string. Overrides the options below and ``POSTGRES_*``.
   * - ``--postgres-host`` / ``-port`` / ``-db`` / ``-user`` / ``-password``
     - Connection settings. Default: ``POSTGRES_HOST``, ``POSTGRES_PORT``,
       ``POSTGRES_DB``, ``POSTGRES_USER``, ``POSTGRES_PASSWORD``.
   * - ``--truncate``
     - Truncates the application tables in the import transaction. Without it,
       the script stops if the target tables contain rows.
   * - ``--dry-run``
     - Validates the SQLite file and prints the duplicate report without
       writing to PostgreSQL.
   * - ``--skip-refresh``
     - Skips the continuous aggregate refresh after the commit.
   * - ``--refresh-aggregate``
     - Refreshes the named continuous aggregate. Repeat to set the order.
   * - ``--json-report``
     - Writes a JSON migration report to the given path.

TimescaleDB Extension Upgrades
..............................

When ``flownexus_timescaledb_image`` is bumped to a newer TimescaleDB release
on the same PostgreSQL major version, deploy the release first so Ansible
restarts ``flownexus-timescaledb`` with the new image. Then upgrade the
extension inside the database and verify the active version:

.. code-block:: console

   vserver:~$ podman exec flownexus-timescaledb sh -c \
       'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
       -v ON_ERROR_STOP=1 -c "ALTER EXTENSION timescaledb UPDATE;" -c "\dx timescaledb"'

Each deployment writes the active tag and image digests to
``~flownexus/.local/state/flownexus/release.json`` and appends them to
``releases.log`` in the same directory.

Service Checks
..............

Use these commands on the server for quick health checks, and see
:ref:`admin-log-access` for centralized VictoriaLogs queries:

.. code-block:: console

   vserver:~$ systemctl --user list-units 'flownexus-*'
   vserver:~$ systemctl --user list-timers 'flownexus-*'
   vserver:~$ journalctl --user -u flownexus-django -f
   vserver:~$ journalctl --user -u flownexus-timescaledb -f
   vserver:~$ sudo nginx -t
   vserver:~$ sudo journalctl -u nginx
   vserver:~$ sudo certbot certificates

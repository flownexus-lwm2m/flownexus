.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _admin-deployment:

Production Deployment
=====================

GitHub Actions deploys flownexus to a single Debian server with an Ansible
playbook (``deploy/ansible``). The host runs CI-built container images from
GitHub Container Registry (GHCR) as rootless Podman containers managed by
systemd Quadlets, behind nginx with a Let's Encrypt certificate. The server
does not build images and needs no git checkout.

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
(``5683/udp``) goes directly to the Leshan container and bypasses nginx.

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

See :ref:`lwm2m-fota-uri` for ``FIRMWARE_BASE_URL`` and
``FLOWNEXUS_FIRMWARE_RELATIVE_URI``.

.. _admin-server-setup:

Initial Server Setup
--------------------

The playbook installs host packages, ``ufw`` firewall rules, directories,
nginx, Vector, and the Let's Encrypt certificate. A new server requires four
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
4. Configure the GitHub variables and secrets (:ref:`ref-config-github`), then
   cut a release (:ref:`dev-release-flow`) or run the ``Release`` workflow
   manually with a published ``tag``.

The playbook configures ``ufw`` and starts all services (see
:ref:`sec-boundaries` for firewall ports and :ref:`ref-config-ansible` to keep
an existing firewall). Migrations run in a one-off ``migrate`` container before
services restart.

After the first deployment, complete the first-boot checklist in
:ref:`sec-secrets` (change the default ``admin`` password immediately) and
verify that ``https://<FLOWNEXUS_DASHBOARD_HOST>/`` serves no debug pages.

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

Validate the playbook and rendered nginx and Vector configurations locally in
containers with ``make deploy-test`` (see :ref:`dev-testing`).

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
migration fails mid-deploy, the playbook stops with Django and Celery stopped
while quadlets already reference the new images; roll back to the previous tag
and restore the backup if the migration altered the database.

Before each migration, Ansible writes
``~flownexus/backups/db_<time>_<tag>.sqlite3`` using ``sqlite3 .backup`` and
retains the newest 30 backups (``flownexus_backup_keep``). To restore one:

.. code-block:: console

   vserver:~$ systemctl --user stop flownexus-celery flownexus-django
   vserver:~$ cp ~/backups/db_<time>_<tag>.sqlite3 ~/data/db.sqlite3
   vserver:~$ systemctl --user start flownexus-django flownexus-celery

Each deployment writes the active tag and image digests to
``~flownexus/.local/state/flownexus/release.json`` and appends them to
``releases.log`` in the same directory.

Service Checks
..............

Use these commands on the server for quick health checks, and see
:ref:`admin-log-access` for centralized VictoriaLogs queries:

.. code-block:: console

   vserver:~$ systemctl --user list-units 'flownexus-*'
   vserver:~$ journalctl --user -u flownexus-django -f
   vserver:~$ sudo nginx -t
   vserver:~$ sudo journalctl -u nginx
   vserver:~$ sudo certbot certificates

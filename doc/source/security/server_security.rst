.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _sec-server:

Server Security
===============

.. meta::
   :description: Review flownexus server security boundaries, firewall rules,
      authentication, production defaults, secret handling, and operator
      hardening controls.

This page documents host boundaries, production defaults, secret management,
and operator hardening controls for a single-host production deployment. For
device Public Key Infrastructure (PKI) and transport encryption, see
:doc:`device_security`. For firmware signing and download authentication, see
:doc:`firmware_security`.

.. _sec-boundaries:

Security Boundaries and Defaults
--------------------------------

.. mgram:: ../diagrams/security_boundaries.mgram
   :caption: Network and authentication boundaries on a production host

The Ansible deployment isolates internal services on the host and applies
fail-closed production defaults:

- **Host firewall:** ``ufw`` allows only SSH, ``80/tcp``, ``443/tcp``, and
  ``5684/udp`` for Datagram Transport Layer Security (DTLS). Plaintext
  ``5683/udp`` stays closed in production (see :ref:`sec-device-migration`).
- **Public web edge:** nginx terminates HTTPS, redirects plain HTTP to HTTPS,
  blocks ``/flownexus/ingest`` on the dashboard host with HTTP ``403``, and
  rate-limits ``/accounts/login/`` and ``/admin/login/`` to 10 requests/min per
  IP address (burst 10, HTTP ``429``), and limits ``/events/`` to 30 open
  connections per IP address (HTTP ``429``). It limits ``/api/`` to
  10 requests/s per IP address (burst 20, HTTP ``429``).
- **Firmware download edge:** The dedicated firmware host requires mutual TLS
  (mTLS) against the deployment device Certificate Authority (CA) and serves
  only concrete files under ``/binaries/`` (see :ref:`sec-fw-mtls`).
- **Internal API access:** ``/flownexus/ingest/endpoints/`` requires a Global
  Admin account in all modes and is reachable only on the host. Leshan
  authenticates ingest requests to Django with ``FLOWNEXUS_LESHAN_TOKEN``
  (see :doc:`/reference/leshan_contract`); on a token mismatch Django returns
  ``403`` and Leshan drops the request without retry.
- **Dashboard authentication:** Every web page requires a logged-in user. Apart
  from the login pages, token-authenticated ingest routes, and ``/api/v1/``
  (site API tokens, see :doc:`/reference/public_api`), only ``/healthz``,
  ``/favicon.ico``, ``/api/v1/schema/``, and the debug media route for
  ``/binaries/`` are public.
  ``/events/`` returns ``403`` without a login instead of a redirect.
- **Production Django defaults (``DJANGO_DEBUG=False``):**

  - Marks session and Cross-Site Request Forgery (CSRF) cookies ``Secure`` and
    trusts ``X-Forwarded-Proto`` from nginx.
  - Refuses to start if ``DJANGO_SECRET_KEY`` uses the development default, if
    ``FLOWNEXUS_LESHAN_TOKEN`` is empty, if ``POSTGRES_PASSWORD`` is empty or
    left at the development default ``flownexus``, or if
    ``DJANGO_ALLOWED_HOSTS`` is empty or contains ``*``.

Known Limitations
.................

- **Trusted container network:** Leshan's command API (``:8080``) and Valkey
  (``:6379``) have no authentication; isolation relies on the private Podman
  network and ``ufw``. TimescaleDB (``:5432``) requires the password from
  ``db.env`` and is reachable only on the private Podman network (not published
  on the host in production).
- **No server-side device revocation list:** Leshan validates the device
  certificate chain and Common Name (CN) binding, but does not yet enforce a
  per-device revocation list (see :ref:`sec-device-limits`).

.. _sec-secrets:

First-Boot Checklist and Secret Management
------------------------------------------

Verify these credentials and secret files on a production host (see
:ref:`ref-host-paths` for all host paths):

- **Default admin password:** On first boot with an empty database, migrations
  create an ``admin`` superuser with the default password ``admin``. Change
  it immediately after the first deployment on the host with
  ``podman exec -it flownexus-django python manage.py changepassword admin``,
  or through the profile page (``/account/``) or Django admin.
- **Leshan ingest token:** On the first deployment, Ansible generates a
  host-local 64-character ``FLOWNEXUS_LESHAN_TOKEN`` in
  ``~flownexus/.config/flownexus/leshan.env`` (mode ``0600``) and keeps it
  across upgrades. To rotate the token, remove ``leshan.env`` on the host and
  redeploy so Ansible generates a new value and restarts Django, Celery, and
  Leshan.
- **Database credentials:** On the first deployment, Ansible generates a
  host-local 64-character ``POSTGRES_PASSWORD`` (unless
  ``flownexus_db_password`` is set) and writes ``POSTGRES_DB``,
  ``POSTGRES_USER``, and ``POSTGRES_PASSWORD`` to
  ``~flownexus/.config/flownexus/db.env`` (mode ``0600``). Only
  ``flownexus-timescaledb``, ``flownexus-django``, ``flownexus-celery``,
  ``flownexus-celery-beat``, and the one-off migration container receive this
  file. Changing
  ``flownexus_db_password`` updates ``db.env``, restarts
  ``flownexus-timescaledb``, and updates the PostgreSQL role password via
  ``ALTER ROLE``; if you edit ``db.env`` manually on the host, run
  ``ALTER ROLE`` before restarting services. Database backups created by
  ``flownexus-db-backup`` use ``umask 077`` (mode ``0600``).
- **Django secret key:** Ansible stores ``DJANGO_SECRET_KEY`` in
  ``~flownexus/.config/flownexus/env`` (mode ``0600``) and does not pass this
  file to Leshan. Override or rotate it through the ``DJANGO_SECRET_KEY``
  deployment secret.
- **Device PKI server certificates:** Store the Leshan DTLS server key and
  certificate, the firmware-host TLS key and certificate, and the deployment
  Root CA public certificate under ``~flownexus/.config/flownexus/pki/``
  (directory mode ``0700``, private keys mode ``0600``). Keep this directory
  host-local across deployments like ``leshan.env`` and ``db.env``, never in
  Git or GitHub repository secrets. Keep the Root CA private key offline (see
  :ref:`sec-device-pki`).

.. _sec-ssh-hardening:

SSH Port Forwarding for Log Access
----------------------------------

The Ansible playbook enables scoped SSH local port forwarding for the deploy
user by default so operators can inspect VictoriaLogs without exposing a public
log endpoint (see :ref:`admin-log-access`).

Default Configuration
.....................

When ``flownexus_manage_ssh_observability`` is ``true`` (default), the playbook
writes ``/etc/ssh/sshd_config.d/99-flownexus-observability.conf``:

.. code-block:: text

   Match User flownexus
       AllowTcpForwarding local
       PermitOpen 127.0.0.1:9430
   Match All

This drop-in overrides a global ``AllowTcpForwarding no`` only for
``flownexus_user`` and restricts forwarding to the localhost read-only nginx
observability proxy on ``127.0.0.1:9430``. The trailing ``Match All`` keeps
subsequent global directives in ``/etc/ssh/sshd_config`` outside the ``Match``
block.

Hardening Options
.................

Ansible does not manage SSH authentication policy so a playbook run cannot lock
operators out of the host. After verifying key-based login as ``flownexus``,
disable password authentication and root login in a low-numbered drop-in (for
example ``/etc/ssh/sshd_config.d/10-hardening.conf``, ordered before provider
files such as ``50-cloud-init.conf`` because OpenSSH applies the first matching
directive):

.. code-block:: text

   PasswordAuthentication no
   KbdInteractiveAuthentication no
   PermitRootLogin no
   PubkeyAuthentication yes

Validate the configuration with ``sudo sshd -t`` before reloading ``ssh``.

Set ``flownexus_manage_ssh_observability: false`` in your Ansible inventory to
stop the playbook from managing the observability drop-in, then remove
``/etc/ssh/sshd_config.d/99-flownexus-observability.conf`` and reload ``ssh``
if the file already exists on the host.

Operators who want stricter separation for log access can use one of these
alternatives:

- **Dedicated read-only SSH user:** Create a separate unprivileged user (for
  example ``flownexus-obs``) with ``/usr/sbin/nologin`` as its shell, no
  ``sudo`` access, and its own ``authorized_keys``. Restrict its ``Match User``
  block to ``AllowTcpForwarding local``, ``PermitOpen 127.0.0.1:9430``,
  ``PermitTTY no``, ``AllowAgentForwarding no``, and ``X11Forwarding no``,
  while keeping ``AllowTcpForwarding no`` for ``flownexus``.
- **External log sink:** Configure Vector to ship operational and audit logs to
  an external log server instead of querying local VictoriaLogs over SSH.
  flownexus does not enable this by default because the default deployment is
  self-contained on a single Virtual Private Server (VPS).
- **Outbound tunnel or private mesh:** Expose the localhost read-only proxy
  through an outbound tunnel or private mesh network (such as Cloudflare
  Tunnel, Tailscale, or WireGuard) with identity-based access control instead
  of SSH port forwarding.

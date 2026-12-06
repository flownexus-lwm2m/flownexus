Build and Deploy
================

Build Setup
-----------

The build instructions in the documentation are tested for a native Linux
Machine. For MacOS or Windows consider creating a docker container build. One
of the developers uses the following `devcontainer.json` build environment:

.. code-block:: json

  {
    "name": "Ubuntu",
    "image": "mcr.microsoft.com/devcontainers/base:jammy",
    "features": {
		"ghcr.io/devcontainers/features/docker-in-docker:2": {},
		"ghcr.io/devcontainers/features/docker-outside-of-docker:1": {}
	 },
    "runArgs": [
      "--cap-add=NET_ADMIN",
      "--cap-add=MKNOD",
      "--device=/dev/net/tun",
      "--sysctl=net.ipv6.conf.all.disable_ipv6=0",
      "--sysctl=net.ipv6.conf.default.disable_ipv6=0"
    ],
    "postCreateCommand": "apt-get update && apt-get install -y iproute2 && echo 'IPv6 is enabled.'",
    "remoteUser": "root"
  }

Before you we start with any development here are a few things you should get
configured:

* Get the Zephyr Software Development Kit (SDK) downloaded and configured in
  your root directory. You can find the instructions `here
  <https://docs.zephyrproject.org/latest/develop/toolchains/zephyr_sdk.html>`_.

* Setup a virtual environment for the project.

.. code-block:: console

  host:~$ sudo apt update && sudo apt upgrade
  host:~$ sudo apt install python3-pip python3.10-venv
  host:~$ python3.10 -m venv venv
  host:~$ source venv/bin/activate
  host:~$ pip install --upgrade pip && pip install west
  host:~$ mkdir workspace && cd workspace
  host:~/workspace$ west init -m https://github.com/flownexus-lwm2m/flownexus --mr main
  host:~/workspace$ west update

Container Environment
---------------------

The server stack runs as four containers defined in ``server/compose.yml``: the
Leshan gateway (Leshan 2.0.0-M18, ``eclipse-temurin:25-jre``), the Django web
server and Celery worker (``python:3.14-slim``), and Redis. Both Django
containers mount host volumes for the SQLite database and firmware binaries.

.. mgram:: diagrams/container_environment.mgram
   :caption: Container environment defined by server/compose.yml

``server/leshan/Containerfile`` defines the Leshan image,
``server/django/Dockerfile.django`` the Django and Celery image, and
``server/redis/Dockerfile.redis`` the Redis image. Compose runs the images
without source mounts, as in production.

The container can be built and started with the following commands:

.. code-block:: console

  host:~/workspace/flownexus$ make server-build
  host:~/workspace/flownexus$ podman-compose -f server/compose.yml up

``make image-smoke-test`` starts the three images on a private network and
checks ``/healthz``, static files, Celery through Redis, and the Leshan
health route from Django. CI runs the same test before it publishes the images.


.. _setup-a-virtual-server-label:

Production Deployment
---------------------

GitHub Actions deploys flownexus to one Debian server with an Ansible playbook
(``deploy/ansible``). The server runs the CI-built images from GHCR as rootless
Podman containers with systemd Quadlets, behind nginx with a Let's Encrypt
certificate. The server does not build images and needs no git checkout.

Sites
.....

nginx serves up to four sites. Each site has its own host name, set by a
GitHub variable. No host name is fixed, and the host names need not share a
domain.

.. list-table::
   :widths: 30 15 55
   :header-rows: 1

   * - Variable
     - Default
     - Site
   * - ``FLOWNEXUS_DASHBOARD_HOST``
     - required
     - Django dashboard and API (reverse proxy to ``127.0.0.1:8000``)
   * - ``FLOWNEXUS_FW_HOST``
     - required
     - Firmware downloads from ``/binaries/`` (IoT-safe TLS)
   * - ``FLOWNEXUS_LANDING_HOST``
     - off
     - flownexus landing page (``utils/landing_page``)
   * - ``FLOWNEXUS_DOCS_HOST``
     - off
     - This documentation (Sphinx HTML)

A customer deployment usually sets only the dashboard and firmware hosts. The
landing page and documentation are the flownexus project sites; when their
variable is empty, the playbook does not render their nginx site, and the
workflow does not build the documentation.

Devices download firmware from ``https://<FLOWNEXUS_FW_HOST>/binaries/...``.
By default, the Ansible deployment sets
``FIRMWARE_BASE_URL=https://{{ flownexus_fw_host }}`` in ``django.env``, so
Django sends absolute Package Uniform Resource Identifiers (URIs) (``5/0/1``)
per the Open Mobile Alliance (OMA) Lightweight M2M (LwM2M) specification and
renders working download links on the dashboard. For legacy device firmware
that hardcodes the host name and expects only a relative ``/binaries/...``
path, set ``FLOWNEXUS_FIRMWARE_RELATIVE_URI=true`` (which leaves
``FIRMWARE_BASE_URL`` empty, matching the default in Django and
``server/compose.yml``). Because ``FIRMWARE_BASE_URL`` is deployment-wide, all
devices on one server must use the same URI format.

LwM2M Constrained Application Protocol (CoAP) (5683/udp) goes directly to the
Leshan container and bypasses nginx.

.. code-block:: text

   Internet
       │
       ├── nginx (80/tcp, 443/tcp)
       │    ├── FLOWNEXUS_DASHBOARD_HOST → 127.0.0.1:8000 (Django)
       │    ├── FLOWNEXUS_FW_HOST        → /var/www/flownexus/binaries
       │    ├── FLOWNEXUS_LANDING_HOST   → /var/www/flownexus/landing (optional)
       │    └── FLOWNEXUS_DOCS_HOST      → /var/www/flownexus/docs (optional)
       │
       └── 5683/udp (CoAP) → Leshan container

IoT Firmware Downloads (TLS Record Sizing)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The firmware download server (``FLOWNEXUS_FW_HOST``) is configured with
``ssl_buffer_size 1370`` in nginx. This limits TLS record sizes to fit within a
single TCP segment (1500 byte MTU - IP/TCP headers - TLS overhead), which is
the industry standard for IoT-compatible HTTPS.

Constrained devices like the **Nordic nRF9160** have a modem-offloaded TLS
engine with a maximum receive buffer of **2048 bytes** for TLS records. Standard
web servers (including Go-based servers like Caddy) use dynamic TLS record
sizing that can send records up to 16KB, causing the modem to reject the
download with ``NRF_EMSGSIZE`` (errno 122). The ``ssl_buffer_size`` directive
in nginx is the server-side fix for this limitation.

HTTP/2 is intentionally disabled on the firmware server block because HTTP/2
framing adds overhead that can push effective TLS record sizes above device
limits. Gzip compression is also disabled since firmware binaries are not
compressible.

Release Flow
............

Production deployments are release-driven and start when a Semantic Versioning
(SemVer) tag (``vX.Y.Z``) is pushed to ``origin``. Pushes to ``main`` and pull
requests run the read-only ``CI`` workflow (``.github/workflows/ci.yml``) and
never push container images or deploy.

To cut a release from a clean, synced ``main`` checkout, run ``make release``
(backed by ``devtools/release.py``). It runs pre-flight checks, executes the
full local verification gate (``make test-all build-renode test-fota-renode``),
groups commits since the previous ``vX.Y.Z`` tag, prompts for ``fix``,
``minor``, or ``major``, and pushes the annotated tag after confirmation. Pass
``RELEASE_ARGS="--dry-run --skip-checks"`` to preview the version and commit
summary without running tests or modifying git state.

#. Pushing a ``v*`` tag triggers the ``Release`` workflow
   (``.github/workflows/release.yml``). Its ``ci`` job calls ``ci.yml`` with
   ``run_renode: true`` to run unit tests, compliance, documentation,
   deployment lint, Zephyr client builds, gateway contract checks, image smoke
   tests, end-to-end (E2E) scenarios, and Tier-2 Renode MCUboot Firmware
   Over-the-Air (FOTA) tests.
#. Only after all ``ci`` jobs pass does the ``publish`` job push the Django,
   Redis, and Leshan images to GHCR as
   ``ghcr.io/<owner>/flownexus-<service>:vX.Y.Z`` and ``sha-<short sha>``.
#. The ``deploy`` job checks out the tag, skips deployment if
   ``FLOWNEXUS_DASHBOARD_HOST`` is not set (so forks without a server do not
   fail), verifies the three images exist, and lists their digests in the job
   summary. Then it builds the documentation (when ``FLOWNEXUS_DOCS_HOST`` is
   set) and runs ``deploy/ansible/site.yml`` over SSH.
#. The playbook configures the host, nginx and TLS, syncs the optional sites,
   pulls the images and writes quadlets that reference the image digests. It
   stops Django and Celery, backs up the database, runs the migrations once,
   and restarts all services. It fails if Django or the Celery worker do not
   answer.
#. The workflow checks each enabled site over HTTPS from the runner, then
   creates the GitHub Release for ``vX.Y.Z`` with generated release notes and
   the published image digests.

Deployments do not overlap. A manual run of ``Release``
(``workflow_dispatch``) with a published ``tag`` input (for example ``v0.2.0``)
skips ``ci`` and ``publish`` and runs ``deploy`` directly against the existing
GHCR images; use this to roll back or retry a failed deployment (see
`Rollback and Restore`_).

The playbook changes nginx only through a checked step: it renders the site,
runs ``nginx -t``, and reloads nginx only if the test passes. If the test
fails, it restores the previous site file and stops the deployment, so the
running nginx keeps its configuration.

Services
........

The playbook installs these quadlets in ``~flownexus/.config/containers/systemd``:

* ``flownexus-redis``: Celery broker
* ``flownexus-leshan``: LwM2M server, publishes 5683/udp
* ``flownexus-django``: web application (``web`` command of the Django image)
* ``flownexus-celery``: Celery worker (``worker`` command of the same image)
* ``flownexus-victorialogs-ops``: operational log store (``127.0.0.1:9428``,
  90-day retention, 2 GiB cap)
* ``flownexus-victorialogs-audit``: security audit log store
  (``127.0.0.1:9429``, 100-year retention)

The host also runs ``vector`` as a systemd service to ship ``journald`` and
nginx logs into VictoriaLogs. See :ref:`architecture-observability` for the
logging rules and SSH tunnel access on ``127.0.0.1:9430``.

The migrations run in a one-off container (``migrate`` command) before the
services restart. Into an empty database, ``migrate`` also loads the initial
data, which includes the ``admin`` user with a default password. Change that
password after the first deployment.

GitHub Configuration
....................

Set these in the repository under *Settings → Secrets and variables →
Actions*. The variables must be repository variables, because the workflow
reads ``FLOWNEXUS_DASHBOARD_HOST`` before it selects the ``production``
environment. Secrets can be repository or ``production`` environment secrets.

.. list-table:: Required settings
   :widths: 30 12 58
   :header-rows: 1

   * - Name
     - Kind
     - Purpose
   * - ``FLOWNEXUS_DASHBOARD_HOST``
     - variable
     - Dashboard host name; enables deployment.
   * - ``FLOWNEXUS_FW_HOST``
     - variable
     - Firmware download host name.
   * - ``SSH_KNOWN_HOSTS``
     - variable
     - Host key lines for ``DEPLOY_HOST``.
   * - ``SSH_PRIVATE_KEY``
     - secret
     - Private key of the deploy user.

.. list-table:: Optional settings
   :widths: 30 12 58
   :header-rows: 1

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
     - Documentation host name; empty disables the site.
   * - ``DEPLOY_HOST``
     - variable
     - SSH host. Default: ``FLOWNEXUS_DASHBOARD_HOST``.
   * - ``DEPLOY_USER``
     - variable
     - SSH user. Default: ``flownexus``.
   * - ``FLOWNEXUS_TLS_CERT_NAME``
     - variable
     - Let's Encrypt lineage name. Default: ``FLOWNEXUS_DASHBOARD_HOST``.
   * - ``LETSENCRYPT_EMAIL``
     - variable
     - Contact email for Let's Encrypt.
   * - ``DJANGO_SECRET_KEY``
     - secret
     - Django secret key. If unset, the first deployment generates a key on the
       server and keeps it.

The workflow pulls the images with its own ``GITHUB_TOKEN``, so the GHCR
packages can stay private. Get the ``SSH_KNOWN_HOSTS`` value from a trusted
connection to the server, for example:

.. code-block:: console

   local:~$ ssh-keyscan -t ed25519 <DEPLOY_HOST>

Server Setup
............

The playbook installs packages, the firewall, directories, nginx and the
certificate. A new server needs only these manual steps:

1. Install Debian 13 and create the DNS A/AAAA records for each enabled host.
   The certificate request fails if a host does not resolve to the server.
2. Create the deploy user and give it passwordless sudo. Ansible runs the
   host tasks with ``sudo``:

   .. code-block:: console

      vserver:~$ sudo useradd -m -s /bin/bash flownexus
      vserver:~$ echo 'flownexus ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/flownexus
      vserver:~$ sudo chmod 440 /etc/sudoers.d/flownexus && sudo visudo -cf /etc/sudoers.d/flownexus

3. Generate a key pair without a passphrase for GitHub Actions. Add the public
   key to ``~flownexus/.ssh/authorized_keys`` (mode ``0600``, directory
   ``0700``) and the private key as the ``SSH_PRIVATE_KEY`` secret:

   .. code-block:: console

      local:~$ ssh-keygen -t ed25519 -C github-actions-deploy -f flownexus_deploy

4. Set the GitHub variables and secrets, then cut a release with
   ``make release`` (or run the ``Release`` workflow manually with an existing
   published ``tag``).

The playbook enables ``ufw`` and allows 22/tcp, 80/tcp, 443/tcp and 5683/udp.
Set ``flownexus_manage_firewall: false`` in a manual inventory to keep an
existing firewall.

After the first deployment:

- Change the ``admin`` password in the Django admin.
- Check that ``https://<FLOWNEXUS_DASHBOARD_HOST>/`` shows no debug pages.

Manual Deployment
.................

``make deploy`` runs the same playbook from a workstation. Copy
``deploy/ansible/inventory.example.yml`` to ``deploy/ansible/inventory.yml``
(ignored by git), set the host names and the image prefix, then:

.. code-block:: console

   host:~/workspace/flownexus$ make deploy IMAGE_TAG=v0.2.0

Add ``--check --diff --tags host,nginx`` to the ``ansible-playbook`` command to
preview the host and nginx changes without applying them. The ``stack`` tag
cannot run in check mode, because it needs the pulled images.

``make deploy-test`` lints the playbook, tests the rendered nginx site
(including the read-only ``127.0.0.1:9430`` observability proxy) in an nginx
container for both customer and full setups, and validates the production and
development Vector configurations in a Vector container. CI runs it on each
pull request.

Rollback and Restore
....................

To roll back or retry a failed deployment, run the ``Release`` workflow
manually (``workflow_dispatch``) with ``tag`` set to a previously published
SemVer tag (for example ``v0.2.0``). Its images must still exist in GHCR. The
workflow skips ``ci`` and ``publish`` and deploys those images directly. The
playbook does not reverse migrations. If the older release cannot read the
database, also restore the backup that was made before the newer release.

If the backup or the migration fails, the deployment stops with Django and
Celery stopped, and the quadlets already reference the new images. Roll back
as above, and restore the backup if the migration changed the database.

Before each migration, the playbook writes
``~flownexus/backups/db_<time>_<tag>.sqlite3`` with ``sqlite3 .backup`` and
keeps the newest 30 backups. To restore one:

.. code-block:: console

   vserver:~$ systemctl --user stop flownexus-celery flownexus-django
   vserver:~$ cp ~/backups/db_<time>_<tag>.sqlite3 ~/data/db.sqlite3
   vserver:~$ systemctl --user start flownexus-django flownexus-celery

Each deployment writes the deployed tag and image digests to
``~flownexus/.local/state/flownexus/release.json`` and appends them to
``releases.log`` in the same directory.

Migration from the Script Deployment
....................................

Servers that ran ``deploy/deploy-flownexus`` need these changes once:

- Replace the sudoers rule for the script with the rule from `Server Setup`_.
- Set the GitHub variables. For flownexus.org, set
  ``FLOWNEXUS_TLS_CERT_NAME=flownexus.org`` to keep the existing certificate.
- On the first run, the playbook copies
  ``~flownexus/flownexus/server/data/db.sqlite3`` to ``~flownexus/data`` if no
  database exists there. It does not change the old copy.

After a successful deployment, ``~flownexus/flownexus`` and the old
``localhost/flownexus-*`` images are no longer used.

File Locations
..............

.. list-table::
   :widths: 30 70
   :header-rows: 1

   * - Content
     - Location
   * - SQLite database
     - ``~flownexus/data/db.sqlite3``
   * - Database backups
     - ``~flownexus/backups/``
   * - Operational and audit logs
     - ``~flownexus/logs/ops/``, ``~flownexus/logs/audit/``
   * - Vector configuration
     - ``/etc/vector/vector.yaml``
   * - nginx JSON access log
     - ``/var/log/nginx/access.json.log``
   * - Firmware
     - ``/var/www/flownexus/binaries/``
   * - Landing page, documentation
     - ``/var/www/flownexus/landing/``, ``/var/www/flownexus/docs/``
   * - Django settings, secret key
     - ``~flownexus/.config/flownexus/django.env``, ``env`` (mode ``0600``)
   * - Shared gateway token
     - ``~flownexus/.config/flownexus/gateway.env`` (mode ``0600``)
   * - Quadlets
     - ``~flownexus/.config/containers/systemd/``
   * - Release record
     - ``~flownexus/.local/state/flownexus/``
   * - nginx site
     - ``/etc/nginx/sites-enabled/flownexus.conf``
   * - SSH observability forwarding
     - ``/etc/ssh/sshd_config.d/99-flownexus-observability.conf``
   * - Certificate
     - ``/etc/letsencrypt/live/<FLOWNEXUS_TLS_CERT_NAME>/``

Accessing Logs
..............

Operational and audit logs are stored in VictoriaLogs behind a localhost-only
read-only nginx proxy on ``127.0.0.1:9430``. The playbook configures scoped
SSH local port forwarding for ``flownexus_user`` to that port by default.

Open a local port forward from a workstation:

.. code-block:: console

   local:~$ ssh -N -L 9430:127.0.0.1:9430 flownexus@<DEPLOY_HOST>

Then open the VictoriaLogs web interface in a browser:

- Operational logs: ``http://127.0.0.1:9430/ops/select/vmui/``
- Audit logs: ``http://127.0.0.1:9430/audit/select/vmui/``

See :ref:`security` to disable or harden SSH forwarding, and
:ref:`architecture-observability` for query examples and the logging pipeline.

Troubleshooting
...............

.. code-block:: console

   vserver:~$ systemctl --user list-units 'flownexus-*'
   vserver:~$ journalctl --user -u flownexus-django -f
   vserver:~$ sudo nginx -t
   vserver:~$ sudo journalctl -u nginx
   vserver:~$ sudo certbot certificates

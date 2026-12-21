.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _dev-setup:

Setup, Test, and Release
========================

.. meta::
   :description: Set up the flownexus contributor toolchain, run unit, browser,
      contract, and end-to-end tests locally, and follow the tag-driven release
      pipeline.

This page documents the local contributor toolchain, standalone service
commands, automated test tiers, CI jobs, and the release pipeline. For the
quickest local sandbox, start with :ref:`quickstart-mock`.

Prerequisites
-------------

flownexus development is tested on native Linux hosts with:

- **Python tooling:** ``uv`` (authoritative dependencies in ``pyproject.toml``
  and ``Makefile``).
- **Container runtime:** Podman (default) or Docker (override with
  ``CONTAINER_RUNTIME=docker``).
- **Zephyr toolchain (optional):** Required only for building or testing the
  ``native_sim`` and Renode clients. Install the `Zephyr Software Development
  Kit (SDK)
  <https://docs.zephyrproject.org/latest/develop/toolchains/zephyr_sdk.html>`_
  and initialize a ``west`` workspace:

  .. code-block:: console

     host:~$ mkdir workspace && cd workspace
     host:~/workspace$ uv tool install west
     host:~/workspace$ west init -m https://github.com/flownexus-lwm2m/flownexus --mr main
     host:~/workspace$ west update

.. _dev-local-run:

Running Services Locally
------------------------

Use :ref:`quickstart-mock` for the full mock environment or
:ref:`quickstart-containers` for the Compose stack with ``native_sim``. To run
individual components directly during development:

Django without Containers
.........................

flownexus requires TimescaleDB and does not support SQLite. Start a local
TimescaleDB container first (for example ``make test-db-up`` for an ephemeral
``tmpfs`` database on port ``5439``, or
``podman-compose -f server/compose.yml up -d timescaledb`` for persistent data
on port ``5432``):

.. code-block:: console

   host:~/workspace/flownexus$ make test-db-up
   host:~/workspace/flownexus$ uv sync --no-dev
   host:~/workspace/flownexus$ cd server/django
   host:~/workspace/flownexus/server/django$ POSTGRES_PORT=5439 uv run --no-dev ./django_start.sh migrate web

The admin interface is available at ``http://localhost:8000/admin``. Run
``make test-db-down`` when done to remove the ephemeral container.

Leshan Standalone Image
.......................

``server/leshan/Containerfile`` compiles Leshan with Maven (including Java
unit tests) and packages only the JRE and ``leshan-svr.jar``:

.. code-block:: console

   host:~/workspace/flownexus$ make leshan-image
   host:~/workspace/flownexus$ podman run --rm -p 5683:5683/udp -p 5684:5684/udp -p 8080:8080 \
       -v ./devtools/test-pki/server:/etc/flownexus/pki:ro,z \
       -e FLOWNEXUS_ALLOW_PLAINTEXT_COAP=true \
       -e DATA_SENDER_URI=http://host.containers.internal:8000 \
       -e FLOWNEXUS_LESHAN_TOKEN=dev-leshan-token \
       localhost/flownexus-leshan:latest

Documentation Build and Live Reload
...................................

Build the Sphinx HTML documentation (generating the OpenAPI schema first) into
``doc/build/html/index.html``, or serve it with live reload on
``http://localhost:8001``:

.. code-block:: console

   host:~/workspace/flownexus$ make docs-html
   host:~/workspace/flownexus$ make docs

.. _dev-testing:

Testing and CI
--------------

The ``Makefile`` targets mirror the read-only CI workflow
``.github/workflows/ci.yml``. Targets declare their prerequisites, so
``test-all``, ``checks``, ``system-test``, and ``test-unit`` run their
steps in parallel by default (``JOBS=4``, with GNU Make 4.4 or later; older
versions run serially). Each step prints one ``RUN`` and one ``PASS`` or
``FAIL`` line and writes its output to ``.test-logs/<step>.log``; a failing
step also prints the end of its log. ``V=1`` (the default in CI) streams the
full output grouped per step instead. Set ``JOBS=N`` to change the job count,
or pass ``-j1`` to run serially. Single targets such as ``make test-django``
always stream their output.

.. list-table:: Make Targets and CI Parity
   :header-rows: 1
   :widths: 26 74

   * - Target
     - Scope
   * - ``make checks``
     - Mirrors the CI ``checks`` job: ``test-unit``, ``test-browser``,
       ``compliance``, ``check-deploy``, ``docs-html``, and ``deploy-test``.
   * - ``make system-test``
     - Mirrors CI ``zephyr-build`` and ``system-test``: ``checkpatch``,
       ``test-sim`` (twister builds all native_sim scenarios), container image
       builds, ``test-contract``, ``image-smoke-test``, and ``test-e2e``.
   * - ``make test-all``
     - Runs ``checks`` and ``system-test``.
   * - ``make compliance``
     - Runs ``ruff check``, ``ruff format --check``, and ``gitlint`` on local
       commits.
   * - ``make check-deploy``
     - Runs ``manage.py check --deploy --fail-level WARNING`` with
       ``DJANGO_DEBUG=False`` and dummy secrets. The HSTS and HTTPS
       redirect checks are silenced because nginx handles both.
   * - ``make checkpatch``
     - Runs Zephyr ``checkpatch.pl`` on ``devtools/zephyr/client/src/*``
       (requires ``../zephyr``).
   * - ``make test-db-up`` / ``make test-db-down``
     - Starts or removes the ephemeral ``tmpfs``-backed TimescaleDB container
       (``devtools/test-db``, default port ``5439``) used by local Django tests.
   * - ``make test-django``
     - Runs Django pytest suites under ``server/django`` (``-n auto
       --reuse-db``). Starts ``devtools/test-db`` automatically when
       ``POSTGRES_HOST`` is unset; CI points ``POSTGRES_HOST`` at its
       ``timescaledb`` service container.
   * - ``make test-browser``
     - Runs the Playwright browser tests in
       ``server/django/ui/browser_tests`` against a live Django server
       with the system Chrome (``BROWSER_ARGS`` defaults to
       ``--browser-channel chrome``). Uses the same database as
       ``test-django``. Part of ``checks``, but not of ``test-unit``.
       Without Chrome, run
       ``uv run --group browser playwright install chromium`` and then
       ``make test-browser BROWSER_ARGS=``.
   * - ``make vendor-frontend``
     - Runs ``devtools/vendor_frontend.py``: downloads the npm packages
       pinned in ``devtools/vendor_frontend.json``, verifies each tarball
       against the pinned and the registry ``dist.integrity`` (SHA-512), and
       rewrites ``server/django/staticfiles/vendor/`` with the listed files, a
       ``LICENSE``, and a ``VERSION`` file per package. It strips
       ``sourceMappingURL`` comments because the source maps are not
       vendored, so the vendored files differ from the npm files.
       ``devtools/vendor_frontend.py --outdated`` compares the manifest with
       the latest npm releases, and ``--check`` rebuilds the files in a
       temporary directory and fails if they differ from the vendored tree.
   * - ``make test-leshan``
     - Runs Leshan Maven unit tests inside the ``Containerfile`` Maven image
       (needs Podman or Docker; no local Java required).
   * - ``make test-unit``
     - Runs ``test-django``, ``test-leshan``, the End-to-End (E2E) harness unit
       tests, release helper tests, and fleet simulator unit tests.
   * - ``make deploy-test``
     - Runs ``ansible-lint``, tests rendered nginx configurations (both
       customer and full setups, including the ``127.0.0.1:9430`` read-only
       proxy) in an nginx container, validates production and development
       Vector configurations in a Vector container, and verifies rendered
       TimescaleDB Quadlets, tuning flags, and ``pg_dump -Fc`` backups in
       ``stack-test``.
   * - ``make test-sim``
     - Runs ``native_sim`` Twister shell tests and overlay builds without the
       server stack.
   * - ``make test-contract``
     - Checks the Leshan image against the golden files in
       ``contract/leshan/``.
   * - ``make image-smoke-test``
     - Starts ``tmpfs``-backed TimescaleDB, Django, Valkey, and Leshan images
       on a private network and verifies ``/healthz``, static files, Celery
       through Valkey, and Leshan health from Django.
   * - ``make test-e2e``
     - Runs full-stack E2E scenarios with ``native_sim`` against isolated
       ``tmpfs``-backed TimescaleDB, Django, Valkey, Celery, and Leshan
       instances, plus the DTLS and mTLS FOTA tests (``test_dtls.py``) with an
       nginx firmware host rendered from the Ansible template.
   * - ``make build-native_sim``
     - Builds the ``native_sim`` Lightweight M2M (LwM2M) client scenarios with
       Twister; ``devtools/zephyr/client/build``, ``build-queue`` and
       ``build-dtls`` link to the online (``U``), Queue Mode (``UQ``) and
       DTLS/X.509 binaries.
   * - ``make build-renode`` / ``make test-fota-renode``
     - Builds signed ``nucleo_h753zi`` MCUboot images with Twister and runs Tier-2 Renode
       Firmware Over-the-Air (FOTA) E2E tests (requires
       ``antmicro/renode:latest``, ``/dev/net/tun``, and the Zephyr ARM SDK).
   * - ``make run-fleet-sim``
     - Runs the long-lived simulated fleet (``native_sim`` and Renode nodes)
       using ``SIM_CONFIG`` (default ``devtools/fleet_sim/demo.yaml``).

``test-contract`` and ``test-e2e`` build the ``native_sim`` binary
automatically unless ``FLOWNEXUS_ZEPHYR_BINARY`` points to a prebuilt binary.
They and ``image-smoke-test`` build the container images they use unless
``FLOWNEXUS_PREBUILT_IMAGES=1`` is set, as in CI. Set
``FLOWNEXUS_LESHAN_IMAGE`` to test against a different Leshan image (such
as one pulled from GitHub Container Registry (GHCR)).

CI Workflows
............

``.github/workflows/ci.yml`` runs on pull requests, pushes to ``main``, and
manual dispatches (with ``run_renode`` defaulting to ``true`` on
``workflow_dispatch`` so Tier-2 Renode tests can run on any branch before
tagging). ``ci.yml`` is read-only and never pushes container images or deploys.

.. _dev-fleet-sim:

Long-Running Fleet Simulator
----------------------------

``devtools/fleet_sim`` runs a persistent fleet of ``native_sim`` online (``U``)
nodes, ``native_sim`` Queue Mode (``UQ``) nodes, and Renode ``nucleo_h753zi``
MCUboot nodes against a running ``flownexus`` stack over Constrained Application
Protocol (CoAP). It is device-side only and does not call the Django API.

.. warning::

   Never point a synthetic fleet at a live customer production database.
   Target only a local ``make server-run`` stack or a dedicated staging or
   demo VPS.

Build the required Zephyr binaries before starting the fleet:

.. code-block:: console

   host:~/workspace/flownexus$ make build-native_sim
   host:~/workspace/flownexus$ make build-renode

Start the server stack in one terminal (setting ``FIRMWARE_BASE_URL`` so Renode
nodes can download firmware over the TAP relay), then start the simulator in a
second terminal:

.. code-block:: console

   host:~/workspace/flownexus$ FIRMWARE_BASE_URL=http://192.0.2.2:8000 make server-run
   host:~/workspace/flownexus$ make run-fleet-sim

The default configuration (``devtools/fleet_sim/demo.yaml``) starts online
and Queue Mode ``native_sim`` nodes with staggered sine-wave temperature and
humidity telemetry (``telemetry_interval_seconds``), periodic network churn,
and staggered Queue Mode wake-ups (``queue_wakeup_seconds``, sending
``lwm2m update`` plus a fresh sensor reading so sleeping nodes wake for 30 s
and flush queued operations; set to ``0`` to keep Zephyr's 1-hour default),
plus 2 Renode ``v1.0.0`` nodes. Edit ``demo.yaml`` (or pass
``SIM_CONFIG=path/to/custom.yaml``) to adjust device counts for multi-day soak
runs or switch targets.

Press ``Ctrl+C`` (or send ``SIGTERM``) to stop the churn loop, terminate all
``native_sim`` processes, and remove all Renode containers.

Logs and MCUboot FOTA Demos
...........................

Each run writes size-capped rotating logs (default 10 MiB with 2 backups) to
``devtools/fleet_sim/logs/<YYYYMMDD-HHMMSS>/`` and updates the
``devtools/fleet_sim/logs/latest`` symlink:

- ``<endpoint>.log`` and ``<endpoint>-shell.log``: Zephyr stdout logs and shell
  transcripts for each ``native_sim`` node.
- ``<endpoint>-uart.log`` and ``<endpoint>-renode.log``: Serial console output
  and container logs for each Renode node.

When Renode nodes are enabled, the runner prints the paths to the signed
``v1.0.0`` and ``v2.0.0`` ``.signed.bin`` files at startup.
Upload ``v2.0.0`` in the Fleet UI to trigger a FOTA upgrade on a Renode node. The
runner watches each Renode UART stream and sends ``flownexus start`` after the
initial boot and after every MCUboot reboot so upgraded nodes re-register and
confirm automatically.

Targeting a Remote Deployment
.............................

``devtools/fleet_sim/demo.yaml`` defines two targets: ``local`` (selected by
default, ``coap://127.0.0.1:5683``) and ``flownexus``
(``coap://dashboard.flownexus.org:5683``). Switch targets by editing ``target``
in ``demo.yaml`` or passing ``SIM_TARGET``:

.. code-block:: console

   host:~/workspace/flownexus$ make run-fleet-sim SIM_TARGET=flownexus

Both ``native_sim`` and Renode nodes register against Leshan over UDP port 5683
(Renode relays UDP 5683 through its TAP interface to the configured host).

.. note::

   The test client's FOTA downloader (``devtools/zephyr/client/src/fota.c``)
   supports plain ``http://`` without DNS or TLS. End-to-end Renode MCUboot
   FOTA works against a local stack with
   ``FIRMWARE_BASE_URL=http://192.0.2.2:8000``; against an HTTPS deployment
   (``fw.flownexus.org``), Renode nodes still exercise LwM2M registration,
   telemetry, and operations, while FOTA download requires a local HTTP server.

.. _dev-release-flow:

Release Flow
------------

Production releases are tag-driven and start when an annotated Semantic
Versioning (SemVer) tag (``vX.Y.Z``) is pushed to ``origin``. Container images
are published to GHCR only from ``.github/workflows/release.yml`` on ``v*``
tags, never on pushes to ``main``.

To cut a release from a clean, synced ``main`` checkout, run ``make release``
(backed by ``devtools/release.py``). It runs pre-flight checks, executes
``make test-all build-renode test-fota-renode``, groups commits since the last
``vX.Y.Z`` tag, prompts for ``fix``, ``minor``, or ``major``, and pushes the
annotated tag after confirmation. To preview the next version and commit list
without running tests or modifying git state:

.. code-block:: console

   host:~/workspace/flownexus$ make release RELEASE_ARGS="--dry-run --skip-checks"

Pushing a ``v*`` tag runs ``.github/workflows/release.yml`` in five stages:

1. **Full CI gate:** Calls ``ci.yml`` with ``run_renode: true`` (unit tests,
   compliance, documentation, deployment lint, Zephyr builds, contract checks,
   image smoke tests, E2E scenarios, and Tier-2 Renode MCUboot FOTA tests).
2. **Publish images:** Only after all ``ci`` jobs pass, pushes Django, Valkey,
   and Leshan images to GHCR as
   ``ghcr.io/<owner>/flownexus-<service>:vX.Y.Z`` and ``sha-<short sha>``,
   where ``<owner>`` is the lowercase repository owner.
3. **Deploy:** Checks out the tag, skips deployment if
   ``FLOWNEXUS_DASHBOARD_HOST`` is empty (so forks without a server do not
   fail), verifies the three images exist and writes their digests to the job
   summary, builds documentation when ``FLOWNEXUS_DOCS_HOST`` is set, and runs
   ``deploy/ansible/site.yml`` over SSH.
4. **Host rollout:** The playbook configures the host, nginx, and TLS, syncs
   optional static sites, pulls images by digest, stops Django and Celery,
   ensures TimescaleDB is running, backs up the database with
   ``flownexus-db-backup`` (when tables exist), restarts TimescaleDB if its
   configuration changed, runs migrations once, restarts the application
   services, and fails if Django or Celery do not answer.
5. **Verify and publish release:** Checks each enabled site over HTTPS from the
   runner, then creates the GitHub Release for ``vX.Y.Z`` with generated
   release notes and image digests.

GHCR creates new organization packages as private by default. The deploy job
pulls with its ``GITHUB_TOKEN``; to allow unauthenticated pulls, a maintainer
must set package visibility to public once after the first push.

Deployments do not overlap. To roll back or retry a failed deployment of an
existing published tag without rebuilding images, run ``release.yml`` via
``workflow_dispatch`` with the ``tag`` input (see :ref:`admin-rollback`).

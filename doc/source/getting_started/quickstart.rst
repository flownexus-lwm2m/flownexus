.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _quickstart:

Local Quickstart
================

.. meta::
   :description: Run flownexus locally with mock devices or the containerized
      stack and an emulated Zephyr native_sim device, including Django, Leshan,
      and TimescaleDB.

Run flownexus locally either with Python mock devices (fastest, no Zephyr
toolchain required) or with the containerized server stack and an emulated
Zephyr ``native_sim`` device.

.. _quickstart-mock:

Option 1: Mock Stack (Fastest)
------------------------------

The mock environment runs Valkey, an ephemeral ``tmpfs``-backed TimescaleDB
container, VictoriaLogs (``ops`` and ``audit``), Vector, Django, Celery, and a
Python device simulator without requiring Leshan or hardware. A working
container runtime (Podman or Docker) is required.

Start the default scenario (5 devices, 1 site):

.. code-block:: console

   host:~/workspace/flownexus$ make run-mock

Start the multi-site Role-Based Access Control (RBAC) scenario (15 devices
across multiple sites and roles):

.. code-block:: console

   host:~/workspace/flownexus$ make run-mock-multi-site

Open the local web interfaces once the stack starts:

- **Dashboard:** ``http://localhost:8000`` (default credentials ``admin`` /
  ``admin``).
- **Operational logs (VictoriaLogs ``vmui``):**
  ``http://127.0.0.1:9428/ops/select/vmui/``.
- **Audit logs (VictoriaLogs ``vmui``):**
  ``http://127.0.0.1:9429/audit/select/vmui/``.

Pass ``--no-observability`` to ``devtools/mock/run_full_stack.py`` to skip the
VictoriaLogs and Vector containers (defined in
``server/compose.observability.yml``). Scenario files live in
``devtools/mock/scenarios/``.

To run only the standalone simulator against an already running Django backend:

.. code-block:: console

   host:~/workspace/flownexus$ uv run --group mock python devtools/mock/run.py --config devtools/mock/config.yaml

.. _quickstart-containers:

Option 2: Container Stack and Zephyr ``native_sim``
---------------------------------------------------

The full server stack runs as five containers defined in ``server/compose.yml``
without source mounts, matching production: TimescaleDB, Leshan, Django web
server, Celery worker, and Valkey (see :ref:`dev-architecture` for component
runtimes). TimescaleDB mounts a host volume for its PostgreSQL data directory,
and both Django containers mount the host volume for firmware binaries.

.. mgram:: ../diagrams/container_environment.mgram
   :caption: Container environment defined by server/compose.yml

``server/leshan/Containerfile`` builds the Leshan image,
``server/django/Dockerfile.django`` builds the Django and Celery image, and
``server/valkey/Dockerfile.valkey`` builds the Valkey image. TimescaleDB uses
the pinned ``timescale/timescaledb`` image specified in ``server/compose.yml``.

Build and start the five containers:

.. code-block:: console

   host:~/workspace/flownexus$ make server-build
   host:~/workspace/flownexus$ podman-compose -f server/compose.yml up

Or run ``make server-run`` to build and start the stack in the foreground with
persistent local data in the ``flownexus-timescaledb-data`` and
``flownexus-firmware-data`` volumes.

Connect a ``native_sim`` Zephyr Client
......................................

With the Zephyr toolchain configured (see :ref:`dev-setup`), build and start
the reference Lightweight M2M (LwM2M) client in ``devtools/zephyr/client``. On
``native_sim``, the client uses native simulator offloaded sockets so no
virtual network tap interface is required:

.. code-block:: console

   host:~/workspace/flownexus$ make run-native_sim ENDPOINT=my-device

``make run-native_sim`` builds the client with
``CONFIG_LWM2M_APP_AUTOSTART=y`` into ``devtools/zephyr/client/build-autostart``
and starts it, so it registers at boot and logs ``Registration complete``.
To choose the endpoint name at runtime instead, start the test build and use
the shell:

.. code-block:: console

   host:~/workspace/flownexus$ make build-native_sim
   host:~/workspace/flownexus$ devtools/zephyr/client/build/zephyr/zephyr.exe --uart_stdinout
   uart:~$ flownexus start my-device

The client registers against ``coap://127.0.0.1:5683``, Django automatically
reads Device Object ``/3``, and the device appears in the dashboard at
``http://localhost:8000``. See :doc:`/devices/zephyr_client` and
``devtools/zephyr/client/README.rst`` for sensor Send and Firmware Over-the-Air
(FOTA) shell commands.

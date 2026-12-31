.. image:: doc/source/_static/flownexus_logo_gray.svg

flownexus
=========

Open-source LwM2M platform for Zephyr devices. Devices talk LwM2M to an Eclipse
Leshan server; a Django backend stores telemetry in TimescaleDB, runs firmware
updates and device operations, and serves a fleet UI and a REST API.

.. image:: doc/source/_static/flownexus_screenshot.webp
   :alt: flownexus fleet UI, endpoint detail page

- **Runs locally:** the full stack with mock devices, Zephyr ``native_sim``
  or Renode, logs in VictoriaLogs, and the same tests as CI.
- **Deploys anywhere:** Ansible and Podman Quadlets on one Debian host, no
  cloud or SaaS dependency.
- **Extensible:** own Django apps mount at ``/apps/<slug>/`` without changes
  to flownexus; site-scoped REST API at ``/api/v1/``.
- **Device features:** LwM2M Send, Observe, Read, Write, Execute, Queue Mode,
  and firmware updates through MCUboot.

Quickstart
----------

Requires ``uv`` and Podman or Docker:

.. code-block:: console

   $ make run-mock

Open http://localhost:8000 and log in as ``admin`` / ``admin``.

Links
-----

- Documentation: https://docs.flownexus.org
- Website: https://flownexus.org
- Demo: https://dashboard.flownexus.org

flownexus is pre-1.0; interfaces can still change.

.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

flownexus Documentation
=======================

.. meta::
   :description: flownexus is an open-source Lightweight M2M (LwM2M) platform
      for Zephyr devices, with Leshan, Django, TimescaleDB, FOTA, a fleet UI,
      and a REST API.

flownexus is an open-source Lightweight M2M (LwM2M) platform for Zephyr
devices. It pairs an Eclipse Leshan LwM2M server with a Django backend, Celery
task queue, TimescaleDB database, Tabler web interface, and VictoriaLogs
observability stack, with no external cloud broker or SaaS dependencies.

.. mgram:: diagrams/architecture_stack.mgram
   :theme: diagrams/theme_stack.toml
   :caption: flownexus architecture stack (telemetry uplink on the highlighted left column, downlink in the middle; select documented components to open their guide)

Where to Start
--------------

Choose the section that matches your role:

- **Evaluate locally:** Start the mock stack or the containerized stack with
  Zephyr ``native_sim`` in :doc:`getting_started/quickstart`.
- **Connect devices and manage the fleet:** Review the supported LwM2M
  feature matrix in :doc:`devices/lwm2m_guide`, configure Kconfig in
  :doc:`devices/zephyr_client`, set up Firmware Over-the-Air (FOTA) updates
  in :doc:`devices/fota`, and manage Sites and roles in
  :doc:`devices/access_control`.
- **Operate a production server:** Deploy with Ansible and systemd Quadlets in
  :doc:`admin/deployment`, review measured single-host limits in
  :doc:`admin/sizing`, and inspect logs in :doc:`admin/observability`.
- **Secure your deployment:** Review the trust model in
  :doc:`security/overview`, device Public Key Infrastructure (PKI) and DTLS in
  :doc:`security/device_security`, firmware signing and mTLS delivery in
  :doc:`security/firmware_security`, and host hardening in
  :doc:`security/server_security`.
- **Contribute to flownexus:** Set up the test suites and release pipeline in
  :doc:`developer/setup_and_testing`, explore internal architecture in
  :doc:`developer/architecture`, and follow structured logging rules in
  :doc:`developer/logging`.
- **Look up specifications:** Find the API map, Leshan wire contract, built-in
  LwM2M objects, configuration knobs, and glossary under :doc:`reference/apis`
  and the Reference section.

.. toctree::
   :hidden:
   :caption: Getting Started

   getting_started/quickstart

.. toctree::
   :hidden:
   :caption: Devices & Fleet

   devices/lwm2m_guide
   devices/zephyr_client
   devices/fota
   devices/access_control
   devices/fleet_ui

.. toctree::
   :hidden:
   :caption: Server Administration

   admin/deployment
   admin/sizing
   admin/observability

.. toctree::
   :hidden:
   :caption: Security

   security/overview
   security/device_security
   security/firmware_security
   security/server_security

.. toctree::
   :hidden:
   :caption: Developer Guide

   developer/setup_and_testing
   developer/architecture
   developer/customer_apps
   developer/custom_lwm2m_objects
   developer/logging
   developer/translations

.. toctree::
   :hidden:
   :caption: Reference

   reference/apis
   reference/leshan_contract
   reference/lwm2m_objects
   reference/firmware_compatibility
   reference/configuration
   reference/limitations
   reference/glossary

.. toctree::
   :hidden:
   :caption: Presentations

   presentations/flownexus_overview

.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _lwm2m-zephyr:

Zephyr Client Setup
===================

.. meta::
   :description: Configure a Zephyr LwM2M 1.1 client for flownexus: required
      Kconfig options, Queue Mode settings, Object 5 firmware updates, and
      native_sim setup.

This page covers the Kconfig options and client conventions required to connect
a Zephyr Real-Time Operating System (RTOS) Lightweight M2M (LwM2M) client to
flownexus, plus the built-in ``native_sim`` reference application.

Required Kconfig Options
------------------------

Enable LwM2M 1.1, canonical Concise Binary Object Representation (CBOR), and
Sensor Measurement Lists (SenML) CBOR in your Zephyr application configuration
(``prj.conf``):

.. code-block:: kconfig
   :caption: Core LwM2M 1.1 and SenML CBOR configuration

   CONFIG_LWM2M=y
   CONFIG_LWM2M_VERSION_1_1=y
   CONFIG_ZCBOR=y
   CONFIG_ZCBOR_CANONICAL=y
   CONFIG_LWM2M_RW_SENML_CBOR_SUPPORT=y

   # Allow Leshan's longer registration location path
   CONFIG_COAP_EXTENDED_OPTIONS_LEN=y
   CONFIG_COAP_EXTENDED_OPTIONS_LEN_VALUE=40

For batched or cached time-series telemetry sent over Constrained Application
Protocol (CoAP) block-wise transfer, enable the Zephyr resource data cache and
block transfer (keeping total Send payload size within the 20 KB limit in
:ref:`lwm2m-matrix`):

.. code-block:: kconfig
   :caption: Cached Send and CoAP block-wise transfer options

   CONFIG_LWM2M_RESOURCE_DATA_CACHE_SUPPORT=y
   CONFIG_LWM2M_COAP_BLOCK_TRANSFER=y
   CONFIG_LWM2M_COAP_BLOCK_SIZE=512
   CONFIG_LWM2M_COAP_ENCODE_BUFFER_SIZE=4096

Queue Mode Configuration
------------------------

Enable Queue Mode for battery-powered endpoints that sleep between registration
updates (see :ref:`lwm2m-queue-mode`):

.. code-block:: kconfig
   :caption: Queue Mode with 10-minute registration lifetime

   CONFIG_LWM2M_QUEUE_MODE_ENABLED=y
   CONFIG_LWM2M_QUEUE_MODE_UPTIME=20
   CONFIG_LWM2M_RD_CLIENT_STOP_POLLING_AT_IDLE=y

   # Default lifetime in seconds (600 s = 10 minutes)
   CONFIG_LWM2M_ENGINE_DEFAULT_LIFETIME=600

See ``devtools/zephyr/client/overlay-queue.conf`` for a cellular profile using
a 30 s uptime window, 1-hour update period, and 24-hour registration lifetime.

Object 5 Firmware Update Requirements
-------------------------------------

Device firmware supporting Firmware Over-the-Air (FOTA) updates with flownexus
must expose LwM2M Object 5 in Pull mode over HTTP or HTTPS:

- **Package URI (``5/0/1``):** Accept full HTTP(S) URIs up to 255 characters
  unless your deployment sets ``FLOWNEXUS_FIRMWARE_RELATIVE_URI=true`` for
  legacy firmware (see :ref:`lwm2m-fota-uri`).
- **State and Result reporting (``5/0/3``, ``5/0/5``):** Report
  ``DOWNLOADING`` (``1``) while downloading, ``DOWNLOADED`` (``2``) when ready
  for ``5/0/2`` Execute, and ``5/0/5`` codes ``2–9`` on download or
  verification failure (see :ref:`ref-lwm2m-obj5`). Co-reporting ``5/0/5=0``
  (``DEFAULT``) alongside ``5/0/3`` is safe.
- **Completion reporting:** Expose the new version string in ``3/0/3`` (Device
  Firmware Version) after applying the update and send it after each boot (see
  :ref:`lwm2m-registration`). Set and send ``5/0/3=0`` (``IDLE``) with
  ``5/0/5=1`` (``SUCCESS``) once the image is confirmed (for example after
  ``boot_write_img_confirmed()``). See :ref:`lwm2m-fota-lifecycle` and :doc:`../reference/firmware_compatibility`.

Reference ``native_sim`` Client
-------------------------------

``devtools/zephyr/client`` provides a working Zephyr client that builds for
``native_sim/native/64`` using native simulator offloaded sockets (no virtual
network tap interface required) and for ``nucleo_h753zi`` with MCUboot. It
implements Object 3 (Device), Object 5 (Firmware Update, supporting both
``manual`` and ``auto`` HTTP Pull modes), and Internet Protocol for Smart
Objects (IPSO) Temperature (``3303``) and Humidity (``3304``).

See :ref:`quickstart-containers` to run it against a local container stack, and
``devtools/zephyr/client/README.rst`` for the complete shell command list and
overlay options.

External Resources
------------------

.. seealso::

   * `Zephyr LwM2M API <https://docs.zephyrproject.org/latest/connectivity/networking/api/lwm2m.html>`_
   * `Zephyr LwM2M Client Sample <https://docs.zephyrproject.org/latest/samples/net/lwm2m_client/README.html>`_
   * `Zephyr Native Sim Board <https://docs.zephyrproject.org/latest/boards/native/native_sim/doc/index.html>`_

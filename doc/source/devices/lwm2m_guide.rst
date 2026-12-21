.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _lwm2m-guide:

LwM2M Device Guide
==================

.. meta::
   :description: Supported LwM2M operations and limits in flownexus:
      registration, Send telemetry, Read, Write, Execute, Queue Mode, and
      Firmware Update over Object 5.

Device communication with Leshan follows the Open Mobile Alliance (OMA)
Lightweight M2M (LwM2M) v1.1.1 specifications (`LwM2M core specification
v1.1.1`_ and `LwM2M transport binding v1.1.1`_). This page documents the LwM2M
operations and constraints that flownexus implements.

.. _lwm2m-matrix:

Supported Operations and Limits
-------------------------------

.. list-table:: flownexus LwM2M Feature Matrix
   :header-rows: 1
   :widths: 26 16 58

   * - Feature
     - Status
     - flownexus Behavior
   * - Transport
     - Supported
     - Constrained Application Protocol (CoAP) over UDP on port ``5684/udp``
       with Datagram Transport Layer Security (DTLS) 1.2 in production
       (plaintext ``5683/udp`` for local development and migration).
   * - Datagram Transport Layer Security (DTLS)
     - Supported
     - Mutual X.509 authentication (ECDSA P-256) with DTLS 1.2 Connection ID
       (CID) and Common Name (CN) to endpoint binding (see
       :doc:`/security/device_security`).
   * - Registration (Register, Update, De-register)
     - Supported
     - Forwarded to Django; Django automatically reads Device Object ``/3``
       after each Register and dispatches queued downlink commands on Register
       and Update.
   * - LwM2M Send (Uplink)
     - Supported
     - Primary telemetry uplink, encoded as Sensor Measurement Lists (SenML)
       Concise Binary Object Representation (CBOR).
   * - LwM2M Observe
     - Not supported
     - Neither Leshan nor Django creates observations; devices must push values
       with LwM2M Send.
   * - Read (Downlink)
     - Partial
     - Django reads ``/3`` after registration and ``/5`` when reconciling
       ``AMBIGUOUS`` Firmware Over-the-Air (FOTA) commands. Arbitrary operator
       reads are not exposed.
   * - Write (Downlink)
     - Supported
     - Dispatched asynchronously via Celery with ``format=CBOR`` for single
       resources (any object instance ID, default ``0``).
   * - Execute (Downlink)
     - Supported
     - Dispatched asynchronously via Celery for execute resources (data type
       ``NONE``, for example ``5/0/2`` during FOTA).
   * - Firmware Update (Object 5)
     - Pull over HTTP(S)
     - Server writes ``5/0/1`` Package URI; device downloads the image over
       HTTP or HTTPS. CoAP block-wise firmware downloads are not supported.
   * - CoAP Block-Wise Transfer Cap
     - 20 KB
     - Raised from Californium's 8 KB default to 20 KB (20480 bytes). Payloads
       above 20 KB abort with CoAP ``4.13 Request Entity Too Large``.

.. mgram:: ../diagrams/device_lifecycle.mgram
   :caption: LwM2M registration, automatic Device read, Send telemetry, Queue Mode sleep, and downlink dispatch

.. _lwm2m-events:

Telemetry and Events via LwM2M Send
-----------------------------------

Devices report readings with LwM2M Send. Leshan forwards each Send to Django,
which stores every resource that matches a configured :term:`ResourceType` and
skips unknown resources without rejecting the payload (see
:ref:`ref-lwm2m-objects`).

To group correlated readings unambiguously into one :term:`Event` (for example,
temperature and humidity sampled at a fault condition), transmit them in a
single LwM2M Send:

- Django creates an ``Event`` whenever a Send contains more than one resource
  path or more than one timestamp.
- Individual resources within an ``Event`` retain their own timestamps, and the
  ``Event`` stores a separate timestamp in addition.
- Leshan rejects a Send with two values for the same path and identical
  timestamp with CoAP ``4.00`` (see :ref:`ref-ingest-api` for the Zephyr data
  cache one-second granularity caveat).

.. _lwm2m-queue-mode:

Queue Mode and Sleeping Devices
-------------------------------

Battery-powered cellular devices using Long-Term Evolution for Machines (LTE-M)
or Narrowband Internet of Things (NB-IoT) use UDP and LwM2M Queue Mode so the
device can sleep between transmissions without rebuilding a TCP session.

Because Leshan does not queue downlink commands while a device sleeps, Django
queues pending writes and executes and dispatches them when Leshan reports a
Register or Update event (see :ref:`dev-downlink` and
:ref:`ref-command-mapping`).

eDRX
....

Extended Discontinuous Reception (eDRX) allows a cellular device to wake up
periodically for downlink paging messages (see `Nordic DevZone eDRX analysis`_).
Setting the eDRX interval well below the Leshan command timeout (5 s) would
allow flownexus to reach endpoints on demand without waiting for the next
registration update.

.. warning::

   eDRX downlink dispatch is not yet implemented or tested. Configure endpoints
   to contact the server at defined update intervals; between those intervals,
   the endpoint sleeps and cannot be reached from the server.

.. _LwM2M core specification v1.1.1: https://www.openmobilealliance.org/release/LightweightM2M/V1_1_1-20190617-A/OMA-TS-LightweightM2M_Core-V1_1_1-20190617-A.pdf
.. _LwM2M transport binding v1.1.1: https://www.openmobilealliance.org/release/LightweightM2M/V1_1_1-20190617-A/OMA-TS-LightweightM2M_Transport-V1_1_1-20190617-A.pdf
.. _Nordic DevZone eDRX analysis: https://devzone.nordicsemi.com/nordic/nordic-blog/b/blog/posts/maximizing-battery-lifetime-in-cellular-iot-an-analysis-of-edrx-psm-and-as-rai

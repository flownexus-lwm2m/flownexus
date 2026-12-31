.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-limitations:

Scope and Limitations
=====================

.. meta::
   :description: Intentional non-goals, omitted Lightweight M2M (LwM2M)
      features, and known security and operational limitations of flownexus.

This page summarizes what flownexus intentionally omits and where current
operational boundaries lie. Each item links to the canonical section that
explains the rationale and details.

LwM2M Protocol and Devices
--------------------------

- **No LwM2M 1.1 Composite Observe:** Composite Observe combines several
  unrelated object or resource paths into one subscription and reports them in
  a single notification. flownexus supports single-resource and object-instance
  Observe only: object-instance Observe already groups related resources (such
  as ``/5/0`` during Firmware Over-the-Air (FOTA) updates), and LwM2M Send with
  Sensor Measurement Lists (SenML) Concise Binary Object Representation (CBOR)
  handles batched multi-sensor telemetry on sleeping devices. Threshold
  attributes (``gt``, ``lt``, ``st``) also do not map cleanly onto mixed
  resource types, and omitting Composite Observe keeps the observation model,
  API, and UI simple (see :ref:`lwm2m-observe`).
- **No CoAP block-wise firmware downloads:** FOTA uses HTTP or HTTPS Pull over
  Object 5 (``5/0/1`` Package URI); CoAP block-wise downloads are not supported
  (see :ref:`lwm2m-matrix`).
- **Read of one object instance or resource only:** An on-demand read covers one
  object instance or one resource. A whole object, a resource instance, and
  Composite Read are not supported (see :ref:`ref-public-api-read`).
- **No stored value from a write:** A confirmed write does not change the stored
  value: ``values/`` and the UI show the last value that the device reported.
  To update it, read the resource (see :doc:`public_api`).
- **No eDRX downlink dispatch:** Sleeping devices use LwM2M Queue Mode and
  receive queued downlinks on Register, Update, Send, or Notify (see
  :ref:`lwm2m-queue-mode`).
- **20 KB CoAP block-wise transfer cap:** Payloads above 20 KB abort with CoAP
  ``4.13 Request Entity Too Large`` (see :ref:`lwm2m-matrix`).
- **Untimestamped Send duplicates after NAT rebinding:** Constrained
  Application Protocol (CoAP) deduplicates retransmissions by peer address,
  UDP port, and message ID (RFC 7252). When a Datagram Transport Layer
  Security (DTLS) Connection ID (CID) session rebinds to a new UDP port across
  Network Address Translation (NAT), an untimestamped LwM2M Send
  retransmission arrives from the new port, bypasses CoAP deduplication, and
  receives a fresh Leshan receive timestamp, producing a duplicate history
  row. Devices that need strict deduplication under packet loss and NAT
  rebinding should include SenML timestamps (``bt``) so Django deduplicates on
  the natural primary key (see :ref:`ref-leshan-contract`).
- **No ingestion-source tag for mixed Send and Observe:** Enabling both
  periodic LwM2M Send and Observe on the same resource stores every delivery
  in ``history/`` without a column that distinguishes Send, notification, and
  initial post-reboot Observe reads (see :ref:`lwm2m-observe`).

Device and Firmware Security
----------------------------

- **No server-side certificate revocation list or automated renewal:** Device
  certificates do not expire, and Leshan accepts every valid certificate signed
  by the deployment Intermediate CA whose Common Name (CN) matches the endpoint
  name (see :ref:`sec-device-limits`).
- **No network bootstrap protocol:** LwM2M Bootstrap Server and Enrollment over
  Secure Transport (EST) are out of scope; enrollment runs over a trusted bench
  or factory link (see :ref:`sec-device-limits`).
- **Deployment-wide firmware download scope:** Any device with a valid
  certificate from the deployment Intermediate CA can fetch any concrete binary
  path it knows on the firmware host. Images are signed rather than encrypted
  (see :ref:`sec-fw-limits`).

Server and Operations
---------------------

- **Trusted private container network:** Leshan's command API (``:8080``) and
  Valkey (``:6379``) rely on private Podman network isolation and host firewall
  rules rather than per-service authentication (see :ref:`sec-boundaries`).
- **In-memory Leshan state:** Registrations and active CoAP observations live
  in Leshan memory. After a Leshan restart, devices re-register and Django
  re-establishes desired observations from PostgreSQL (see :ref:`lwm2m-observe`
  and :ref:`ref-leshan-contract`).

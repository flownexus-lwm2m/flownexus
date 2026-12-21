.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _sec-overview:

Security Overview
=================

.. meta::
   :description: flownexus security architecture across device Public Key
      Infrastructure (PKI), DTLS transport, firmware mTLS and signing, server
      hardening, and Role-Based Access Control (RBAC).

flownexus secures each deployment as an isolated, single-tenant installation.
Every installation owns its own host boundaries, secrets, and private Public
Key Infrastructure (PKI), with no shared cloud trust anchor between
deployments.

Security Layers
---------------

Each security domain has one canonical page in this documentation:

.. list-table:: flownexus Security Domains
   :header-rows: 1
   :widths: 24 44 32

   * - Domain
     - Scope
     - Canonical Page
   * - Device identity and transport
     - Two-tier deployment PKI, on-device key generation and Certificate
       Signing Request (CSR) provisioning (for example on Nordic nRF9160, plus
       ``native_sim`` for local testing), Datagram Transport Layer Security
       (DTLS) 1.2 with Connection ID (CID), and Common Name (CN) to endpoint
       binding.
     - :doc:`device_security`
   * - Firmware integrity and delivery
     - Separation of MCUboot image signing keys from the device PKI, mutual TLS
       (mTLS) on the firmware download host, and authenticated browser
       downloads.
     - :doc:`firmware_security`
   * - Host and service boundaries
     - Firewall rules, nginx edge controls, internal Leshan ingest token,
       production Django defaults, secret storage, and SSH log-access
       hardening.
     - :doc:`server_security`
   * - User and fleet access control
     - Site membership roles (Viewer, Operator, Admin, Global Admin), fleet UI
       flags, and Site API tokens.
     - :doc:`/devices/access_control`

Design Principles
-----------------

The security design follows five constraints tailored to battery-powered
cellular IoT fleets:

- **Per-deployment trust isolation:** Each installation operates its own
  offline Root Certificate Authority (CA) and Intermediate CA. Compromising
  one installation does not affect any other installation.
- **Hardware-bound device keys:** On hardware with secure key storage (for
  example a Nordic nRF9160 modem or a dedicated secure element), devices
  generate Elliptic Curve Digital Signature Algorithm (ECDSA) P-256 key pairs
  on-device so the private key never leaves hardware.
- **Independent signing and transport keys:** Firmware image signing keys for
  MCUboot are separate from the device PKI. Compromising the transport CA does
  not allow forging firmware images.
- **Fail-closed production defaults:** Production builds reject default
  secrets, wildcard host names, unauthenticated internal API calls, and
  unencrypted Constrained Application Protocol (CoAP) traffic once migration
  completes.
- **Bounded initial complexity:** Device certificates use non-expiring
  validity (``99991231235959Z``) to avoid field lockout from Real-Time Clock
  (RTC) drift or missed renewals. Automated certificate renewal and
  server-side revocation lists are explicitly deferred from the first release
  (see :ref:`sec-device-limits`).

.. _sec-key-ownership:

Key Ownership and HSM Custody
-----------------------------

Because the Root CA, Intermediate CA, and MCUboot signing keys never reside
on the production host, the fleet owner can hold all three keys in a dedicated
Hardware Security Module (HSM) without changing the flownexus architecture:

- **Guaranteed by fleet-owner keys:** Even if the production host is
  compromised or operated by a third party, nobody without those keys can
  enroll unauthorized devices or sign firmware accepted by MCUboot.
- **Remaining with the server operator:** Leshan terminates DTLS on the
  production host, where Django stores decrypted telemetry and dispatches
  downlink commands. Full operational confidentiality requires self-hosting
  the single-tenant server.

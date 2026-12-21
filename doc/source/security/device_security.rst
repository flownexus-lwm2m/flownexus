.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _sec-device:

Device Security
===============

.. meta::
   :description: flownexus device security architecture: two-tier deployment
      PKI, DTLS 1.2 with Connection ID, CN-to-endpoint binding, on-device key
      generation and CSR provisioning, and plaintext CoAP migration.

This page specifies how flownexus authenticates devices and encrypts
Lightweight M2M (LwM2M) traffic using a per-deployment Public Key
Infrastructure (PKI), Datagram Transport Layer Security (DTLS) 1.2, and X.509
device credentials.

.. _sec-device-pki:

Two-Tier Deployment PKI
-----------------------

Each installation operates an independent two-tier PKI. An offline Root
Certificate Authority (CA) signs one operational Intermediate CA, and the
Intermediate CA signs Leshan, the firmware download host, and every device in
that deployment.

.. mgram:: ../diagrams/device_pki_hierarchy.mgram
   :caption: Per-deployment two-tier PKI signing chain for servers and devices

Both devices and servers use the deployment Root CA as their single trust
anchor:

- Devices verify the Leshan DTLS server certificate and the firmware-host TLS
  certificate against the Root CA stored on the device.
- Leshan and nginx verify each device certificate chain against the same Root
  CA.

Certificate Profiles
....................

All certificates use X.509 v3 with Elliptic Curve Digital Signature Algorithm
(ECDSA) P-256 (``secp256r1``) keys and Subject Alternative Name (SAN) entries
where applicable, keeping handshake chains compact for constrained cellular
modems.

.. list-table:: Deployment PKI Certificate Profiles
   :header-rows: 1
   :widths: 18 22 20 20 20

   * - Entity
     - Subject / SAN
     - Extensions
     - Validity
     - Key Custody
   * - Root CA
     - ``CN=<deployment> Root CA``
     - ``CA:TRUE``, ``keyCertSign``
     - 20–30 years or ``99991231235959Z``
     - Offline storage
   * - Intermediate CA
     - ``CN=<deployment> Intermediate CA``
     - ``CA:TRUE``, ``pathLen:0``, ``keyCertSign``
     - ``99991231235959Z`` (no expiry)
     - Provisioning host
   * - Leshan server
     - ``CN`` and DNS SAN matching LwM2M host
     - ``serverAuth``
     - 1–5 years
     - Production host (``0600``)
   * - Firmware host
     - ``CN`` and DNS SAN matching firmware host
     - ``serverAuth``
     - 1–5 years
     - Production host (``0600``)
   * - Device client
     - ``CN=<endpoint>``
     - ``clientAuth``
     - ``99991231235959Z`` (no expiry)
     - Device secure storage (never exported)

Device certificates set ``NotAfter`` to ``99991231235959Z`` (RFC 5280
GeneralizedTime for no well-defined expiration date). Battery-powered cellular
devices stay in the field for years and can cold-boot without a synchronized
Real-Time Clock (RTC), so non-expiring certificates prevent fleet lockout and
remove the need for in-field certificate renewal. The Intermediate CA uses the
same ``NotAfter`` value: Leshan and nginx validate the full chain, so an
expired Intermediate CA would lock out every device it signed.

Key Custody Rules
.................

Separate private key storage by trust role:

- Keep the Root CA private key offline, away from the production server,
  provisioning host, and CI pipelines.
- Keep the Intermediate CA private key on the dedicated provisioning station,
  never on the production server or in GitHub repository secrets. Operators
  can store both CA keys in a Hardware Security Module (HSM) to retain full
  control over device enrollment (see :ref:`sec-key-ownership`).
- Deploy only the Leshan server key, firmware-host server key, server
  certificate chains, and Root CA public certificate to the production host
  under ``~flownexus/.config/flownexus/pki/`` (directory mode ``0700``, private
  keys mode ``0600``; see :ref:`sec-secrets`). Keep this directory host-local
  across deployments (like ``leshan.env`` and ``db.env``) and never store PKI
  keys in Git or GitHub repository secrets.
- For development or bench testing, keep CA keys in a local directory outside
  the repository (mode ``0700``/``0600``). Unit tests of ``devtools/pki.py``
  generate ephemeral certificates; Leshan tests, compose, E2E, and the
  native_sim client use the committed test-only PKI in ``devtools/test-pki/``,
  which must never be used outside local development and CI.
- Keep firmware image signing keys completely separate from this PKI (see
  :ref:`sec-fw-signing`).

.. _sec-device-dtls:

DTLS Transport and Identity Binding
-----------------------------------

Production LwM2M traffic runs over Constrained Application Protocol (CoAP)
with DTLS 1.2 on port ``5684/udp``:

- **Mutual X.509 authentication:** Both Leshan and the device present ECDSA
  P-256 certificate chains signed by the deployment Intermediate CA.
- **Cipher suites:** Use ``TLS_ECDHE_ECDSA_WITH_AES_128_CCM_8`` or
  ``TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256``, supported by Eclipse
  Californium in Leshan and Mbed TLS. The Nordic nRF9160 modem supports only the
  GCM suite.
- **Datagram size:** Leshan keeps DTLS datagrams below 1 kB, the limit of the
  nRF9160 modem, which does not support IP fragmentation. Larger CoAP payloads
  use block-wise transfer.
- **DTLS Connection ID (CID):** Enable RFC 9146 Connection ID on Leshan and
  the Zephyr client. Cellular Long-Term Evolution for Machines (LTE-M) and
  Narrowband IoT (NB-IoT) Network Address Translation (NAT) gateways frequently
  reassign device source ports during Queue Mode sleep intervals; CID lets both
  peers resume the existing DTLS session without a full handshake.

Endpoint Authorization
......................

Leshan binds each DTLS session to one :term:`Endpoint` identity during
registration:

1. Leshan verifies the device certificate chain up to the deployment Root CA
   and requires the ``clientAuth`` Extended Key Usage.
2. Leshan extracts the leaf certificate Common Name (CN) and compares it
   verbatim against the LwM2M ``ep`` registration query parameter.
3. If the chain is untrusted or ``CN`` does not equal ``ep``, Leshan rejects
   the handshake or returns CoAP ``4.03 Forbidden`` and forwards nothing to
   Django.

Use a hardware-derived, globally unique endpoint name such as
``urn:imei:<15-digit-imei>`` so the provisioning station can verify the
endpoint identity directly against the modem International Mobile Equipment
Identity (IMEI).

.. _sec-device-provisioning:

Device Provisioning and Reference Clients
-----------------------------------------

Factory or bench provisioning generates the device key pair on-device whenever
the target System-on-Chip (SoC), cellular modem, or secure element supports
it, so the private key never exists on the provisioning host.

The generic enrollment contract applies to any Zephyr target:

1. Determine a hardware-derived, globally unique endpoint name (for example
   ``urn:imei:<15-digit-imei>``).
2. Generate an ECDSA P-256 key pair on the device and export a PKCS#10
   Certificate Signing Request (CSR) with ``CN=<endpoint>``.
3. Verify the CSR subject format on the provisioning station and sign it with
   the Intermediate CA using the device client profile (``clientAuth``,
   ``NotAfter=99991231235959Z``).
4. Install the signed device certificate (and Intermediate CA certificate if
   required for full-chain presentation) plus the deployment Root CA
   certificate onto the device.
5. Boot the Zephyr application configured for ``5684/udp``, verify registration
   in the fleet UI, and confirm that the device can download a test image over
   mutual TLS (mTLS).

Because Leshan and the firmware download host both use server certificates
signed by the same deployment Intermediate CA, devices reuse one credential
set (Root CA, device certificate, and private key) for both LwM2M DTLS and
HTTPS Firmware Over-the-Air (FOTA) downloads (see :ref:`sec-fw-mtls`).

Example: Nordic nRF9160
.......................

As a hardware example, the `Waterlevel Monitor`_ repository implements
on-device certificate handling for the Nordic nRF9160 modem (modem firmware
v1.3.0 or newer for ``AT%KEYGEN``) over a trusted local link to the
provisioning station:

.. mgram:: ../diagrams/device_provisioning_ceremony.mgram
   :caption: Example bench provisioning ceremony on a Nordic nRF9160 with on-device key generation and CSR signing

1. Read the modem IMEI with ``AT+CGSN`` and form ``urn:imei:<15-digit-imei>``.
2. Generate the ECDSA P-256 key pair and PKCS#10 CSR inside the modem on a
   dedicated ``sec_tag``:

   .. code-block:: text

      AT%KEYGEN=<sec_tag>,2,0,"CN=urn:imei:123456789012345"

   The modem stores the private key internally and returns only the CSR.
3. Sign the CSR with the Intermediate CA and write the device certificate
   (plus the Intermediate CA if needed) and the deployment Root CA into the
   same ``sec_tag`` using ``AT%CMNG``.
4. Configure the Zephyr client with ``CONFIG_MODEM_KEY_MGMT=y`` so the modem
   offloads both LwM2M DTLS and HTTPS FOTA using that single ``sec_tag``.

Zephyr Client Configuration and ``native_sim``
..............................................

Enable LwM2M DTLS 1.2, X.509 certificate mode (Security Object ``/0/0/2`` set
to ``2``), and DTLS CID in the Zephyr client configuration (see
:doc:`/devices/zephyr_client` for core LwM2M options):

.. code-block:: kconfig
   :caption: Zephyr LwM2M DTLS 1.2 and Connection ID options

   CONFIG_LWM2M_DTLS_SUPPORT=y
   CONFIG_LWM2M_DTLS_CID=y
   CONFIG_LWM2M_PEER_PORT=5684
   CONFIG_LWM2M_TLS_SESSION_CACHING=y
   CONFIG_LWM2M_DNS_SUPPORT=y
   CONFIG_MBEDTLS_SSL_SERVER_NAME_INDICATION=y

Use a DNS host name in the LwM2M server URI (``coaps://lwm2m.example.com``).
The Zephyr LwM2M engine sets the TLS host name, and with it peer verification,
only for a resolved host name. With an IP literal such as
``coaps://192.0.2.1`` the client does not verify the server certificate, so
the reference client refuses to start with one, and with a plaintext
``coap://`` URI in a DTLS build.
With Server Name Indication (SNI) enabled, it also sends an empty
``server_name`` that Leshan drops. The firmware host needs SNI because nginx
rejects TLS handshakes without a matching ``server_name``.

Within the flownexus repository, the ``native_sim`` reference client
(``devtools/zephyr/client``) exercises this flow in software with Mbed TLS
using ``devtools/zephyr/client/overlay-dtls.conf`` for local development and
automated End-to-End (E2E) tests. That build compiles in the credential sets of
the test-only PKI (``devtools/test-pki/devices``) and selects one with the
``--pki-set=<set>`` command line option (default ``e2e-dtls-1``).
``devtools/zephyr/e2e/test_dtls.py`` covers registration with CID, Send and
downlink over DTLS, a CID session across a client source port change, the
rejected plaintext hijack, rejected device credentials, a device that rejects
an untrusted server, and FOTA over mutual TLS (mTLS). Hardware-specific credential storage (such
as nRF9160 ``sec_tag`` management) belongs in the device firmware repository
(for example `Waterlevel Monitor`_).

.. _sec-device-migration:

Plaintext Opt-In, Demo Mode, and Migration
------------------------------------------

Production deployments enforce DTLS by default while allowing an explicit
plaintext CoAP opt-in for evaluation instances (such as public demo servers),
fleet migration, and local development:

- **Production default:** ``FLOWNEXUS_ALLOW_PLAINTEXT_COAP`` is ``false``
  (Ansible ``flownexus_allow_plaintext_coap: false``). Leshan listens only on
  ``5684/udp`` (DTLS), and ``ufw`` blocks ``5683/udp``.
- **Dual-port opt-in (demo and migration):** Setting
  ``FLOWNEXUS_ALLOW_PLAINTEXT_COAP=true`` opens ``5683/udp`` alongside
  ``5684/udp``. During migration of deployed plaintext devices, reprovision
  devices to ``5684/udp``, confirm every endpoint registers over DTLS, and then
  disable ``5683/udp`` in Leshan and ``ufw``.
- **No transport downgrade or hijacking:** When both ports are active, Leshan
  and Django reject any plaintext ``5683/udp`` registration that claims the
  endpoint name of a device already authenticated over DTLS (``5684/udp``).
- **Fleet UI indicators:** Leshan reports each endpoint's transport security
  state (``dtls_x509`` or ``plaintext``) on registration. The fleet UI marks
  each device accordingly (encrypted badge vs. plaintext warning badge) and
  displays a persistent warning whenever plaintext CoAP is enabled so an
  insecure setting is not overlooked in production.
- **Reset to plaintext:** Django never downgrades an endpoint by itself. To let
  a device that lost its key register over plaintext again, an operator resets
  the record in a Django shell:
  ``Endpoint.objects.filter(endpoint="<name>").update(transport_security="plaintext")``.
  This needs ``FLOWNEXUS_ALLOW_PLAINTEXT_COAP=true``. Leshan refuses the
  plaintext registration until the old DTLS registration expires; restart
  ``flownexus-leshan`` to drop it at once.
- **Local development and testing:** Local mock stacks (``make run-mock``) and
  E2E test suites enable ``FLOWNEXUS_ALLOW_PLAINTEXT_COAP=true`` for non-DTLS
  tests and use the committed test-only PKI in ``devtools/test-pki/`` for DTLS
  tests.

.. _sec-device-limits:

Known Limitations and Deferred Scope
------------------------------------

The first release of device security deliberately omits three capabilities to
keep field operation and provisioning bounded:

- **No server-side revocation list:** Leshan accepts every valid certificate
  signed by the deployment Intermediate CA whose ``CN`` matches ``ep``.
  Revoking a lost or compromised device requires a future server-side endpoint
  denylist or revocation check in Django and Leshan.
- **No automated certificate renewal:** Device certificates do not expire.
  Replacing a device key requires reprovisioning the device. Without
  revocation, a compromised Intermediate CA stays trusted until the deployment
  moves to a new Root CA, which requires reprovisioning every device. Use
  ``devtools/pki.py issue-intermediate`` only for a planned rollover.
- **No network bootstrap protocol:** Enrollment runs over a trusted bench or
  factory link (for example via ``AT%KEYGEN`` and ``AT%CMNG`` on an nRF9160).
  LwM2M Bootstrap Server and Enrollment over Secure Transport (EST) are
  currently out of scope.

.. _Waterlevel Monitor: https://github.com/flownexus-lwm2m/waterlevel_monitor

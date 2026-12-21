.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _sec-firmware:

Firmware Security
=================

.. meta::
   :description: flownexus firmware security: separate MCUboot image signing
      keys, mutual TLS (mTLS) firmware downloads on the firmware host,
      constrained modem TLS limits, and authenticated browser downloads.

flownexus separates firmware image authenticity from download authorization by
using two independent trust chains: MCUboot image signing keys protect binary
integrity on the device, while the deployment device Public Key Infrastructure
(PKI) restricts HTTPS downloads to authorized devices.

.. mgram:: ../diagrams/firmware_trust_flow.mgram
   :caption: Independent trust chains for MCUboot image signing and mTLS firmware delivery

.. _sec-fw-signing:

Firmware Image Signing
----------------------

Firmware images are signed offline during the build or release process before
an administrator uploads them to Django:

- **Key separation:** MCUboot signing keys (Elliptic Curve Digital Signature
  Algorithm (ECDSA) P-256 or RSA-2048) are completely independent of the
  deployment device PKI (see :ref:`sec-device-pki`). Never store the MCUboot
  private signing key on the production host or reuse a Certificate Authority
  (CA) key for image signing.
- **On-device enforcement:** The MCUboot bootloader embeds only the public
  signing key and verifies the image signature before swapping slots. Unsigned
  or tampered binaries fail verification on the device regardless of transport
  security.
- **Rollback and downgrade policy:** MCUboot test-swap images revert
  automatically if the new firmware does not call
  ``boot_write_img_confirmed()``. flownexus allows operators to roll out older
  firmware versions; enforcing downgrade protection is the bootloader's
  responsibility (for example via MCUboot security counters). On the server,
  flownexus checks the reported ``3/0/3`` version after reboot and logs a
  ``fota.reverted_after_success`` audit event if a confirmed image unexpectedly
  reverts (see :ref:`lwm2m-fota-failures`).
- **Role separation:** Only Global Admins upload or delete firmware binaries in
  Django, while Operators and Site Admins start rollouts (see
  :doc:`/devices/access_control`).

.. _sec-fw-mtls:

Authenticated Firmware Downloads (mTLS)
---------------------------------------

The dedicated firmware host (``flownexus_fw_host``) restricts HTTPS downloads
to devices holding a valid certificate from the deployment device PKI:

- **Client certificate verification:** nginx enables mutual TLS (mTLS)
  (``ssl_verify_client on``, ``ssl_verify_depth 2``) against the deployment
  Root CA. Devices send their certificate chain (device certificate and
  Intermediate CA). nginx answers requests without a valid device certificate
  with HTTP ``400``, so such clients cannot probe or fetch files under
  ``/binaries/``.
- **Private server certificate and single credential set:**
  ``flownexus_fw_host`` presents an ECDSA P-256 server certificate signed by
  the same deployment Intermediate CA as Leshan. Devices reuse a single
  credential set (for example one ``sec_tag`` on a Nordic nRF9160 modem
  containing the Root CA, device certificate chain, and private key) for both
  Lightweight M2M (LwM2M) Datagram Transport Layer Security (DTLS) and HTTPS
  Firmware Over-the-Air (FOTA) downloads, with no dependency on public CA root
  rotations.
- **Browser downloads via Django:** Browsers do not carry device client
  certificates or trust the private deployment CA. Direct download links in the
  fleet UI route through an authenticated Django view instead of pointing
  browsers to ``flownexus_fw_host``.
- **Constrained TLS buffer limits:** nginx keeps ``ssl_buffer_size 1370``,
  disables HTTP/2, and disables gzip on ``flownexus_fw_host`` so TLS records
  stay within tight embedded receive buffers (for example the 2048-byte TLS
  buffer on the Nordic nRF9160 modem). Compact ECDSA P-256 certificate chains
  keep handshake records inside that limit.
- **Package URI and Queue Mode compatibility:** Authenticating at the TLS layer
  adds no query tokens to the ``5/0/1`` Package URI, so URIs stay within the
  255-character LwM2M limit and remain valid across long Queue Mode sleep
  intervals without expiry (see :ref:`lwm2m-fota-uri`).
- **Evaluation opt-out:** Production enforces mTLS by default
  (``flownexus_fw_require_mtls: true``). Evaluation or demo deployments that
  permit unprovisioned test devices can set
  ``flownexus_fw_require_mtls: false`` so ``flownexus_fw_host`` uses a public
  Let's Encrypt certificate without mTLS; when disabled, the fleet UI displays
  a warning so the setting is not overlooked in production.

.. _sec-fw-limits:

Known Limitations
-----------------

The mTLS download model has three scope boundaries:

- **Deployment-wide download scope:** Any device with a valid certificate from
  the deployment Intermediate CA can fetch any concrete binary path it knows on
  ``flownexus_fw_host``. Per-rollout or per-device binary authorization is not
  enforced at nginx.
- **No Extended Key Usage (EKU) check at nginx:** nginx accepts a client
  certificate without an EKU extension, because OpenSSL treats it as
  unrestricted. Leshan requires ``clientAuth``. ``devtools/pki.py`` always
  sets ``clientAuth`` on device certificates and ``serverAuth`` on server
  certificates, so only certificates issued outside ``pki.py`` by the
  deployment Intermediate CA are affected. nginx rejects a
  ``serverAuth``-only certificate.
- **No binary encryption at rest or in transit beyond TLS:** Directory listings
  stay disabled (``try_files $uri =404``), and mTLS protects binaries in
  transit, while firmware images themselves are signed rather than encrypted.

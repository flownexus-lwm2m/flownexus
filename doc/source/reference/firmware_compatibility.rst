.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-firmware-compatibility:

Firmware Compatibility
======================

.. meta::
   :description: Versioned log of breaking, operational, and deprecated server
      changes that affect Lightweight M2M (LwM2M) device firmware.

This log lists flownexus server changes that require a Lightweight M2M (LwM2M)
device firmware update or a deployment configuration change, newest version
first. For the full Firmware Over-the-Air (FOTA) protocol, see
:doc:`../devices/fota`.

.. list-table:: Firmware Compatibility Log
   :header-rows: 1
   :widths: 14 36 50

   * - Version
     - Change
     - Impact and required action
   * - ``v0.12.0``
     - **Breaking:** Require ``5/0/5=1`` confirmation after reboot
       (:ref:`lwm2m-fota-lifecycle`).
     - Firmware that only updates ``3/0/3`` stays in ``VERIFYING`` until the
       24 h deadline expires and fails, blocking new updates until expiry or
       cancel. After confirming the image, expose the target ``3/0/3`` and set
       and send ``5/0/3=0`` with ``5/0/5=1`` (keep ``5/0/5=1`` set in Object 5
       for registration-update reconciliation).
   * - ``v0.12.0``
     - **Operational:** Enforce per-status FOTA inactivity deadlines
       (:ref:`lwm2m-fota-failures`).
     - Stuck updates fail after a final ``/5`` or ``/3`` read (15 min
       ``URI_SENT``, 1 h ``DOWNLOADING``/``DOWNLOADED``/``UPDATING``, 24 h
       ``VERIFYING``; ``PENDING`` has no deadline; Queue Mode uses at least
       ``2 × lifetime``). Tune ``FLOWNEXUS_FOTA_TIMEOUT_*_SECONDS`` for slow
       links; repeated identical states do not reset the deadline.
   * - ``v0.12.0``
     - **Operational:** Configurable Queue Mode awake window and dispatch on
       LwM2M ``Send`` (:ref:`ref-config-env`).
     - Queue Mode devices with a receive window shorter than the server window
       (default 93 s) get ``504`` timeouts (``AMBIGUOUS`` FOTA commands or
       burned write retries) instead of ``503`` (``QUEUED``). Set
       ``FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS`` identically in Django and Leshan
       to at most the shortest device receive window.
   * - ``v0.3.0``
     - **Deprecated:** Relative Package URIs in ``5/0/1``
       (:ref:`lwm2m-fota-uri`).
     - ``FLOWNEXUS_FIRMWARE_RELATIVE_URI=true`` (sending ``/binaries/...``) is
       a legacy fallback; removal is not scheduled. Parse full ``http(s)://``
       URIs up to 255 characters in ``5/0/1``.

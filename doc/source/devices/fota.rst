.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _lwm2m-fota:

Firmware Updates (FOTA)
=======================

.. meta::
   :description: Firmware Over-the-Air (FOTA) updates in flownexus: upload
      binaries, set Package URIs, track Object 5 state, and confirm MCUboot
      images on Zephyr devices.

flownexus implements Firmware Over-the-Air (FOTA) updates over Lightweight M2M
(LwM2M) Object 5 (Firmware Update) using Pull mode over HTTP or HTTPS. The
server writes the download link to ``5/0/1`` (Package URI), and the device
fetches the binary over HTTP(S). Constrained Application Protocol (CoAP)
block-wise firmware downloads are not supported.

.. _lwm2m-fota-uri:

Package URI and Binary Constraints
----------------------------------

flownexus constructs the ``5/0/1`` Package URI from ``MEDIA_URL`` (default
``/binaries/``) and ``FIRMWARE_BASE_URL`` (see :ref:`ref-config-env`):

- **Absolute URI (production default):** When ``FIRMWARE_BASE_URL`` is set (for
  example ``https://fw.flownexus.org`` via Ansible, or
  ``http://127.0.0.1:<port>`` in End-to-End (E2E) tests), Django sends an
  absolute URI such as ``https://fw.flownexus.org/binaries/v1.2.0.bin`` and
  renders direct download links on the dashboard.
- **Relative URI (legacy firmware):** When ``FIRMWARE_BASE_URL`` is empty (set
  ``FLOWNEXUS_FIRMWARE_RELATIVE_URI=true`` in GitHub variables; also the
  default in ``server/compose.yml``), Django sends a relative path such as
  ``/binaries/v1.2.0.bin`` for firmware that hardcodes the host name.

flownexus enforces four constraints on firmware binaries and updates:

- ``FIRMWARE_BASE_URL`` is deployment-wide, so all devices on one server must
  use the same URI format.
- The resolved Package URI must not exceed 255 characters (LwM2M ``5/0/1``
  limit).
- Uploaded firmware binaries must be at most 1 MB.
- Each device can have at most one active firmware update at a time.

.. _lwm2m-fota-versions:

Firmware Versions
-----------------

The version of an uploaded image must match the ``3/0/3`` (Firmware Version)
that the device reports after the update. The comparison ignores case and
treats ``_`` and ``-`` as equal. The fleet UI sorts versions and calls the
highest version the newest. Use one of these formats:

- ``[v]MAJOR[.MINOR[.PATCH[.TWEAK]]]``, for example ``v1.2.3``. A missing
  component counts as ``0``.
- A prerelease after ``-``, for example ``v1.2.3-rc1``. A prerelease sorts
  before its release. Digit runs compare as numbers (``rc2`` before ``rc10``),
  and digits sort before letters.
- A numeric build after ``+``, for example ``1.2.3+4`` (the Zephyr and MCUboot
  tweak number). It sorts as the fourth component. Non-numeric build metadata
  has no effect on the order.
- ``git describe`` output, for example ``v1.2.3-5-gabc1234`` or
  ``v1.2.3-5-gabc1234-dirty``. It sorts after its tag by commit count, and a
  ``-dirty`` build sorts after its clean build. The commit hash has no effect
  on the order.

A version in another format sorts before all versions in these formats, in
lexical order.

.. _lwm2m-fota-lifecycle:

Update Lifecycle
----------------

The end-to-end sequence follows the `LwM2M core specification v1.1.1`_ (*E.6
LwM2M Object: Firmware Update*):

.. mgram:: ../diagrams/fota_sequence.mgram
   :caption: End-to-end FOTA sequence with server update phases

flownexus tracks each update's progress separately from the device's own
Object 5 state and result codes (see :ref:`ref-lwm2m-obj5`). Because LwM2M
Object 5 resets to idle after a reboot, the server adds states for queued
delivery, sent URIs, and final outcomes.

.. mgram:: ../diagrams/fota_state_machine.mgram
   :caption: Server firmware update state machine

.. list-table:: Server Update States
   :header-rows: 1
   :widths: 22 78

   * - Status
     - Meaning
   * - ``PENDING``
     - Django created the update and queued the ``5/0/1`` write.
   * - ``URI_SENT``
     - Device confirmed the ``5/0/1`` write.
   * - ``DOWNLOADING``
     - Device reported ``5/0/3=1``.
   * - ``DOWNLOADED``
     - Device reported ``5/0/3=2`` and Django queued ``5/0/2`` Execute.
   * - ``UPDATING``
     - Device confirmed ``5/0/2`` or reported ``5/0/3=3``.
   * - ``SUCCEEDED``
     - Device confirmed with ``5/0/5=1`` or post-reboot ``3/0/3`` match.
   * - ``FAILED``
     - Device reported ``5/0/5`` error (``2–9``), ``5/0/3=0`` during download,
       ``3/0/3`` mismatch, or a FOTA command failed.
   * - ``CANCELLED``
     - Operator cancelled the update.

Normal Progression
..................

1. An operator starts an update. The server creates it in ``PENDING`` and
   queues a ``5/0/1`` write.
2. When the device confirms ``5/0/1``, status advances to ``URI_SENT``.
3. The device downloads the binary over HTTP(S) and reports ``5/0/3=1``
   (``DOWNLOADING``). Co-reporting ``5/0/5=0`` (``DEFAULT``) with ``5/0/3``
   does not abort the update.
4. When the download finishes, the device reports ``5/0/3=2`` (``DOWNLOADED``).
   The server queues a single ``5/0/2`` (Update) execute command (repeated
   ``DOWNLOADED`` reports do not create duplicates).
5. When the device confirms ``5/0/2`` or reports ``5/0/3=3`` (``UPDATING``),
   status advances to ``UPDATING``, and the device applies the image and
   reboots.
6. flownexus marks the update ``SUCCEEDED`` through either supported completion
   path:

   - The device reports ``5/0/5=1`` (``SUCCESS``) while status is ``URI_SENT``,
     ``DOWNLOADED``, or ``UPDATING`` (ignored in ``PENDING`` and
     ``DOWNLOADING``).
   - The device re-registers after reboot, the server reads Object 3 (``/3``),
     and resource ``3/0/3`` (Firmware Version) matches the uploaded firmware
     version (case-insensitive, treating ``_`` and ``-`` as equivalent). This
     path covers Zephyr and MCUboot clients that reset Object 5 on reboot.

.. _lwm2m-fota-failures:

Failure Handling, Cancellation, and Timeouts
--------------------------------------------

flownexus marks the update ``FAILED`` and records the reason in three
device-reported failure cases:

- The device reports ``5/0/5`` in ``2–9`` once ``5/0/1`` is in flight or
  confirmed (including while status is ``PENDING``). While ``5/0/1`` is still
  queued or ambiguous, the server ignores ``5/0/5`` in ``2–9`` so stale result
  codes from earlier updates do not abort a new update.
- The device reports ``5/0/3=0`` (``IDLE``) while status is ``DOWNLOADING``, or
  while status is ``DOWNLOADED`` before ``5/0/2`` is sent.
- The device reports a mismatched ``3/0/3`` version on the post-reboot ``/3``
  read.

When no update is active, the server still records valid Object 5 reports in
device history.

An operator can cancel an active update at any time. Cancellation sets status
to ``CANCELLED`` and aborts pending server commands without altering device
history.

Command errors and timeouts during FOTA follow :ref:`ref-command-mapping`:
offline or sleeping devices keep ``5/0/1`` and ``5/0/2`` queued without burning
retries, while timeouts mark either command ``AMBIGUOUS`` and trigger a
``GET /5`` read to reconcile device state instead of blind retries.

Testing FOTA Locally
--------------------

Three local test levels cover FOTA without hardware:

- **Mock stack:** Start ``make run-mock`` (see :ref:`quickstart-mock`), upload
  a binary in the dashboard, and trigger an update on a mock device such as
  ``urn:imei:1``. The mock simulator fetches the binary from Django, steps
  through Object 5 states, and reports the new version.
- **native_sim E2E:** Supports ``manual`` mode (shell-driven fault injection)
  and ``auto`` mode (HTTP ``GET`` downloads with optional network fault
  injection). See ``devtools/zephyr/e2e/README.rst``.
- **Tier-2 Renode + MCUboot:** Runs real MCUboot RSA-2048 swap, signature
  rejection, and unconfirmed-image rollback on emulated ``nucleo_h753zi`` (see
  :ref:`dev-testing`).

.. _LwM2M core specification v1.1.1: https://www.openmobilealliance.org/release/LightweightM2M/V1_1_1-20190617-A/OMA-TS-LightweightM2M_Core-V1_1_1-20190617-A.pdf

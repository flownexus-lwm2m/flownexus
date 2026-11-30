Over-the-Air Updates
====================

flownexus implements Over-the-Air (OTA) firmware updates over Lightweight M2M
(LwM2M) Object 5 (Firmware Update) using Pull mode over HTTP(S). The server
writes the firmware download link to resource ``5/0/1`` (Package Uniform
Resource Identifier (URI)), and the device downloads the binary over HTTP(S).
Constrained Application Protocol (CoAP) blockwise firmware downloads are not
supported.

The ``native_sim`` end-to-end (E2E) client supports both a ``manual`` mode for
deterministic protocol fault injection and an ``auto`` mode that performs an
HTTP GET from Django's ``/binaries/`` endpoint, as documented in
``devtools/zephyr/e2e/README.rst``.

Package URI Configuration
-------------------------

flownexus builds the ``5/0/1`` Package URI from ``MEDIA_URL`` (default
``/binaries/``) and the optional ``FIRMWARE_BASE_URL`` environment variable:

- When ``FIRMWARE_BASE_URL`` is set (for example ``https://fw.flownexus.org``
  in production or ``http://127.0.0.1:<port>`` in E2E), flownexus sends an
  absolute URI such as ``https://fw.flownexus.org/binaries/v1.2.0.bin``.
- When ``FIRMWARE_BASE_URL`` is empty, flownexus sends a relative path such as
  ``/binaries/v1.2.0.bin`` for legacy firmware that hardcodes the host name.

The setting is deployment-wide (all devices on one server receive the same URI
format), and the resolved URI must not exceed 255 characters (LwM2M ``5/0/1``
limit).

Update Process
--------------

The update process follows the `LwM2M core specification v1.1.1`_ (*E.6 LwM2M
Object: Firmware Update*):

.. mgram:: ../diagrams/fota_state_machine.mgram
   :caption: Server lifecycle state machine for FirmwareUpdate.status

1. An operator or API client starts a ``FirmwareUpdate``. Django atomically
   creates the update in status ``PENDING``, queues a ``5/0/1`` write
   operation, and schedules dispatch on commit. At most one active update can
   exist per endpoint (enforced by a database unique constraint).
2. When the device confirms ``5/0/1``, status advances to ``URI_SENT``.
3. The device downloads the binary over HTTP(S) and reports ``5/0/3=1``
   (``DOWNLOADING``). Co-reporting ``5/0/5=0`` (``DEFAULT``) with ``5/0/3``
   does not abort the update.
4. When the download finishes, the device reports ``5/0/3=2`` (``DOWNLOADED``).
   Django creates one ``5/0/2`` (Update) execute operation (idempotent across
   repeated ``DOWNLOADED`` reports) and dispatches it on commit.
5. When the device confirms ``5/0/2`` or reports ``5/0/3=3`` (``UPDATING``),
   status advances to ``UPDATING``, and the device applies the image and
   reboots.
6. flownexus marks the update ``SUCCEEDED`` through either supported completion
   path:

   - The device reports ``5/0/5=1`` (``SUCCESS``) while status is ``URI_SENT``,
     ``DOWNLOADED``, or ``UPDATING`` (ignored in ``PENDING`` and
     ``DOWNLOADING``).
   - The device re-registers after reboot, Django reads Object 3 (``/3``), and
     resource ``3/0/3`` (Firmware Version) matches the target
     ``Firmware.version`` (normalized for ``_`` vs ``-`` and case). This path
     covers Zephyr and MCUboot clients that reset Object 5 on reboot.

flownexus marks the update ``FAILED`` and records ``failure_reason`` in three
failure cases:

- The device reports ``5/0/5`` in ``2–9`` once ``5/0/1`` is ``SENDING`` or
  confirmed (including while status is ``PENDING``); Django ignores ``5/0/5``
  in ``2–9`` while ``5/0/1`` is ``QUEUED`` or ``AMBIGUOUS``.
- The device reports ``5/0/3=0`` (``IDLE``) while status is ``DOWNLOADING``, or
  while status is ``DOWNLOADED`` before ``5/0/2`` is sent.
- The device reports a mismatched ``3/0/3`` version on the post-reboot ``/3``
  read.

When no update is active, Django still stores valid Object 5 reports as
``Resource`` history and responds with HTTP ``201``.

An operator can cancel an active update at any time. Cancellation sets status
to ``CANCELLED`` and cancels pending server-side operations without altering
raw device-reported telemetry.

Server Lifecycle Status vs. Device Object 5 State
-------------------------------------------------

``FirmwareUpdate`` separates server orchestration ``status`` from raw
device-reported ``state`` (``5/0/3``) and ``result`` (``5/0/5``).

.. list-table:: Server Lifecycle Status (``FirmwareUpdate.status``)
   :header-rows: 1

   * - Status
     - Meaning
   * - ``PENDING``
     - Django created the update and queued the ``5/0/1`` write
   * - ``URI_SENT``
     - Device confirmed ``5/0/1``
   * - ``DOWNLOADING``
     - Device reported ``5/0/3=1``
   * - ``DOWNLOADED``
     - Device reported ``5/0/3=2`` and Django queued ``5/0/2``
   * - ``UPDATING``
     - Device confirmed ``5/0/2`` or reported ``5/0/3=3``
   * - ``SUCCEEDED``
     - Device confirmed with ``5/0/5=1`` or post-reboot ``3/0/3`` match
   * - ``FAILED``
     - Device reported ``5/0/5`` error (``2–9``), ``5/0/3=0`` during download,
       ``3/0/3`` mismatch, or command failed
   * - ``CANCELLED``
     - Operator cancelled the update

.. list-table:: Device States (``5/0/3``)
   :header-rows: 1

   * - State
     - Description
   * - ``STATE_IDLE`` (0)
     - Device is idle
   * - ``STATE_DOWNLOADING`` (1)
     - Device is downloading
   * - ``STATE_DOWNLOADED`` (2)
     - Device finished the download
   * - ``STATE_UPDATING`` (3)
     - Device is updating

.. list-table:: Device Result Codes (``5/0/5``)
   :header-rows: 1

   * - Result
     - Description
   * - ``RESULT_DEFAULT`` (0)
     - Default / in progress
   * - ``RESULT_SUCCESS`` (1)
     - Update succeeded
   * - ``RESULT_NO_STORAGE`` (2)
     - No storage available
   * - ``RESULT_OUT_OF_MEM`` (3)
     - Out of memory
   * - ``RESULT_CONNECTION_LOST`` (4)
     - Connection lost
   * - ``RESULT_INTEGRITY_FAILED`` (5)
     - Integrity check failed
   * - ``RESULT_UNSUP_FW`` (6)
     - Unsupported firmware
   * - ``RESULT_INVALID_URI`` (7)
     - Invalid URI provided
   * - ``RESULT_UPDATE_FAILED`` (8)
     - Update failed
   * - ``RESULT_UNSUP_PROTO`` (9)
     - Unsupported protocol

Timeouts and Offline Devices
----------------------------

Django handles command errors and timeouts during an update as follows:

- ``404`` (unregistered) and ``503`` (sleeping or queue mode) leave the
  operation ``QUEUED`` without incrementing ``transmit_counter``; dispatch
  resumes on the next registration or update.
- ``504`` (gateway timeout) or a client read timeout on ``5/0/1`` or ``5/0/2``
  marks the operation ``AMBIGUOUS`` instead of retrying blindly. Django reads
  ``GET /api/clients/{ep}/5`` (immediately and on reconnect) and re-queues
  the operation only if the device state proves the command did not take effect.

Testing with Mock Simulation
----------------------------

You can test the OTA process without hardware or a Leshan server by using the
integrated mock environment:

1. Start the mock environment with ``make run-mock``.
2. Upload a firmware file in the dashboard.
3. Select a mock device (for example ``urn:imei:1``) and start an update.

The mock simulator fetches the binary from Django, steps through Object 5
states, and reports the new firmware version back to Django.

.. _LwM2M core specification v1.1.1: https://www.openmobilealliance.org/release/LightweightM2M/V1_1_1-20190617-A/OMA-TS-LightweightM2M_Core-V1_1_1-20190617-A.pdf

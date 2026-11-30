.. _firmware_setup:

Firmware Setup
==============

LwM2M Version
-------------

The Leshan gateway uses LwM2M version 1.1. Enable this version in the Zephyr
LwM2M client:

.. code-block:: kconfig
   :caption: Enable LwM2M version 1.1 in Zephyr

   CONFIG_LWM2M_VERSION_1_1=y


LwM2M Transport Format
----------------------

.. code-block:: kconfig
   :caption: Enable CBOR Format

   CONFIG_ZCBOR=y
   CONFIG_ZCBOR_CANONICAL=y


LwM2M SenML Format
------------------

flownexus ingests LwM2M Send payloads encoded as SenML CBOR:

.. code-block:: kconfig
   :caption: Enable SenML CBOR in Zephyr

   CONFIG_LWM2M_RW_SENML_CBOR_SUPPORT=y


Over-the-Air Firmware Updates (Object 5)
----------------------------------------

Device firmware that supports OTA updates with flownexus must expose LwM2M
Object 5 (Firmware Update) in Pull mode over HTTP(S):

- **Package URI (``5/0/1``)**: Accept either an absolute HTTP(S) URI (when
  ``FIRMWARE_BASE_URL`` is set on the server) or a relative ``/binaries/...``
  path (when ``FIRMWARE_BASE_URL`` is empty).
- **State and Result reporting (``5/0/3``, ``5/0/5``)**: Report
  ``DOWNLOADING`` (1) while downloading and ``DOWNLOADED`` (2) when ready to
  apply. Co-reporting ``5/0/5=0`` (``DEFAULT``) alongside ``5/0/3`` is safe.
  Report ``5/0/5`` codes ``2..9`` on download or verification failure.
- **Completion reporting**: flownexus accepts either of two completion paths:

  1. Report ``5/0/5=1`` (``SUCCESS``) after applying the update.
  2. Reset Object 5 on reboot and expose the new version string in ``3/0/3``
     (Device Firmware Version). On re-registration, flownexus reads ``/3`` and
     compares ``3/0/3`` against the uploaded ``Firmware.version`` (ignoring
     case and treating ``_`` and ``-`` as equivalent).

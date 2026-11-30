.. _firmware_setup:

Firmware Setup
==============

This page lists the Zephyr Lightweight M2M (LwM2M) configuration options and
Object 5 requirements for devices connecting to flownexus.

LwM2M Version
-------------

The Leshan gateway uses LwM2M version 1.1. Enable this version in the Zephyr
LwM2M client:

.. code-block:: kconfig
   :caption: Enable LwM2M version 1.1 in Zephyr

   CONFIG_LWM2M_VERSION_1_1=y


LwM2M Transport Format
----------------------

Enable Concise Binary Object Representation (CBOR) encoding in Zephyr:

.. code-block:: kconfig
   :caption: Enable CBOR Format

   CONFIG_ZCBOR=y
   CONFIG_ZCBOR_CANONICAL=y


LwM2M SenML Format
------------------

flownexus ingests LwM2M Send payloads encoded as Sensor Measurement Lists
(SenML) CBOR:

.. code-block:: kconfig
   :caption: Enable SenML CBOR in Zephyr

   CONFIG_LWM2M_RW_SENML_CBOR_SUPPORT=y


Over-the-Air Firmware Updates (Object 5)
----------------------------------------

Device firmware that supports Over-the-Air (OTA) updates with flownexus must
expose LwM2M Object 5 (Firmware Update) in Pull mode over HTTP(S):

- **Package Uniform Resource Identifier (URI) (``5/0/1``):** New firmware
  should accept full HTTP(S) URIs up to 255 characters. ``FIRMWARE_BASE_URL``
  is a server-wide setting, so all devices on one server receive the same URI
  format: either an absolute HTTP(S) URI such as
  ``https://fw.example.org/binaries/app.bin`` (when ``FIRMWARE_BASE_URL`` is
  set, the default in Ansible deployments) or a relative ``/binaries/...`` path
  (when ``FIRMWARE_BASE_URL`` is left empty for legacy firmware that hardcodes
  the host name).
- **State and Result reporting (``5/0/3``, ``5/0/5``):** Firmware must report
  ``DOWNLOADING`` (1) while downloading, ``DOWNLOADED`` (2) when ready to
  apply, and ``5/0/5`` codes ``2–9`` on download or verification failure.
  Co-reporting ``5/0/5=0`` (``DEFAULT``) alongside ``5/0/3`` is safe.
- **Completion reporting:** Firmware must use one of two completion paths
  accepted by flownexus:

  1. Report ``5/0/5=1`` (``SUCCESS``) after applying the update.
  2. Reset Object 5 on reboot and expose the new version string in ``3/0/3``
     (Device Firmware Version). On re-registration, flownexus reads ``/3`` and
     compares ``3/0/3`` against the uploaded ``Firmware.version`` (ignoring
     case and treating ``_`` and ``-`` as equivalent).

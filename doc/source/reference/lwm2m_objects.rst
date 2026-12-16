.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-lwm2m-objects:

LwM2M Objects
=============

.. meta::
   :description: Built-in LwM2M resource types seeded into flownexus: Object 3
      Device, Object 5 Firmware Update, IPSO sensor objects, and internal
      Object 10240.

flownexus stores device telemetry and metadata in a generic schema keyed by
:term:`ResourceType` rows. ``django_start.sh migrate`` loads the built-in types
from ``server/django/db_initial_resource_types.json`` via
``manage.py load_initial_resource_types``.

.. _ref-lwm2m-types:

Built-In Resource Types
-----------------------

The tables below list every built-in Lightweight M2M (LwM2M) resource type
seeded into Django. ``ResourceType`` keys on ``(object_id, resource_id)``
regardless of object instance ID: single-instance Objects ``3`` and ``5`` use
instance ``0``, Internet Protocol for Smart Objects (IPSO) sensor objects
accept any instance ID, and internal Object ``10240`` exists only in Django.

Object 3 (Device)
.................

Django reads ``/3`` automatically after every device registration (see
:ref:`ref-ingest-api`).

.. list-table:: Object 3 Built-In Resource Types
   :header-rows: 1
   :widths: 15 35 20 30

   * - Path
     - Name
     - Data Type
     - Notes
   * - ``3/0/0``
     - ``manufacturer``
     - ``STRING``
     - Read-only device attribute
   * - ``3/0/1``
     - ``model_number``
     - ``STRING``
     - Read-only device attribute
   * - ``3/0/2``
     - ``serial_number``
     - ``STRING``
     - Read-only device attribute
   * - ``3/0/3``
     - ``firmware_version``
     - ``STRING``
     - Checked after Firmware Over-the-Air (FOTA) reboot (see :ref:`lwm2m-fota`)
   * - ``3/0/4``
     - ``reboot``
     - ``NONE``
     - Execute resource
   * - ``3/0/5``
     - ``factory_reset``
     - ``NONE``
     - Execute resource
   * - ``3/0/6``
     - ``power_source``
     - ``INTEGER``
     - Power source code
   * - ``3/0/7``
     - ``power_source_v``
     - ``INTEGER``
     - Power source voltage
   * - ``3/0/8``
     - ``power_source_i``
     - ``INTEGER``
     - Power source current
   * - ``3/0/9``
     - ``battery_level``
     - ``INTEGER``
     - Battery level percentage
   * - ``3/0/10``
     - ``memory_free``
     - ``INTEGER``
     - Free memory
   * - ``3/0/11``
     - ``error_code``
     - ``INTEGER``
     - Device error code
   * - ``3/0/12``
     - ``reset_error_code``
     - ``NONE``
     - Execute resource
   * - ``3/0/13``
     - ``current_time``
     - ``TIME``
     - Device time
   * - ``3/0/14``
     - ``utc_offset``
     - ``STRING``
     - Writable UTC offset
   * - ``3/0/15``
     - ``timezone``
     - ``STRING``
     - Writable timezone
   * - ``3/0/16``
     - ``binding_mode``
     - ``STRING``
     - Supported binding modes
   * - ``3/0/17``
     - ``device_type``
     - ``STRING``
     - Device type
   * - ``3/0/18``
     - ``hardware_version``
     - ``STRING``
     - Hardware version
   * - ``3/0/19``
     - ``software_version``
     - ``STRING``
     - Software version
   * - ``3/0/20``
     - ``battery_status``
     - ``INTEGER``
     - Battery status code
   * - ``3/0/21``
     - ``memory_total``
     - ``INTEGER``
     - Total memory
   * - ``3/0/22``
     - ``ext_dev_info``
     - ``objlnk``
     - External device object link

Object 5 (Firmware Update)
..........................

.. list-table:: Object 5 Built-In Resource Types
   :header-rows: 1
   :widths: 15 35 20 30

   * - Path
     - Name
     - Data Type
     - Notes
   * - ``5/0/0``
     - ``package``
     - ``OPAQUE``
     - Unused; Pull mode only
   * - ``5/0/1``
     - ``package_uri``
     - ``STRING``
     - Written by Django (max 255 chars)
   * - ``5/0/2``
     - ``update``
     - ``NONE``
     - Executed by Django on ``DOWNLOADED``
   * - ``5/0/3``
     - ``state``
     - ``INTEGER``
     - Reported by device (values ``0–3``)
   * - ``5/0/5``
     - ``update_result``
     - ``INTEGER``
     - Reported by device (values ``0–9``)
   * - ``5/0/6``
     - ``package_name``
     - ``STRING``
     - Optional package name
   * - ``5/0/7``
     - ``package_version``
     - ``STRING``
     - Optional package version
   * - ``5/0/8``
     - ``protocol_support``
     - ``INTEGER``
     - Supported download protocols
   * - ``5/0/9``
     - ``delivery_method``
     - ``INTEGER``
     - Supported delivery method

IPSO Sensors and Internal Registration Object
.............................................

The table below lists the built-in IPSO sensor types and internal Django
registration types (see :ref:`dev-database` for why registration lifecycle
events use internal Object ``10240`` in ``Resource``).

.. list-table:: IPSO Sensor and Internal Resource Types
   :header-rows: 1
   :widths: 18 34 18 30

   * - Path
     - Name
     - Data Type
     - Notes
   * - ``3303/5700``
     - ``temperature``
     - ``FLOAT``
     - IPSO Temperature sensor value
   * - ``3304/5700``
     - ``humidity``
     - ``FLOAT``
     - IPSO Humidity sensor value
   * - ``10240/0``
     - ``ep_registered``
     - ``INTEGER``
     - Internal Django-only registration event (epoch ms)
   * - ``10240/1``
     - ``ep_unregistered``
     - ``INTEGER``
     - Internal Django-only deregistration event (epoch ms)
   * - ``10240/2``
     - ``ep_registration_update``
     - ``INTEGER``
     - Internal Django-only registration update (epoch ms)

.. _ref-lwm2m-obj5:

Object 5 State and Result Codes
-------------------------------

Device firmware reports raw Open Mobile Alliance (OMA) Object 5 state and
result codes on ``5/0/3`` and ``5/0/5``. See :ref:`lwm2m-fota-lifecycle` for how
Django maps these values onto ``FirmwareUpdate.status``.

.. list-table:: Device States (``5/0/3``)
   :header-rows: 1
   :widths: 35 65

   * - Constant and Value
     - Description
   * - ``STATE_IDLE`` (``0``)
     - Device is idle
   * - ``STATE_DOWNLOADING`` (``1``)
     - Device is downloading the firmware binary
   * - ``STATE_DOWNLOADED`` (``2``)
     - Device finished the download and is ready for ``5/0/2`` Execute
   * - ``STATE_UPDATING`` (``3``)
     - Device is applying the image

.. list-table:: Device Result Codes (``5/0/5``)
   :header-rows: 1
   :widths: 35 65

   * - Constant and Value
     - Description
   * - ``RESULT_DEFAULT`` (``0``)
     - Default / in progress
   * - ``RESULT_SUCCESS`` (``1``)
     - Firmware updated successfully
   * - ``RESULT_NO_STORAGE`` (``2``)
     - Not enough flash memory for the new firmware package
   * - ``RESULT_OUT_OF_MEM`` (``3``)
     - Out of RAM during downloading process
   * - ``RESULT_CONNECTION_LOST`` (``4``)
     - Connection lost during downloading process
   * - ``RESULT_INTEGRITY_FAILED`` (``5``)
     - Integrity check failure for new downloaded package
   * - ``RESULT_UNSUP_FW`` (``6``)
     - Unsupported package type
   * - ``RESULT_INVALID_URI`` (``7``)
     - Invalid URI
   * - ``RESULT_UPDATE_FAILED`` (``8``)
     - Firmware update failed
   * - ``RESULT_UNSUP_PROTO`` (``9``)
     - Unsupported protocol

.. _ref-lwm2m-custom:

Custom Objects and Resources
----------------------------

flownexus stores incoming LwM2M values only when a matching :term:`ResourceType`
row exists for ``(object_id, resource_id)``. Unknown resources in a Send payload
are skipped without rejecting the request.

To support a new LwM2M object or resource without changing the database schema:

1. Create a ``ResourceType`` entry in Django admin (``/admin/``) or add it to
   ``server/django/db_initial_resource_types.json`` and run
   ``manage.py load_initial_resource_types``.
2. Choose one of the supported ``data_type`` values: ``FLOAT``, ``INTEGER``,
   ``STRING``, ``BOOLEAN``, ``TIME``, ``OPAQUE``, or ``NONE`` (for execute-only
   resources).
3. Ensure Leshan recognizes the object model if the device reports a
   non-standard custom object ID.

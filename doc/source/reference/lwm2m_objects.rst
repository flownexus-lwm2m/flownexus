.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-lwm2m-objects:

LwM2M Objects
=============

.. meta::
   :description: Built-in OMA LwM2M object models of flownexus, the
      ResourceType fields synced from them, Object 5 codes, and custom objects.

flownexus stores device telemetry and metadata in a generic schema keyed by
:term:`ResourceType` rows. OMA LwM2M object model XML files are the single
source of these rows and of the object models that Leshan uses to decode
device payloads. ``django_start.sh migrate`` runs ``manage.py
sync_lwm2m_models``, which syncs the rows from the XML files.

.. _ref-lwm2m-types:

Built-In Object Models
----------------------

``contract/lwm2m-models/`` holds the official Open Mobile Alliance (OMA) XML
files of the built-in objects. Both the Django and Leshan images contain the
directory. ``contract/lwm2m-models/README.rst`` lists the source and the
license. The directory holds each object that the Zephyr LwM2M client
implements, in the newest version that Zephyr implements, so a client that
runs an older version reports a subset of the resources. Object 7 has no
Zephyr implementation but is included as a core OMA object.

.. hint::

   flownexus includes the object model of each object that the Zephyr LwM2M
   client implements, so a Zephyr device that enables such an object needs no
   custom XML file. Add a custom object model only for an object that Zephyr
   does not implement (see :ref:`dev-custom-lwm2m-objects`).

.. list-table:: Built-In Objects
   :header-rows: 1
   :widths: 14 46 14 26

   * - Object
     - Name
     - Version
     - Zephyr implementation
   * - ``0``
     - LWM2M Security
     - 1.1
     - ``lwm2m_obj_security.c``
   * - ``1``
     - LwM2M Server
     - 1.1
     - ``lwm2m_obj_server.c``
   * - ``2``
     - LwM2M Access Control
     - 1.0
     - ``lwm2m_obj_access_control.c``
   * - ``3``
     - Device
     - 1.0
     - ``lwm2m_obj_device.c``
   * - ``4``
     - Connectivity Monitoring
     - 1.3
     - ``lwm2m_obj_connmon.c``
   * - ``5``
     - Firmware Update
     - 1.0
     - ``lwm2m_obj_firmware.c``
   * - ``6``
     - Location
     - 1.0
     - ``lwm2m_obj_location.c``
   * - ``7``
     - Connectivity Statistics
     - 1.0
     - None
   * - ``9``
     - LWM2M Software Management
     - 1.0
     - ``lwm2m_obj_swmgmt.c``
   * - ``16``
     - Portfolio
     - 1.0
     - ``lwm2m_obj_portfolio.c``
   * - ``19``
     - BinaryAppDataContainer
     - 1.0
     - ``lwm2m_obj_binaryappdata.c``
   * - ``20``
     - Event Log
     - 1.0
     - ``lwm2m_obj_event_log.c``
   * - ``25``
     - LwM2M Gateway
     - 2.0
     - ``lwm2m_obj_gateway.c``
   * - ``3300``, ``3303``, ``3304``, ``3313``, ``3316``, ``3317``,
       ``3323``, ``3338``, ``3342``, ``3347``
     - IPSO objects (Generic Sensor, Temperature, Humidity, Accelerometer,
       Voltage, Current, Pressure, Buzzer, On/Off switch, Push button)
     - 1.1
     - ``ipso_*.c``
   * - ``3311``, ``3314``, ``3333``, ``3340``, ``3435``
     - IPSO objects (Light Control, Magnetometer, Time, Timer, Filling level)
     - 1.0
     - ``ipso_*.c``
   * - ``3411``, ``3412``
     - uCIFI objects (Battery, LPWAN Communication)
     - 1.0
     - ``ucifi_battery.c``, ``ucifi_lpwan.c``
   * - ``10523``, ``10524``
     - Send Scheduler Control, Send Scheduler Sampling Rules
     - 1.0
     - ``send_scheduler/lwm2m_obj_send_scheduler.c``

``sync_lwm2m_models`` copies these fields of each XML resource into
``ResourceType``:

- ``<Name>`` of the resource into ``name``, verbatim (for example
  ``Sensor Value``).
- ``<Name>`` of the object into ``object_name`` (for example
  ``Temperature``).
- ``<Type>`` into ``data_type``: ``STRING``, ``INTEGER``,
  ``UNSIGNED_INTEGER``, ``FLOAT``, ``BOOLEAN``, ``OPAQUE``, ``TIME``,
  ``OBJLNK``, ``CORELINK``, or ``NONE`` (empty type of an Execute resource).
- ``<Operations>`` into ``operations`` (``R``, ``W``, ``RW``, ``E``, or
  empty).
- ``<Units>`` into ``units``.

The Fleet UI shows ``object_name`` as the group heading and appends
``units`` to values. Write is available only for resources with ``W`` in
``operations`` and Execute only for resources with ``E``. The operations
API applies the same rule. A Write to a resource instance or to an ``OBJLNK``
or ``CORELINK`` resource is not possible.

``ResourceType`` keys on ``(object_id, resource_id)`` regardless of object
instance ID. Each instance of a multi-instance resource (for example
``/3/0/7/0``) is a separate ``Resource`` row with its
``resource_instance_id``.

Resources That flownexus Uses
.............................

- ``/3``: Django reads the object after every device registration (see
  :ref:`ref-ingest-api`).
- ``/3/0/3`` (Firmware Version): checked after a Firmware Over-the-Air
  (FOTA) reboot (see :ref:`lwm2m-fota`).
- ``/3/0/4`` (Reboot): executed by the reboot action of the Fleet UI.
- ``/4/0/2`` (Radio Signal Strength): source of the built-in signal strength
  fleet metric.
- ``/5/0/1`` (Package URI): written by Django (max 255 characters).
- ``/5/0/2`` (Update): executed by Django on ``DOWNLOADED``.
- ``/5/0/3`` (State) and ``/5/0/5`` (Update Result): reported by the device
  (see :ref:`ref-lwm2m-obj5`).

Internal Registration Object
............................

Registration lifecycle events use the internal Object ``10240`` in
``Resource`` (see :ref:`dev-database`). The object exists only in Django:
``sync_lwm2m_models`` seeds it in code, and no XML file defines it. An XML
file with Object ID ``10240`` stops the sync.

.. list-table:: Internal Resource Types
   :header-rows: 1
   :widths: 18 34 18 30

   * - Path
     - Name
     - Data Type
     - Notes
   * - ``10240/0``
     - ``ep_registered``
     - ``INTEGER``
     - Registration event (epoch ms)
   * - ``10240/1``
     - ``ep_unregistered``
     - ``INTEGER``
     - Deregistration event (epoch ms)
   * - ``10240/2``
     - ``ep_registration_update``
     - ``INTEGER``
     - Registration update (epoch ms)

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
row exists for ``(object_id, resource_id)``. Django skips unknown resources
in a Send payload and logs ``ingest.unknown_resource_type``, but accepts the
request.

To add a standard or private object, put its OMA XML file in the directory
that ``FLOWNEXUS_LWM2M_MODELS_DIR`` names. Django and Leshan load the file at
startup. See :ref:`dev-custom-lwm2m-objects` for the workflow and for the
Zephyr firmware side.

``sync_lwm2m_models`` stops with an error and changes no row in these cases:

- Two XML files define the same Object ID, also a custom file and a built-in
  file.
- An XML file changes the ``data_type`` of an existing ``ResourceType``.
- ``FLOWNEXUS_LWM2M_MODELS_DIR`` names a path that is not a readable
  directory.
- An XML file is not valid, holds more than one object, or contains a DTD.

A change of ``name``, ``object_name``, ``operations``, or ``units`` is
applied at the next sync. The sync does not delete rows of resources that the
XML files no longer define, because stored values refer to them.

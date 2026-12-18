.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _dev-custom-lwm2m-objects:

Custom LwM2M Objects
====================

.. meta::
   :description: Add a custom or additional standard LwM2M object to a
      flownexus deployment with an OMA object model XML file, and implement
      the matching object in Zephyr firmware.

An OMA LwM2M object model XML file is the interface contract between the
server and the firmware for one object. Django and Leshan load the same file,
and the firmware developer implements a matching C object in Zephyr.

.. hint::

   flownexus already includes the object model of each object that the Zephyr
   LwM2M client implements (see :ref:`ref-lwm2m-types`). Use this guide only
   for an object that Zephyr does not implement.

Add an Object to a Deployment
-----------------------------

1. Write the XML file in the format of the OMA LwM2M registry (``LWM2M.xsd``).
   Use one file per object. Take an Object ID from the range that the OMA
   registry gives for your use (LwM2M Core, table D.2.1-1):

   - ``10241``–``32768``: objects that vendors or individuals register
     with OMNA.
   - ``32769``–``42768``: private objects in a block that a company
     reserves with OMNA. OMNA does not publish these objects.
   - ``42769``–``42800``: test objects. Do not use them in production,
     because other objects can use the same IDs.

   Object ID ``10240`` is reserved for flownexus registration events.
2. Put the file in a directory on the host and make the directory available
   to the Django and Leshan containers, for example with a bind mount or in a
   customer image.
3. Set ``FLOWNEXUS_LWM2M_MODELS_DIR`` to the directory path in the
   containers. The Ansible deployment does this for the
   ``flownexus_lwm2m_models_host_path`` variable (see :ref:`ref-configuration`).
4. Restart the stack. ``django_start.sh migrate`` runs ``manage.py
   sync_lwm2m_models``, and Leshan loads the directory at startup.

Validate a file locally before you deploy it::

    FLOWNEXUS_LWM2M_MODELS_DIR=/path/to/models \
      uv run python server/django/manage.py sync_lwm2m_models

The sync and Leshan both refuse a file with the Object ID of a built-in
object. To use another version of a built-in object, change the file in
``contract/lwm2m-models/`` instead.

Change an Object
----------------

You can change the resource names, operations, and units of a deployed
object. The next sync applies the change. Do not change the ``<Type>`` of a
deployed resource: the sync stops, because the stored values use the column of
the old type. Add a resource with a new ID instead.

Implement the Object in Zephyr
------------------------------

Zephyr has no code generator for OMA XML files. Implement the object by hand
with the engine API of ``subsys/net/lib/lwm2m``, as the ``ipso_*.c`` objects
do:

- Declare one ``struct lwm2m_engine_obj_field`` per resource with
  ``OBJ_FIELD_DATA`` (or ``OBJ_FIELD_EXECUTE``). Use the resource ID, the
  operations, and the data type of the XML file.
- In the ``create`` callback, initialize each resource with
  ``INIT_OBJ_RES_DATA``, ``INIT_OBJ_RES_MULTI_DATA`` (multi-instance
  resources), or ``INIT_OBJ_RES_EXECUTE``.
- Register the object with ``lwm2m_register_obj()`` in a function that
  ``LWM2M_OBJ_INIT()`` runs at startup.

Test the firmware against the same XML file: run the stack with
``FLOWNEXUS_LWM2M_MODELS_DIR`` set, connect the device (for example the
``native_sim`` client of :ref:`lwm2m-zephyr`), and check the values in the
LwM2M tab of the Fleet UI. Resources that the server does not know are logged
as ``ingest.unknown_resource_type`` and are not stored.

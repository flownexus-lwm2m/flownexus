.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-glossary:

Glossary
========

.. meta::
   :description: Glossary of Lightweight M2M (LwM2M) and flownexus terms,
      including Endpoint, ResourceType, EndpointOperation, Site, and FOTA
      concepts.

This glossary defines the core Lightweight M2M (LwM2M) and flownexus domain
terms referenced across the documentation with the ``:term:`` role.

.. glossary::

   Backend
     Django server responsible for the internal REST API, TimescaleDB database,
     Celery task dispatch, and web frontend.

   Endpoint
     IoT device registered over LwM2M, identified by an integer primary key and
     a unique LwM2M endpoint name such as ``urn:imei:123456789012345``.

   EndpointOperation
     Queued or executed downlink command targeted at an :term:`Endpoint`,
     storing ``endpoint``, ``resource_type`` (or ``object_id`` for a read of an
     object instance), ``instance_id``, its typed value, ``operation_type``,
     ``status``, ``transmit_counter``, and timestamps directly without
     referencing :term:`Resource`.

   Event
     Collection of associated :term:`Resource` values reported together by an
     :term:`Endpoint` (for example, a multi-path or multi-timestamp LwM2M Send).

   Firmware
     Uploaded firmware binary record storing ``version``, ``binary`` file,
     ``created_at``, and soft-delete flag ``is_deleted``.

   FirmwareUpdate
     Lifecycle record for a Firmware Over-the-Air (FOTA) update on one
     :term:`Endpoint`. A database partial unique constraint permits at most one
     active update per endpoint. Stores server-owned ``status``,
     ``failure_reason``, ``completed_at``, raw device-reported ``state``
     (``5/0/3``) and ``result`` (``5/0/5``), and references to the ``5/0/1``
     write and ``5/0/2`` execute operations.

   Frontend
     Tabler-based web application integrated into the Django :term:`Backend`.

   Leshan
     Eclipse Leshan LwM2M server operating as a stateless protocol server
     between devices and the Django :term:`Backend`.

   LwM2M
     Open Mobile Alliance (OMA) Lightweight Machine to Machine device
     management protocol.

   Observation
     LwM2M observation that a user or an API token requested for a resource or
     object instance of an :term:`Endpoint`, with its notification attributes
     (``pmin``, ``pmax``, ``gt``, ``lt``, ``st``) and ``status``. Cancelling it
     deletes the record.

   Object
     Logical grouping of one or more :term:`Resource` definitions in LwM2M,
     identified by an integer Object ID (for example Object ``3`` for Device).

   Resource
     Individual typed data value or action within an LwM2M :term:`Object`. In
     Django, a ``Resource`` row lives in a TimescaleDB hypertable keyed by the
     natural composite primary key ``(endpoint, resource_type, instance_id,
     resource_instance_id, timestamp_created)`` with an optional foreign key to
     :term:`Event`.

   ResourceType
     Catalog entry mapping an ``(object_id, resource_id)`` pair to the
     resource ``name``, ``object_name``, ``data_type``, ``operations``, and
     ``units`` of the OMA object model XML file.

   Site
     Internal organizational unit for grouping :term:`Endpoint` records within
     a single-tenant flownexus deployment. New Endpoint records join the
     default Site.

   SiteMembership
     Record linking a Django user to a :term:`Site` with a role (``VIEWER``,
     ``OPERATOR``, or ``ADMIN``) and a ``fleet_access`` flag for the fleet UI.

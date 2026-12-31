.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-public-api:

Public Device API
=================

.. meta::
   :description: Use the flownexus public device API at /api/v1/ to read
      endpoint data, history, and values, to send LwM2M read, write, and
      execute operations, and to observe resources.

The public device API at ``/api/v1/`` lets customer integrations, scripts,
and AI agents read endpoint data and send Lightweight M2M (LwM2M) operations.
The interactive reference is :doc:`public_api_redoc`. ``GET /api/``,
``GET /api/v1/``, and ``GET /api/v1/schema/`` work without authentication:
``/api/`` and ``/api/v1/`` return JSON entry-point links, and
``/api/v1/schema/`` serves the OpenAPI schema. Unmatched paths under ``/api/``
return JSON ``404``.

Authentication
--------------

Each request needs a site API token in the ``Authorization`` header. Scripts
and agents conventionally read the token from ``FLOWNEXUS_API_TOKEN``:

.. code-block:: console

   $ curl -H "Authorization: Bearer ${FLOWNEXUS_API_TOKEN}" \
       https://dashboard.example.com/api/v1/me/
   $ curl -H "Authorization: Bearer ${FLOWNEXUS_API_TOKEN}" \
       https://dashboard.example.com/api/v1/endpoints/

- A token belongs to one site. It sees only the endpoints of that site, and
  the API answers ``404`` naming the token's site (for example
  ``Endpoint ... not found in site 'Private'.``) whether an endpoint does not
  exist or belongs to another site. Call ``GET /api/v1/me/`` to inspect a
  token's site, scope, prefix, and expiry.
- Newly registered devices join the ``Default`` site (see
  :ref:`access-control`). To inspect a new device via the API, use a token for
  ``Default`` or transfer the device to the token's site first.
- The scope ``read`` allows all ``GET`` routes. The scope ``read+write`` also
  allows ``write``, ``execute``, ``read`` (it sends a request to the device),
  creating or cancelling observations, and starting or cancelling
  single-device Firmware Over-the-Air (FOTA) updates; with ``read`` they
  return ``403``. The scope ``read+write+firmware``
  (superusers only) also allows uploading and deleting global firmware images.
- Django stores only the SHA-256 hash and the first 12 characters (prefix) of a
  token. A missing, unknown, revoked, or expired token, or a token of an
  inactive site, returns ``401``.
- The API does not accept session cookies, so it has no Cross-Site Request
  Forgery (CSRF) surface.
- The audit log records token creation, revocation, rejected tokens
  (``auth.api_token_rejected``), firmware uploads and deletions, FOTA update
  starts and cancellations, created and cancelled observations, and each queued
  operation with the actor ``token:<prefix>``.

Site Admins and Global Admins create and revoke tokens in the fleet UI under
**Settings → API tokens** (``/fleet/settings/tokens/``) after selecting a
site. Global Admins can also create tokens in Django admin (**API tokens**,
the token shows once after saving) or with the CLI, which prints only the
token:

.. code-block:: console

   $ python manage.py create_api_token --site "Plant A" --name "ERP sync" \
       --scope read+write --expires-days 365
   $ python manage.py revoke_api_token fnx_AbCdEfGh

In production, nginx limits ``/api/`` to 10 requests/s per IP address with a
burst of 20 and returns HTTP ``429`` above the limit.

Routes
------

Routes address an endpoint by its endpoint name and a resource by its LwM2M
path (``/object/instance/resource[/resource-instance]``). A trailing slash is
optional.

.. list-table::
   :header-rows: 1
   :widths: 44 56

   * - Route
     - Result
   * - ``GET /api/v1/``
     - API version and links to ``schema``, ``me``, ``endpoints``, and
       ``firmware`` (no authentication).
   * - ``GET /api/v1/me/``
     - Site, scope, name, prefix, and expiry of the authenticated token.
   * - ``GET /api/v1/firmware/``
     - Available (non-deleted) firmware images, newest version first.
   * - ``POST /api/v1/firmware/``
     - Upload a global firmware image (``multipart/form-data``: ``version``,
       ``file``, at most 1 MB). Versions cannot contain whitespace or slashes
       and stay reserved after deletion. Needs scope ``read+write+firmware``.
   * - ``GET /api/v1/firmware/{version}/``
     - One available firmware image, including ``size_bytes``, ``sha256``, and
       ``package_uri``.
   * - ``DELETE /api/v1/firmware/{version}/``
     - Soft-delete a global firmware image (idempotent on already deleted
       images); returns ``400`` while active updates use it. Needs scope
       ``read+write+firmware``.
   * - ``GET /api/v1/endpoints/``
     - Endpoints of the site, ordered by name. Optional ``q``, ``state``,
       ``fw``, ``sort`` (see :ref:`ref-public-api-endpoint-list`).
   * - ``GET /api/v1/endpoints/{name}/``
     - One endpoint, with ``reachability``.
   * - ``GET /api/v1/endpoints/{name}/values/``
     - Newest value of each resource (instance). Optional ``path`` (repeatable
       or comma-separated path prefixes).
   * - ``GET /api/v1/endpoints/{name}/history/``
     - Stored values, newest first. Optional ``path`` (repeatable or
       comma-separated path prefixes, for example ``/3303`` or
       ``/3303/0/5700,/3323/0/5700``), ``from``, ``to``.
   * - ``GET /api/v1/endpoints/{name}/events/``
     - Events (one LwM2M Send or read each), newest first, with ``id``,
       ``type``, ``time``, and ``resources``. ``type`` is the object ID of the
       event (for a multi-object Send, the object ID of the first resource,
       while ``resources`` lists all objects in the Send). Optional ``from``,
       ``to``.
   * - ``POST /api/v1/endpoints/{name}/write/``
     - Queue a write: ``{"path": "/3/0/14", "value": "+02:00"}``.
   * - ``POST /api/v1/endpoints/{name}/execute/``
     - Queue an execute: ``{"path": "/3/0/4"}``.
   * - ``POST /api/v1/endpoints/{name}/read/``
     - Queue a read of an object instance or a resource:
       ``{"path": "/3303/0"}`` (see :ref:`ref-public-api-read`).
   * - ``GET /api/v1/endpoints/{name}/operations/``
     - Operations, newest first, including FOTA operations. Optional
       ``status``.
   * - ``GET /api/v1/endpoints/{name}/operations/{id}/``
     - One operation.
   * - ``GET /api/v1/endpoints/{name}/observations/``
     - LwM2M observations, oldest first.
   * - ``POST /api/v1/endpoints/{name}/observations/``
     - Observe an object instance or a resource: ``{"path": "/3303/0/5700",
       "pmin": 10, "pmax": 300, "gt": 30, "lt": 5, "st": 0.5}``. All fields
       except ``path`` are optional. Returns ``202``.
   * - ``DELETE /api/v1/endpoints/{name}/observations/{id}/``
     - Cancel and delete an observation. Returns ``204``.
   * - ``GET /api/v1/endpoints/{name}/updates/``
     - FOTA updates of the endpoint, newest first. Optional ``status``
       (``active``, ``succeeded``, ``failed``, ``cancelled``, or an individual
       state such as ``pending`` or ``downloading``). ``updated_at`` advances
       only when update state or result fields change, so repeated identical
       Object 5 reports do not reset inactivity deadlines (see
       :ref:`lwm2m-fota-failures`).
   * - ``POST /api/v1/endpoints/{name}/updates/``
     - Start a FOTA update: ``{"version": "v1.0.1"}``. Returns ``202``.
   * - ``GET /api/v1/endpoints/{name}/updates/{id}/``
     - One FOTA update.
   * - ``POST /api/v1/endpoints/{name}/updates/{id}/cancel/``
     - Cancel an active FOTA update, its pending operations, and a download in
       progress on the device (see :ref:`lwm2m-fota-failures`).

``from`` (inclusive) and ``to`` (exclusive) take ISO 8601 date-times; a
value without a time zone is UTC. Fleet rollouts and site or user management
are not part of v1.

Values
------

Each value has ``path``, ``name``, ``type``, ``value``, and
``timestamp``. The JSON type of ``value`` follows ``type``:

- ``float``, ``integer``, ``unsigned_integer``, ``time``: number. ``time`` is
  an integer in epoch milliseconds (converted from LwM2M seconds by Leshan).
- ``boolean``: ``true`` or ``false``.
- ``string``, ``objlnk``, ``corelink``: string (``objlnk`` uses
  ``"<object id>:<instance id>"``).
- ``opaque``: hex string.

A write takes the same JSON types. A boolean also accepts ``0``, ``1``,
``"true"``, and ``"false"``. Writes to ``objlnk`` and ``corelink`` resources
are rejected with ``400``.

``values/`` and ``history/`` contain only data that the device reported: with
LwM2M Send, in a notification or the first answer of an observation, or in the
answer to a Read (a ``read`` operation, ``/3`` after a Register or Update, or
``/5`` during a FOTA update). A confirmed write does not change them. ``values/``
shows the previous value until the device reports the resource again. To get the
new value after a write, queue a read (see :ref:`ref-public-api-read`), observe
the resource (see :ref:`lwm2m-observe`), or let the firmware send it.

``values/`` and ``history/`` also include internal registration lifecycle
records under object ``10240`` (``/10240/0/0`` ``ep_registered``,
``/10240/0/1`` ``ep_unregistered``, and ``/10240/0/2``
``ep_registration_update``) as epoch-millisecond integers (see
:ref:`ref-lwm2m-types`). Query
``GET /api/v1/endpoints/{name}/history/?path=/10240`` to inspect the full
registration and unregistration timeline of an endpoint.

Pagination
----------

List routes except ``values`` and ``firmware`` return
``{"next", "previous", "results"}``. ``limit`` sets the page size (default
100, maximum 1000). Follow the ``next`` URL; the cursor stays stable while new
data arrives. A cursor is valid only for the sort order that made it, so a
changed ``sort`` needs a request without ``cursor``.

.. _ref-public-api-endpoint-list:

Endpoint List
-------------

``GET /api/v1/endpoints/`` accepts these filters and sort keys:

- ``q``: part of the endpoint name, case-insensitive.
- ``state``: ``online``, ``sleeping``, or ``offline`` (see
  :ref:`ref-public-api-reachability`); ``never`` for endpoints without a
  registration or data; ``anomalies`` for endpoints whose newest firmware
  update failed. ``offline`` does not include ``never``.
- ``fw``: the reported firmware version (``3/0/3``), exact match; ``__none``
  for endpoints that did not report one.
- ``sort``: ``name`` (default), ``status``, ``site``, ``fw``, or
  ``last_seen``, with a ``-`` prefix for descending order. ``status`` sorts
  in the order ``online``, ``sleeping``, ``offline``, ``never``; ``fw`` follows
  the version order in :ref:`lwm2m-fota-versions`. Ties sort by name. With
  ``sort=status``, an endpoint can move to another page when its state
  changes.

Each endpoint has ``firmware_version``: the newest reported ``3/0/3``, or an
empty string. After a firmware change outside a flownexus update, it can be out
of date until the next report or read (see :ref:`lwm2m-registration`).

.. _ref-public-api-reachability:

Reachability
------------

``reachability`` is ``online``, ``sleeping``, or ``offline``. Django
derives it from the registration data that Leshan forwards (see
:ref:`ref-leshan-contract`):

- ``offline``: the endpoint is not registered, or its last registration or
  update is older than its lifetime plus 60 s.
- ``sleeping``: the endpoint uses queue mode (``Q`` in ``binding_mode``)
  and sent nothing within the configured awake window
  (``FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS``, default 93 s).
- ``online``: all other registered endpoints.

Without lifetime and binding mode (registrations from an older Leshan) the
state is only ``online`` or ``offline``. ``last_registration_at`` records the
time of the newest registration or registration update (it is not overwritten
by deregistration). ``last_unregistered_at`` records the time of the newest
deregistration or registration expiry, or ``null`` if the endpoint has never
unregistered. ``last_unregistered_expired`` is ``true`` when the last
unregistration was a lifetime expiry, ``false`` for an explicit deregistration,
or ``null`` if unknown. ``last_seen_at`` is the last registration, update, or
data from the endpoint; for data, Django throttles updates to at most once
every 30 s (for queue mode, at most once every fifth of the awake window if
that is shorter), so ``last_seen_at`` can lag up to 30 s behind the newest
reading in ``values/`` or ``history/``.

Operations
----------

``write``, ``execute``, and ``read`` return ``202`` with the queued operation.
Django sends it at once to a registered endpoint. A sleeping endpoint gets it on
its next registration, registration update, or LwM2M Send (see
:ref:`ref-leshan-contract`). Poll ``operations/{id}/`` for ``status``:

- ``queued``: waits for delivery.
- ``sending``: Leshan sends it now.
- ``confirmed``: the device accepted it. For a write, this status is the only
  record of the new value; ``values/`` does not change. For a read, the values
  in the answer are stored.
- ``failed``: the device rejected it, all attempts failed, or the answer to a
  read cannot be stored.
- ``ambiguous``: a timeout left the result unknown. A read never gets this
  status, because Django can repeat it.
- ``cancelled``: Django cancelled it, for example with a firmware update.

``actor`` names who queued the operation: ``user:<name>``, ``token:<prefix>``,
or ``system``. For a user, ``actor_role`` gives the role at that time
(``viewer``, ``operator``, ``admin``, or ``superuser``); else it is ``null``.
FOTA operations have the actor of their firmware update; the empty ``5/0/1``
write that aborts a cancelled update has the actor who cancelled it.
``attempts`` counts completed transmission attempts (``1`` on a first-try
confirmation; ``0`` while queued or deferred on an offline or sleeping
endpoint). ``confirmed_at`` is the time the device accepted the operation.
``failure_reason`` describes why a ``failed`` or ``ambiguous`` operation did
not succeed (empty otherwise). ``coap_code`` holds the Constrained Application
Protocol (CoAP) response code returned by the device (for example ``2.04`` or
``4.05``; empty if none). ``duration_ms`` is the round-trip duration of the
last transmission attempt in milliseconds, or ``null`` before any attempt.

.. _ref-public-api-read:

Read
....

A read asks the device for its current values. ``path`` is an object instance
(``/3303/0``) or a resource (``/3303/0/5700``). A whole object, a resource
instance, or several paths in one request are not supported. An unknown path or
a resource that is not readable returns ``400``.

- **Result:** The operation does not contain the values: ``value`` is ``null``.
  When ``status`` is ``confirmed``, the values are in ``values/`` and
  ``history/`` with the time of the answer. Resources that the object model does
  not contain are skipped, so a read can be ``confirmed`` without a new value.
  ``values/`` shows the newest timestamp: if the device sent a value with a
  timestamp in the future, the answer is only in ``history/``.
- **Order:** A read waits until all earlier writes and executes of the endpoint
  have ended, so a read after a write returns the written value if the device
  applied it. Reads do not delay other operations.
- **Firmware updates:** A read of ``/5/0`` or ``/3/0`` stores the values but does
  not advance or fail a FOTA update.
- **Polling:** To follow a value, observe the resource instead of repeating
  reads.

Observations
------------

An observation has the ``status`` ``pending``, ``active``, or ``failed`` (with
``failure_reason``). It is ``pending`` until the endpoint accepts it: at once if
the endpoint is online, else at its next contact. Each registration sets it to
``pending`` again, also after ``failed``. ``last_notification_at`` is the time
of the last observed value, which ``values/`` and ``history/`` return like any
other value.

- ``pmin`` and ``pmax``: minimum and maximum time between two notifications in
  seconds.
- ``gt`` and ``lt``: notify when the value crosses the limit.
- ``st``: notify when the value changes by at least this step.

``gt``, ``lt``, and ``st`` need a numeric resource. To change an attribute,
cancel the observation and create a new one. Object 5 can be observed only as
``/5/0`` and without attributes.

Errors
------

Errors use the Django REST Framework format: ``{"detail": "..."}``, or for
``400`` an object with one list of messages per field, for example
``{"path": ["Unknown resource /3/0/99."]}``. Unknown query parameters return
``400`` (for example ``{"search": ["Unknown query parameter."]}``).

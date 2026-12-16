.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-public-api:

Public Device API
=================

.. meta::
   :description: Use the flownexus public device API at /api/v1/ to read
      endpoint data, history, and values, and to send LwM2M read, write, and
      execute operations.

The public device API at ``/api/v1/`` lets customer integrations, scripts,
and AI agents read endpoint data and send LwM2M operations. The interactive
reference is :doc:`public_api_redoc`; Django serves the same OpenAPI schema at
``/api/v1/schema/`` without authentication.

Authentication
--------------

Each request needs a site API token in the ``Authorization`` header:

.. code-block:: console

   $ curl -H "Authorization: Bearer fnx_..." \
       https://dashboard.example.com/api/v1/endpoints/

- A token belongs to one site. It sees only the endpoints of that site, and
  the API answers ``404`` for all other endpoints.
- The scope ``read`` allows all ``GET`` routes. The scope ``read+write``
  also allows ``write`` and ``execute``; with ``read`` they return ``403``.
- Django stores only the SHA-256 hash and the first 12 characters (prefix) of a
  token. A missing, unknown, revoked, or expired token, or a token of an
  inactive site, returns ``401``.
- The API does not accept session cookies, so it has no Cross-Site Request
  Forgery (CSRF) surface.
- The audit log records token creation, revocation, rejected tokens
  (``auth.api_token_rejected``), and each queued operation with the actor
  ``token:<prefix>``.

Create a token in the Django admin (**API tokens**, the token shows once after
saving) or with the CLI, which prints only the token:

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
   * - ``GET /api/v1/endpoints/``
     - Endpoints of the site, ordered by name. Optional ``q``, ``state``,
       ``fw``, ``sort`` (see :ref:`ref-public-api-endpoint-list`).
   * - ``GET /api/v1/endpoints/{name}/``
     - One endpoint, with ``reachability``.
   * - ``GET /api/v1/endpoints/{name}/values/``
     - Newest value of each resource (instance).
   * - ``GET /api/v1/endpoints/{name}/history/``
     - Stored values, newest first. Optional ``path`` (any path prefix,
       for example ``/3303`` or ``/3303/0/5700``), ``from``, ``to``.
   * - ``GET /api/v1/endpoints/{name}/events/``
     - Events (one LwM2M Send or read each) with their values, newest first.
       Optional ``from``, ``to``.
   * - ``POST /api/v1/endpoints/{name}/write``
     - Queue a write: ``{"path": "/3/0/14", "value": "+02:00"}``.
   * - ``POST /api/v1/endpoints/{name}/execute``
     - Queue an execute: ``{"path": "/3/0/4"}``.
   * - ``GET /api/v1/endpoints/{name}/operations/``
     - Operations, newest first, including FOTA operations. Optional
       ``status``.
   * - ``GET /api/v1/endpoints/{name}/operations/{id}/``
     - One operation.

``from`` (inclusive) and ``to`` (exclusive) take ISO 8601 date-times; a
value without a time zone is UTC. Firmware updates and site or user management
are not part of v1.

Values
------

Each value has ``path``, ``name``, ``type``, ``value``, and
``timestamp``. The JSON type of ``value`` follows ``type``:

- ``float``, ``integer``, ``time``: number. ``time`` is the stored integer.
- ``boolean``: ``true`` or ``false``.
- ``string``: string.
- ``opaque``: hex string.

A write takes the same JSON types. A boolean also accepts ``0``, ``1``,
``"true"``, and ``"false"``.

Pagination
----------

List routes except ``values`` return ``{"next", "previous", "results"}``.
``limit`` sets the page size (default 100, maximum 1000). Follow the
``next`` URL; the cursor stays stable while new data arrives. A cursor is
valid only for the sort order that made it, so a changed ``sort`` needs a
request without ``cursor``.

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
empty string.

.. _ref-public-api-reachability:

Reachability
------------

``reachability`` is ``online``, ``sleeping``, or ``offline``. Django
derives it from the registration data that Leshan forwards (see
:ref:`ref-leshan-contract`):

- ``offline``: the endpoint is not registered, or its last registration or
  update is older than its lifetime plus 60 s.
- ``sleeping``: the endpoint uses queue mode (``Q`` in ``binding_mode``)
  and sent nothing in the last 93 s.
- ``online``: all other registered endpoints.

Without lifetime and binding mode (registrations from an older Leshan) the
state is only ``online`` or ``offline``. ``last_seen_at`` is the last
registration, update, or data from the endpoint; Django updates it at most
every 5 s.

Operations
----------

``write`` and ``execute`` return ``202`` with the queued operation. Django
sends it at once to a registered endpoint. A sleeping endpoint gets it on its
next registration or update (see :ref:`ref-leshan-contract`). Poll
``operations/{id}/`` for ``status``:

- ``queued``: waits for delivery.
- ``sending``: Leshan sends it now.
- ``confirmed``: the device accepted it.
- ``failed``: the device rejected it, or all attempts failed.
- ``ambiguous``: a timeout left the result unknown.
- ``cancelled``: Django cancelled it, for example with a firmware update.

``actor`` names who queued the operation: ``user:<name>``, ``token:<prefix>``,
or ``system``. For a user, ``actor_role`` gives the role at that time
(``viewer``, ``operator``, ``admin``, or ``superuser``); else it is ``null``.
FOTA operations have the actor of their firmware update. ``confirmed_at`` is
the time the device accepted the operation.

Errors
------

Errors use the Django REST Framework format: ``{"detail": "..."}``, or for
``400`` an object with one list of messages per field, for example
``{"path": ["Unknown resource /3/0/99."]}``.

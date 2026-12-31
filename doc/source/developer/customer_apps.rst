.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _customer-apps:

Customer Apps
=============

.. meta::
   :description: Build a flownexus customer app as a Django app that adds pages
      at /apps/{slug}/ with the same login, sites, and navigation as the fleet
      UI.

A customer app is a separate Django app package that adds a domain-specific UI
on top of flownexus without modifying core code. It runs inside the flownexus
process, shares authentication, sites, TimescaleDB, and Leshan, and mounts at
``/apps/<slug>/`` alongside the built-in Fleet UI.

.. mgram:: ../diagrams/customer_apps.mgram
   :caption: A customer app plugs into flownexus alongside the Fleet UI and shares auth, sites, database, and Leshan

`Waterlevel Monitor <https://github.com/flownexus-lwm2m/waterlevel_monitor>`_
is the complete reference app (also running as a `live demo
<https://dashboard.flownexus.org/apps/waterlevel/>`_): it computes tank fill
levels from standard IPSO pressure sensors, adds a custom LwM2M configuration
object, and applies its own accent color and logo.

.. figure:: /_static/customer_apps/waterlevel_overview.webp
   :alt: Waterlevel Monitor customer app showing two tank cards with fill gauges, 24-hour trend charts, and low-level and battery indicators

   Waterlevel Monitor running at ``/apps/waterlevel/`` with custom branding and the shared flownexus site switcher and user menu

Contract
--------

- **Entry point:** The package registers the app module or its ``AppConfig``
  under the ``flownexus.apps`` entry point group. The settings add every
  registered app to ``INSTALLED_APPS``.
- **AppConfig:** A subclass of ``ui.customer_apps.CustomerAppConfig`` with
  ``slug``, ``verbose_name``, and ``default = True``. Optional:
  ``urlconf`` (default ``<module>.urls``), ``theme_css``, and ``logo``.
- **Slug:** Lowercase letters, digits, and hyphens, unique across apps. The
  slugs ``accounts``, ``admin``, ``api``, ``apps``, ``events``, ``fleet``,
  and ``ui`` are reserved.
- **Templates:** Pages extend ``ui/base.html`` and get the site switcher,
  user menu, and live updates (see :ref:`dev-live-updates`). ``theme_css``
  can override the accent color.
- **Access:** Site members with the access **Apps only** see only the customer
  apps of their site (see :ref:`fleet-ui`).

.. code-block:: python

   from ui.customer_apps import CustomerAppConfig


   class PumpMonitorConfig(CustomerAppConfig):
       name = "pump_monitor"
       verbose_name = "Pump Monitor"
       slug = "pump-monitor"
       default = True

.. code-block:: toml

   [project.entry-points."flownexus.apps"]
   pump_monitor = "pump_monitor"

``server/django/ui/tests/sample_app`` is the minimal app that the tests use.

Fleet Metrics
-------------

A ``fleet_metrics`` attribute or method on the ``AppConfig`` adds
``fleet.metrics.Metric`` objects to the Overview widget **Fleet metrics**.
``fleet.metrics`` does not import models, so ``apps.py`` can import it. Metric
keys must be unique across the built-in metrics and all apps. Set
``threshold=(BELOW, limit)`` or ``(ABOVE, limit)`` to highlight values that
need attention; path sources ignore values older than ``STALE_AFTER`` (7 days)
and link to the filtered endpoint list.

Data Access
-----------

Read and write device data through ``sensordata.services``, not through
the Leshan API:

- **Scope:** ``Principal.for_user(request.user).endpoints(Capability.READ)``
  returns the endpoints that the user can read. Filter it by
  ``request.site``, or by ``request.available_sites`` when
  ``request.current_site_key`` is ``"all"``.
- **Values:** ``LatestResource`` holds the newest value per resource and
  ``Resource`` the history (a TimescaleDB hypertable). Filter by
  ``resource_type__object_id``, ``resource_type__resource_id``, and
  ``instance_id``, and always by endpoint and time on ``Resource``.
- **Writes:** ``services.queue_write(principal, endpoint_name, "/o/i/r",
  value)`` checks the ``OPERATE`` capability, validates the value against
  the object model, and queues the operation. Sleeping devices get it at the
  next registration.
- **Reads:** ``services.queue_read(principal, endpoint_name, "/o/i")`` queues a
  read of an object instance or a resource. The values arrive as device data
  when the operation is confirmed.
- **Errors:** ``sensordata.errors.PermissionDenied``, ``NotFound``, and
  ``InvalidRequest`` (with a field-to-message ``errors`` dict).
- **Views:** ``ui.access.site_member_required`` admits members of an active
  site. Make the all-sites scope read-only.

Own models of an app can reference ``sensordata.Endpoint`` or
``sensordata.Site`` and need a migration that depends on ``sensordata``.
Generate migrations from ``server/django`` with the app installed in editable
mode:

.. code-block:: console

   host:~/flownexus/server/django$ uv run --extra test \
       --with-editable ../../../my_app \
       python manage.py makemigrations my_app

Live Updates
------------

Ingest publishes ``site.<id>.data`` with the endpoint IDs after each value
and ``site.<id>.endpoints`` after registration changes (topic names from
``core.events.site_topic``). Wrap the page in an element with
``hx-ext="sse"``, ``sse-connect="{% url 'events' %}?topics=..."``, and
``data-ui-live-root``, and mark each part that reloads with
``data-ui-live-target`` (see :ref:`dev-live-updates`).

Front End Rules
---------------

- **CSP:** No inline scripts, ``style`` attributes, or third-party
  hosts. Load CSS from the app's ``static/`` directory with
  ``{% block styles %}``.
- **Charts:** Build a ``ui.charts.Chart`` (kinds ``line``, ``step``,
  ``stack``) in the view and render it with ``{% chart spec %}``;
  ``ui/chart.js`` draws it with uPlot, themed from the colour tokens, with
  axes, tooltip and drag zoom. ``zoom="#form-id"`` fills the period of a
  filter form, ``zoom="local"`` zooms in place. No inline scripts or styles.
- **Translations:** Mark strings for translation and ship
  ``locale/<lang>/LC_MESSAGES/django.po`` and ``.mo`` in the package
  (see :ref:`dev-translations`).

Tests
-----

Run the app tests from ``server/django`` with the app installed in
editable mode and the test database of :ref:`dev-testing` running:

.. code-block:: console

   host:~/flownexus/server/django$ POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=5439 \
       uv run --extra test --with-editable ../../../my_app \
       python -m pytest ../../../my_app/my_app/tests

Set ``DJANGO_SETTINGS_MODULE = "core.settings_test"`` in the pytest
configuration of the app.

.. _customer-apps-local:

Local Stack
-----------

Two local workflows accept ``CUSTOMER_APPS`` (a space-separated list of app
checkouts relative to the flownexus checkout):

- **Fast UI loop:** ``make run-mock CUSTOMER_APPS=../my_app`` (or
  ``make run-mock-multi-site CUSTOMER_APPS=../my_app``) runs Django and Celery
  directly with ``uv run --with-editable``, uvicorn auto-reload, and merged
  ``lwm2m-models/``. Python, template, and static file edits apply without a
  container rebuild.
- **Full container stack:** ``make server-run CUSTOMER_APPS=../my_app`` builds
  and starts the container stack with real Leshan, using the Containerfile and
  model merge script of the ``stack`` role
  (``deploy/ansible/roles/stack/files``) so local and production installs
  match.

.. code-block:: console

   host:~/flownexus$ make server-run CUSTOMER_APPS=../my_app

``make server-run`` has these properties:

- **Apps:** The build copies each working tree without ``.git`` and the files
  that ``.gitignore`` excludes, so uncommitted changes are included.
- **Image:** ``localhost/flownexus-django-apps:dev``, built from
  ``localhost/flownexus-django:latest`` of the current source. Django,
  Celery, and Celery beat run from it. Set ``CONTAINER_RUNTIME=docker`` to
  build and run with Docker instead of Podman.
- **Object models:** The ``lwm2m-models/`` files of the apps and of
  ``server/lwm2m-models`` are merged into
  ``server/.customer-apps/lwm2m-models``, which Leshan and Django mount. A
  file name in more than one source stops ``make server-run``.
- **Login:** ``http://127.0.0.1:8000`` with the user ``admin`` and the
  password ``admin``.
- **Network:** Django listens on ``127.0.0.1:8000``. ``DJANGO_BIND=0.0.0.0``
  publishes it on all interfaces, for example to open the UI from another
  computer. The stack uses development settings (``DEBUG`` on, default
  passwords), so publish it only in a trusted network.

To connect simulated LwM2M devices to this stack, run
``make run-native_sim`` for a single ``native_sim`` client or use the
standalone `fn_fleetsim <https://github.com/flownexus-lwm2m/fn_fleetsim>`_
simulator for a multi-device fleet.

Deployment
----------

- **Production:** Add the repository to ``flownexus_customer_apps`` (see
  :ref:`admin-customer-apps`). The host builds a Django image with the app
  and mounts its ``lwm2m-models/`` directory. The app repository needs no
  deployment files.
- **Own image:** Build ``FROM ghcr.io/flownexus-lwm2m/flownexus-django:<tag>``,
  switch to ``USER root``, install the package into ``/django/.venv``, run
  ``python manage.py collectstatic --noinput``, and switch back to
  ``USER django``.

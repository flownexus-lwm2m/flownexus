.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _customer-apps:

Customer Apps
=============

.. meta::
   :description: Build a flownexus customer app as a Django app that adds pages
      at /apps/{slug}/ with the same login, sites, and navigation as the fleet
      UI.

.. note::

   This page is a short overview. The full guide with an example app is not
   written yet.

A customer app is a Django app that adds pages for one application, for example
a pump dashboard, without changes to flownexus. It runs in the flownexus
process, uses the same login and sites, and has its own URL at
``/apps/<slug>/``.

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
keys must be unique across the built-in metrics and all apps.

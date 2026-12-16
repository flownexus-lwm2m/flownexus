.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-apis:

APIs Overview
=============

.. meta::
   :description: Overview of flownexus HTTP interfaces: the public device API,
      Django internal API, Leshan ingest and command contract, and observability
      log queries.

flownexus exposes the public device API for customer integrations, and
internal HTTP interfaces for Leshan ingest, device commands, host-local
inspection, and log queries.

.. mgram:: ../diagrams/api_overview.mgram
   :caption: HTTP APIs, callers, paths, ports, and authentication boundaries

.. list-table:: flownexus HTTP Interfaces
   :header-rows: 1
   :widths: 24 22 24 30

   * - Interface
     - Base Path and Port
     - Authentication
     - Documentation
   * - Public Device API
     - ``/api/v1/`` on the dashboard host
     - Site API token (``Authorization: Bearer fnx_...``)
     - :doc:`public_api`, :doc:`public_api_redoc` (OpenAPI / ReDoc)
   * - Django Internal API
     - ``/flownexus/ingest/`` on ``127.0.0.1:8000``
     - ``X-Flownexus-Token`` (ingest) or Global Admin (``endpoints/``)
     - :doc:`api_redoc` (OpenAPI / ReDoc)
   * - Leshan Ingest and Command Contract
     - ``/flownexus/ingest/`` (Django) and ``/api/clients/`` (Leshan ``:8080``)
     - ``X-Flownexus-Token`` (ingest); none on private network (command)
     - :doc:`leshan_contract`
   * - Observability LogsQL Proxy
     - ``/ops/select/*``, ``/audit/select/*`` on ``127.0.0.1:9430``
     - Localhost-only over SSH port forwarding
     - :ref:`admin-log-access`

Django Internal OpenAPI
-----------------------

The Django backend generates an OpenAPI schema from ``drf-spectacular`` during
the documentation build and renders it as a standalone ReDoc page at
:doc:`api_redoc`.

In production, nginx blocks ``/flownexus/ingest`` on the public dashboard host
with HTTP ``403``. Routes under ``/flownexus/ingest/endpoints/`` require a
Global Admin account in all modes and are reachable only on the host (see
:ref:`sec-boundaries`).

.. toctree::
   :maxdepth: 1

   public_api
   public_api_redoc
   api_redoc

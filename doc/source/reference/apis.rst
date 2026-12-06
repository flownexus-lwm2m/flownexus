.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-apis:

APIs Overview
=============

flownexus exposes internal HTTP interfaces for Leshan ingest, device commands,
host-local inspection, and log queries. There is no external public device REST
API yet.

.. mgram:: ../diagrams/api_overview.mgram
   :caption: Internal HTTP APIs, callers, paths, ports, and authentication boundaries

.. list-table:: flownexus HTTP Interfaces
   :header-rows: 1
   :widths: 24 22 24 30

   * - Interface
     - Base Path and Port
     - Authentication
     - Documentation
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

   api_redoc

.. image:: doc/source/_static/flownexus_logo_gray.svg

flownexus Overview
==================

flownexus is a self-hosted, open-source Lightweight M2M (LwM2M) device
management framework for IoT developers. It combines an Eclipse Leshan LwM2M
server with a Django backend, Celery task queue, Tabler web interface, and
VictoriaLogs observability stack for telemetry, events, Firmware Over-the-Air
(FOTA) updates, and downlink device control.

Run the entire stack locally, including emulated Zephyr devices, or deploy the
same container stack to a single Debian server with Ansible.

.. image:: doc/source/_static/flownexus_screenshot.png
   :alt: flownexus dashboard

Data Flow
---------

1. Emulate firmware with Zephyr on `native_sim <https://docs.zephyrproject.org/latest/boards/native/native_sim/doc/index.html>`_ or run hardware devices.
2. Device sends telemetry over LwM2M.
3. Leshan LwM2M server receives the data.
4. Leshan forwards data to Django over the internal REST API.
5. Django stores and visualizes the data.

Getting Started
===============

Read the `documentation <https://docs.flownexus.org/>`_ to run the local mock
stack, connect Zephyr devices, or deploy to a server.

**Warning: This project is work in progress and pre-1.0.**

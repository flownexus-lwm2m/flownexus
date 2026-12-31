.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _admin-sizing:

Sizing and Performance
======================

.. meta::
   :description: Measured capacity, throughput ceilings, bottlenecks, and
      recommended headrooms for a single-host flownexus deployment on a
      1 vCPU, 2 GB RAM VPS.

Measured single-host limits for flownexus ``v0.14.4`` on a 1 vCPU, 2 GB RAM
Debian 13 VPS (1.8 GiB usable RAM, 1.0 GiB swap) with default Ansible
container caps. Tests ran mixed Online (``U``, 80%) and Queue Mode (``UQ``,
20%) Zephyr ``native_sim`` clients over DTLS 1.2 (X.509 + CID), mTLS FOTA
through nginx, and concurrent HTTPS ``/api/v1/`` probes.

.. mgram:: ../diagrams/vps_sizing.mgram
   :theme: ../diagrams/theme_stack.toml
   :caption: Measured container memory (peak / Quadlet cap) and recommended
      70–80% operating envelope on 1 vCPU, 2 GB RAM

Measured Benchmarks
-------------------

Reported host CPU includes about 10–12% monitoring overhead (idle CPU is
3.8%).

.. list-table:: Sustained DTLS telemetry ingest (2 values/msg; 60 s plateaus, 45 s at peak)
   :header-rows: 1
   :widths: 19 14 15 15 14 23

   * - Fleet and interval
     - Acked rate
     - Host CPU (mean / p95)
     - Host RAM / swap
     - API p50 / p95
     - Drops and errors
   * - 200 devices, 10 s
     - 16.5 msg/s
     - 45.2% / 57.3%
     - 1,377 / 257 MiB
     - 114 / 198 ms
     - 0 drops, 199/199 HTTP 200
   * - 300 devices, 5 s
     - 48.1 msg/s
     - 55.2% / 74.7%
     - 1,441 / 256 MiB
     - 116 / 323 ms
     - 0 drops, 189/189 HTTP 200
   * - 400 devices, 5 s (target)
     - 64.0 msg/s
     - 59.2% / 78.4%
     - 1,476 / 286 MiB
     - 126 / 398 ms
     - 0 drops, 183/183 HTTP 200
   * - 400 devices, 2.5 s
     - 124.0 msg/s
     - 68.2% / 92.4%
     - 1,473 / 390 MiB
     - 137 / 431 ms
     - 0 drops, 135/135 HTTP 200
   * - 400 devices, 1.0 s (peak)
     - 292.1 msg/s
     - 95.3% / 100.0%
     - 1,482 / 424 MiB
     - 239 / 763 ms
     - 64 UDP ``RcvbufErrors`` (0 timeouts)

.. list-table:: Storms, concurrent FOTA, and high-device-count scaling
   :header-rows: 1
   :widths: 23 18 12 15 32

   * - Scenario
     - Duration
     - Leshan RAM
     - API p50 / p95
     - Outcome
   * - 100 devices, storm + 45 s blackout
     - 3.5 s start, 14.0 s recover
     - 154 MB
     - 111 / 301 ms
     - 0 UDP errors, 0 locks (~10 s DB drain)
   * - 200 devices, storm + 45 s blackout
     - 4.6 s start, 12.0 s recover
     - 184 MB
     - 113 / 1,183 ms
     - 0 UDP errors, 0 locks (~18 s DB drain)
   * - 50 devices, mTLS FOTA (256 KiB)
     - 40 s (U), 55 s (all)
     - 272 MB
     - 163 / 1,306 ms
     - 50/50 succeeded (12.5 MiB total, 100% CPU burst)
   * - 1,000 devices, paced (120 s interval)
     - 69.0 s ramp
     - 249 MB
     - 1,159 / 1,940 ms
     - 0 OOM kills, 0 UDP errors
   * - 2,000 devices, paced (120 s interval)
     - 139.2 s ramp
     - 268 MB
     - 1,582 / 2,366 ms
     - 0 OOM kills; 1 vCPU saturated on 60 s lifetimes (541 dropped events,
       1 Celery restart)

Bottlenecks and Scaling
-----------------------

Three findings govern capacity planning on small hosts:

- **Connection RAM:** With ``-Xmx192m`` and ``MemoryMax=320M``, Leshan held
  2,000 live DTLS 1.2 + CID sessions in 268 MB without OOM kills. Its 294 MB
  peak occurred only under 292 msg/s telemetry GC pressure.
- **Registration and lifetime overhead:** Telemetry uses 50-item batching,
  whereas registration and ``updated`` keepalives post individually
  (~11–15/s on 1 vCPU). Use LwM2M lifetimes of 300–3,600 s instead of 60 s
  for fleets above 400 devices.
- **CPU-bound bursts and FOTA:** Moving to 2–4 vCPU and 4 GB RAM removes
  single-core contention during reconnect storms and FOTA waves. See
  :ref:`admin-requirements` in :doc:`deployment` for the Ansible tuning
  variables.

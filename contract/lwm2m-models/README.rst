Built-In LwM2M Object Models
============================

This directory holds the OMA LwM2M object model XML files that Django
(``manage.py sync_lwm2m_models``) and Leshan load at startup. The files are
unchanged copies of
``https://raw.githubusercontent.com/OpenMobileAlliance/lwm2m-registry/prod/version_history/<id>-<version>.xml``
from the ``OpenMobileAlliance/lwm2m-registry`` repository. Each file keeps
its OMA license header (BSD-3-Clause).

Selection rule: the catalogue holds each object that the Zephyr LwM2M client
implements (``subsys/net/lib/lwm2m``), in the newest version that Zephyr
implements. Object 7 is also included although Zephyr has no implementation.
IPSO objects 3315 (Barometer) and 3330 (Distance) are not included because
Zephyr has no implementation of them.

.. list-table::
   :header-rows: 1

   * - File
     - Object
   * - ``0-1_1.xml``
     - LWM2M Security 1.1
   * - ``1-1_1.xml``
     - LwM2M Server 1.1
   * - ``2-1_0.xml``
     - LwM2M Access Control 1.0
   * - ``3-1_0.xml``
     - Device 1.0
   * - ``4-1_3.xml``
     - Connectivity Monitoring 1.3
   * - ``5-1_0.xml``
     - Firmware Update 1.0
   * - ``6-1_0.xml``
     - Location 1.0
   * - ``7-1_0.xml``
     - Connectivity Statistics 1.0
   * - ``9-1_0.xml``
     - LWM2M Software Management 1.0
   * - ``16-1_0.xml``
     - Portfolio 1.0
   * - ``19-1_0.xml``
     - BinaryAppDataContainer 1.0
   * - ``20-1_0.xml``
     - Event Log 1.0
   * - ``25-2_0.xml``
     - LwM2M Gateway 2.0
   * - ``3300-1_1.xml`` … ``3347-1_1.xml``
     - IPSO objects 1.1: 3300, 3303, 3304, 3313, 3316, 3317, 3323, 3338,
       3342, 3347
   * - ``3311-1_0.xml`` … ``3435-1_0.xml``
     - IPSO objects 1.0: 3311, 3314, 3333, 3340, 3435
   * - ``3411-1_0.xml``, ``3412-1_0.xml``
     - uCIFI Battery 1.0, LPWAN Communication 1.0
   * - ``10523-1_0.xml``, ``10524-1_0.xml``
     - Send Scheduler Control 1.0, Send Scheduler Sampling Rules 1.0

To change a version, replace the file with the registry file of the new
version and run ``make test-unit`` and ``make test-leshan``. Do not change
the ``<Type>`` of a resource that existing deployments store: the sync then
stops (see ``doc/source/reference/lwm2m_objects.rst``).

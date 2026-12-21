Test-only PKI
=============

**Test only. Every private key in this directory is public. Never deploy these
credentials.**

Leshan unit tests, the E2E and contract stacks, the image smoke test, the local
compose stack (``make run-mock``), and the ``native_sim`` client use this
deployment PKI. ``generate.py`` creates it with ``devtools/pki.py``.

- ``ca/``: Root CA and Intermediate CA (certificates and keys).
- ``server/``: the Leshan and firmware-host server credentials with
  ``ca-root.pem``, in the layout of ``FLOWNEXUS_PKI_DIR``. The certificates
  cover ``localhost``, ``127.0.0.1``, ``::1`` and the container names.
- ``devices/<set>/``: ``device.key``, ``device-chain.pem`` and
  ``ca-root.pem`` of one client credential set:

  - ``e2e-dtls-1``, ``e2e-dtls-2``: valid devices; the CN is the endpoint name.
  - ``no-client-auth``: CN ``e2e-dtls-1`` without the ``clientAuth`` EKU.
  - ``untrusted-ca``: CN ``e2e-dtls-1`` signed by an unrelated CA; trusts the
    deployment root, so the server rejects the device.
  - ``untrusted-server``: the ``e2e-dtls-1`` credentials with an unrelated
    root as trust anchor, so the device rejects the server.

Regenerate from the repository root (all dependent tests pick up the new files)::

    uv run --extra test python devtools/test-pki/generate.py

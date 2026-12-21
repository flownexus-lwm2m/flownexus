# flownexus Agent Notes

## Overview
flownexus is an open-source LwM2M platform. Zephyr devices (or the
mock) talk LwM2M to a Leshan server, which forwards data to a Django backend
(`sensordata` ingest, Celery, Valkey) with a Tabler frontend.

- `server/`: Leshan, Django, Valkey, observability, compose files
- `devtools/`: mock devices, Zephyr simulation and E2E, release script
- `contract/`: Leshan contract
- `deploy/`: Ansible deployment
- `doc/`: Sphinx documentation

## Commands
- Use `uv`; `Makefile` and `pyproject.toml` are authoritative.
- `make checks` and `make system-test` mirror CI; `make test-unit` is fast.
- `make run-mock` runs the local stack (login `admin`/`admin`).
- Never run `make deploy` unless explicitly asked.

## Debugging a deployment
- Logs go to VictoriaLogs (`ops` and `audit`), read-only on the VPS at
  `127.0.0.1:9430` (LogsQL API: `/ops/select/logsql/query`,
  `/audit/select/logsql/query`).
- See `doc/source/admin/observability.rst` and `doc/source/security/server_security.rst`
  for SSH tunnel access; check `flownexus_meta/deployment.md` for this
  deployment's host, user, and SSH key.

## Rules
- New Python files need the Apache SPDX header.
- Commit migrations; never commit SQLite DB files.
- Commits: `git commit -s`, lowercase conventional subjects (`fix(fota): ...`).
- Mark new UI strings (`gettext`, `{% translate %}`; JS via `ui_client_strings`).
- Run `make translations`, translate the new `de` entries following the terminology
  in `doc/source/developer/translations.rst`, and pass `make check-translations`.

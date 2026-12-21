---
name: docs
description: >
  Author, edit, or review flownexus Sphinx documentation, mgram diagrams, or
  in-tree READMEs. Use whenever modifying files under doc/source/, creating or
  updating .mgram diagrams, updating API docs, or adding features and
  configuration knobs that require documentation.
---

# flownexus Documentation Skill

## Writing Style

If the `technical-writing` skill is available, load it before drafting or
revising prose. Otherwise, apply these core rules:

- Use ASD-STE100 Simplified Technical English: short sentences, active voice,
  one instruction per sentence, consistent terms.
- Always write the project name in all lowercase: `flownexus` (never
  `FlowNexus`, even in titles or at the start of a sentence).
- Use an expert, factual tone. No marketing adjectives or filler.
- Use en dashes (`–`) for ranges. Do not use ASCII `--` or em dashes.
- Expand domain and project abbreviations on first use per page, for example
  "Firmware Over-the-Air (FOTA)" or "Lightweight M2M (LwM2M)". Do not expand
  ubiquitous web/networking terms (HTTP, HTTPS, TLS, TCP, UDP, IP, DNS, SSH,
  URI, URL, API, REST, JSON, HTML, CI, IoT, UTC, RAM, SHA-256).
- Wrap lines at about 80 characters.
- When rewriting existing text, check each sentence against the original and
  keep its meaning exactly: modal strength, scope limits, and actors.

## Structure

Sections: `getting_started/`, `devices/`, `admin/`, `security/`, `developer/`,
and a shared `reference/` section. Keep page titles to about 24 characters so
sidebar links fit on one line in `sphinx-book-theme`.

## Single Source of Truth

Document each fact, table, configuration knob, and procedure on exactly one
canonical page. Link to it from other pages with `:ref:`, `:doc:`, or
`:term:`. Update this table when canonical content moves.

| Topic | Canonical Page | Anchors |
| :--- | :--- | :--- |
| Command HTTP/CoAP to `EndpointOperation` mapping | `reference/leshan_contract.rst` | `ref-command-mapping` |
| `FIRMWARE_BASE_URL` and `5/0/1` Package URI rules | `reference/configuration.rst`, `devices/fota.rst` | `ref-config-env`, `lwm2m-fota-uri` |
| LwM2M supported/unsupported operations and limits | `devices/lwm2m_guide.rst` | `lwm2m-matrix` |
| Object 5 states/results and built-in `ResourceType` table | `reference/lwm2m_objects.rst` | `ref-lwm2m-obj5`, `ref-lwm2m-types` |
| VictoriaLogs SSH tunnel, read-only proxy, and LogsQL queries | `admin/observability.rst` | `admin-log-access` |
| Device PKI, DTLS 1.2 + CID, device provisioning, CoAP migration | `security/device_security.rst` | `sec-device-pki`, `sec-device-dtls`, `sec-device-provisioning`, `sec-device-migration` |
| MCUboot signing key separation and mTLS firmware delivery | `security/firmware_security.rst` | `sec-fw-signing`, `sec-fw-mtls` |
| Firewall ports, Leshan ingest token auth, first-boot secrets, limits | `security/server_security.rst` | `sec-boundaries`, `sec-secrets` |
| Env vars, GitHub variables/secrets, Ansible knobs, host paths | `reference/configuration.rst` | `ref-config-github`, `ref-host-paths` |
| Release flow (`make release`, `ci.yml`, `release.yml`) | `developer/setup_and_testing.rst` | `dev-release-flow` |
| Local `make run-mock` and local VictoriaLogs ports | `getting_started/quickstart.rst` | `quickstart-mock` |
| All glossary terms | `reference/glossary.rst` | `.. glossary::` |

Use anchor prefixes `lwm2m-*`, `sec-*`, `ref-*`, `dev-*`, `admin-*`.

## Diagrams (`mgram`)

- Use `mgram` for all architecture, protocol, sequence, and state diagrams.
  Run `uv run --group docs python -m mgram help -v [<type>]` before authoring a
  new diagram type.
- Target `size medium` (≤ 720 px wide, ≤ 540 px tall) to prevent horizontal
  scrolling. Use `size tall` only for long state or sequence flows.
- Every diagram must have 0 findings; `sphinx-build -W` fails on any finding.
- Keep `overview.mgram` compact and drill down with `detail=<file>`. Every
  `detail=` target must be included by an `.. mgram::` directive.
- `database_model.mgram` must stay at its path and match the Django models;
  `sensordata/tests/test_models.py` checks parity against it.

## Scope

- Document shipped behavior only: no wishlists, legacy notes, or unverified
  scaling numbers.
- In `getting_started/`, `devices/`, and `admin/`, describe behavior in plain
  technical terms instead of internal class, method, or ORM names. Keep wire
  identifiers (LwM2M paths, env vars, CLI commands, HTTP codes).
- Keep directory READMEs short (code layout, local commands) and link to
  `doc/source/` for architecture and operator content.
- API docs: `drf-spectacular` → `openapi-schema.yaml` → ReDoc, reached from
  `reference/apis.rst`.

## Verification

Run before finishing:

1. `make docs-html` (Sphinx with warnings as errors, generates OpenAPI schema).
2. Diagram width and findings check:

   ```bash
   uv run --group docs python -c "
   import pathlib, mgram
   from mgram.svg import viewbox
   for f in sorted(pathlib.Path('doc/source/diagrams').glob('*.mgram')):
       d = mgram.render(f.read_text(), base=f.parent)
       _, _, w, h = viewbox(d.scene, d.theme)
       print(f'{f.name:30s} {w:6.1f} x {h:6.1f}  findings={len(d.findings)}')
       assert len(d.findings) == 0 and w <= 720
   "
   ```

3. If `database_model.mgram` changed:
   `cd server/django && uv run --extra test pytest sensordata/tests/test_models.py -n 0`

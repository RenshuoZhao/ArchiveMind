# Security Policy

## Scope & Synthetic Data Notice

ArchiveMind is a public engineering reference platform built exclusively with **synthetic personnel records and public regulatory texts**. It does **not** ship with hard-coded default passwords, production API keys, or real personal archive data.

## Architectural Security Boundaries

ArchiveMind enforces defense-in-depth across its runtime:
- **Per-Request Re-Authorization**: Every protected read/write re-validates session state, role, `reviewer_scope`, and `auth_version` on the Java backend.
- **Graph-Level Short-Circuiting**: Unauthorized (`403`) business reads physically short-circuit secondary LLM inference.
- **Human-in-the-Loop Writes**: Agent workflows gather read-only evidence and pause at `WAITING_CONFIRMATION` prior to transactional writes.
- **Fail-Closed Auditing**: Failure to persist `access_audit` or `write_audit` aborts the request (`503`) and rolls back the transaction.
- **Process-Isolated PDF Parsing**: Untrusted document parsing executes in a bounded subprocess (`pdf_extract.py`).

### Deployment Prerequisites (Non-Goals in Default Local Compose)

The default `docker-compose.yml` binds services to `127.0.0.1` for local evaluation. Before exposing any derivative deployment beyond localhost, operators must supply:
- TLS termination (HTTPS) and secure cookie attributes;
- Secret management for `MYSQL_ROOT_PASSWORD`, `POSTGRES_PASSWORD`, `AUTH_SECRET`, `ARCHIVE_MCP_DELEGATION_SECRET`, and LLM API keys;
- Authentication rate limiting, account recovery policies, and externalized tamper-evident audit storage.

## Reporting a Vulnerability

If you discover a security vulnerability (such as an authorization bypass, CSRF flaw, prompt-injection guardrail bypass, or credential leak):

1. **Do not** open a public GitHub issue with exploit details.
2. Report it privately via GitHub **Security Advisories** (*Security → Advisories → Report a vulnerability*) on this repository.
3. Include affected files/endpoints, reproduction steps, and impact assessment.

We aim to acknowledge reports within **72 hours** and coordinate a fix before public disclosure.

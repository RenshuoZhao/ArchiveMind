# Contributing to ArchiveMind

Thank you for your interest in contributing to **ArchiveMind**! This guide covers local setup, code standards, testing across the three stacks, and pull request expectations.

---

## Development Environment

| Stack | Directory | Requirements |
| --- | --- | --- |
| **Java Backend** | `personnel-workflow/` | JDK 21, Maven >= 3.9 |
| **Python Agent Service** | `agent-service-toolkit/` | Python 3.12 – 3.14, [uv](https://docs.astral.sh/uv/) |
| **Browser Workbench** | `agent-service-toolkit/workbench-ui/` | Node.js >= 20, npm |

---

## Running Checks Before Opening a PR

Please run the test suite for every layer touched by your change:

```bash
# 1. Java Business Backend
cd personnel-workflow
mvn -B test

# 2. Python Agent Service (runs offline with fake model defaults)
cd ../agent-service-toolkit
uv sync
uv run pytest

# 3. React / TypeScript Workbench
cd workbench-ui
npm ci
npm run typecheck
npm run build
```

> **Workbench Build Note:** `npm run build` outputs compiled static assets into `agent-service-toolkit/src/workbench/` so the FastAPI service can serve `/workbench` without requiring Node in production containers. If you modify `workbench-ui/`, include the rebuilt `src/workbench/` assets in your PR (or state why not).

---

## Engineering & Safety Guardrails

When proposing changes, please preserve ArchiveMind's core invariants:

1. **Zero-Trust Server Authority**: Never trust LLM outputs, prompt claims, or client-supplied roles/approvers for authorization or database writes.
2. **Synthetic Data Only**: Never commit real personal information (PII), internal company policies, API keys, `.env` files, or local machine paths (`C:\Users\...`, `/mnt/...`).
3. **Fail-Closed Auditing**: Access and write audit persistence must stay atomic/fail-closed with business mutations.
4. **Reproducible Benchmarks**: Any new benchmark numbers added to `docs/benchmarks.md` must reference a runnable script, baseline, and explicit scope/boundary.

---

## Commit & Pull Request Guidelines

- Use clear [Conventional Commits](https://www.conventionalcommits.org/) prefixes (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`, `ci:`).
- Keep PRs focused on a single concern and fill out the PR checklist.
- Ensure GitHub Actions CI (`java-backend`, `python-agent`, `workbench-ui`) passes cleanly.

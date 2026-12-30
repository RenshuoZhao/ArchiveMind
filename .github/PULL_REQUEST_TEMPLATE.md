## Summary

<!-- Describe what this PR changes and why. Link any related issue (`Fixes #...`). -->

## Scope

- [ ] Java Backend (`personnel-workflow/`)
- [ ] Python Agent Runtime / RAG / Eval (`agent-service-toolkit/src/`)
- [ ] React Workbench UI (`agent-service-toolkit/workbench-ui/`)
- [ ] Local LLM Lab / Scripts (`local-llm-lab/`, `scripts/`)
- [ ] Documentation / CI (`README*`, `docs/`, `.github/`)

## Verification

<!-- Paste the test/build commands you ran and their results. -->

- [ ] `cd personnel-workflow && mvn -B test`
- [ ] `cd agent-service-toolkit && uv run pytest`
- [ ] `cd agent-service-toolkit/workbench-ui && npm run typecheck && npm run build`

## Safety & Hygiene Checklist

- [ ] Preserves server-side authorization (`auth_version`), fail-closed auditing, and human confirmation boundaries
- [ ] Contains no real PII, secrets, `.env` files, or machine-specific local paths
- [ ] Documentation updated if behavior, endpoints, or configuration changed

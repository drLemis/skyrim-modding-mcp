# Project instructions

## Agent skills

### Issue tracker

Issues and specs live as GitHub issues. See `docs/agents/issue-tracker.md`.

### Triage labels

Canonical triage labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout. See `docs/agents/domain.md`.

## Workflow

- Keep the default branch (`master`) stable. Work on a short-lived feature branch and open a pull request.
- Run `uv run pytest -q` before you open a pull request.
- For changes to NIF or PEX parsing, also run `uv run python scripts/audit_vanilla.py` against a local Skyrim SE install when one is available.

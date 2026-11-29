# Migration Guide: API Gen → Datapi

**Repository rename:** `creova-gif/api-gen` → `creova-gif/datapi`

Datapi is the master brand for this project. *API Gen* is deprecated as a
public-facing brand name. This document covers what changed, what is preserved,
and what (if anything) existing users must do.

## What changed

| Area | Before | After |
| :--- | :--- | :--- |
| Repository URL | `github.com/creova-gif/api-gen` | `github.com/creova-gif/datapi` |
| Display brand | APIGen / API Gen | Datapi |
| Clone directory | `cd api-gen` | `cd datapi` |
| README / CONTRIBUTING links | `creova-gif/api-gen` | `creova-gif/datapi` |

## What is preserved

- **Git history, commits, branches, tags, and releases** — the repository was
  *renamed*, not recreated. All SHAs and history are unchanged, and release
  `v0.2.0` remains attached to the same tag.
- **The `datapi` package and CLI** — `datapi generate`, `datapi inspect`,
  `datapi diff`, `datapi studio`, and `datapi deploy` are unchanged.
- **The `apigen` compatibility layer** — `apigen` remains as a console-script
  alias (`apigen = "datapi.cli:main"` in `pyproject.toml`), `bin/apigen`
  forwards to `bin/datapi`, and `apigen.py` forwards to `datapi.cli:main`.
- **License** — MIT, unchanged.
- **Issues / PR history** — preserved with the rename.

## GitHub redirects

GitHub automatically redirects `creova-gif/api-gen` web URLs and git remotes to
`creova-gif/datapi`. Limitations:

- Redirects are a courtesy, not a guarantee — update persistent references
  (CI pins, docs, deploy scripts, `package.json`/workflow URLs) to the new name.
- If a *new* repository named `creova-gif/api-gen` is ever created, the
  redirect stops working. Avoid recreating the old name.
- Git remotes continue to work through the redirect, but updating is
  recommended:

  ```bash
  git remote set-url origin https://github.com/creova-gif/datapi.git
  ```

## Package and CLI compatibility

| Identifier | Status |
| :--- | :--- |
| `datapi` (console script) | Canonical |
| `apigen` (console script) | Deprecated alias — kept for compatibility, may be removed in a future major release |
| `python -m datapi` | Canonical module entry |
| `bin/datapi`, `datapi.py` | Canonical repo-local launchers |
| `bin/apigen`, `apigen.py` | Deprecated aliases forwarding to `datapi` |

No published PyPI package existed under `api-gen`, so no registry namespace
migration is required.

## Unresolved / external dependencies to check manually

- External services referencing the old URL (secrets, deploy targets, docs
  sites, badges outside this repo) must be updated by their owners — GitHub
  redirects cover links but not hard-pinned integrations.
- Dependabot and workflow files reference `creova-gif/datapi` after this
  cleanup; third-party consumers pinning `api-gen` URLs should update.

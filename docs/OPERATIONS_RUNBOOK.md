# Operations Runbook

Scope: operating `datapi` the CLI, generated services, and the `datapi serve`
scaffold. This repo has no hosted production service yet — the runbook covers
the shippable artifacts.

## Health verification

| Check | Command | Expected |
|---|---|---|
| CLI installed | `datapi --version` | `datapi 0.2.0` |
| Compiler healthy | `datapi inspect --data <file>` | schema table prints |
| Generated service | `curl /healthz` | `{"status":"healthy",...}` |
| Auth configured | `curl /resource` (no key) | 401 problem+json |
| Auth misconfigured | no `API_KEYS`/`API_KEY` set | 503 (fail-closed) |
| Gates | `ruff check --select E9,F` + `compileall` + `unittest discover` | clean / 124 OK |

## Common operations

### Regenerate after dataset drift
```bash
datapi heal --old prod_snapshot_v1.csv --new prod_snapshot_v2.csv \
    --report drift.json --consumer-dir consumers/   # exit 2 = breaking
datapi generate --data prod_snapshot_v2.csv --out api-v2 --auth api-key --db sqlite
datapi patch --diff drift.json --consumer-dir consumers/ --apply   # after human review
```

### Rotate API keys (generated service)
Update `API_KEYS` env JSON, restart/redeploy. Keys load per-request — no
warmup. Never put keys in the generated repo, Dockerfile, or terraform
non-sensitive vars.

### Cut a release
1. Bump `version` in `pyproject.toml`, update CHANGELOG.md.
2. `git tag v*.*.* && git push --tags` → release.yml publishes `datapi-cli` to
   PyPI via OIDC, builds sdist+wheel, creates the GitHub release.
3. Update `homebrew/datapi.rb` `@VERSION@` placeholder per docs/RELEASING.md.

## Incident responses

| Symptom | Likely cause | Action |
|---|---|---|
| All endpoints 503 | `API_KEYS`/`API_KEY` unset, or `API_KEYS` malformed JSON | set valid env, restart |
| 403 on writes | key lacks `write` scope | add `,write` to that key's scope string |
| 404 on valid-looking int IDs | non-integer path segment (`/widgets/abc`) | expected — 404 not 500 (fixed #24) |
| `heal` exits 2 | breaking schema drift | review report → regenerate + patch; do not ship old contract |
| `patch` produces no changes | field names don't match diff expectations | check `--name` override; diffs are name-sensitive |
| PyPI publish fails | Trusted Publisher not registered or SHA drift | see docs/RELEASING.md; verify workflow env `pypi` |
| sqlite seed re-appears | old build without `_datapi_meta` marker | regenerate; once-only seeding fixed in #24 |

## Backup & recovery

- **Compiler:** stateless; no backup needed. Source of truth is the dataset.
- **Generated sqlite service:** back up `DATABASE_PATH` file (operator's
  infra); restore = replace file + restart.
- **Consumer patches:** always commit consumer code before `--apply`; rollback
  = `git checkout`.

## Observability

Generated services are dependency-free; add your platform's logging/metrics.
Recommended minimum: request logging at the gateway, uptime probe on
`/healthz`, alert on 5xx ratio and on 401/403 anomalies (key probing).

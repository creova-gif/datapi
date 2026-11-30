# Test Report

Baseline recorded against `main` @ `443e51a` (post-#35 merge), Python 3.14,
macOS arm64, 2026-11-30. All commands run from repo root.

## Compiler suite (repo)

```
python3 -m unittest discover -s tests    →  124 tests, OK
ruff check --select E9,F datapi tests    →  clean
python3 -m compileall -q datapi tests    →  clean
```

| Suite | Tests | Covers |
|---|---|---|
| test_deployer.py | 25 | fly.toml, App Runner, Cloud Run Terraform, auth secret wiring |
| test_sqlite_storage.py | 13 | SQLiteStore CRUD, once-only seeding, atomic int-PK insert, JSON escaping, decimal kind, blank-cell normalization |
| test_serve.py | 11 | job API, content-type/Origin guards, artifact download, mock cap |
| test_relational_and_analytics.py | 11 | FK detection, DuckDB/SQLite analytics, identifier allowlisting |
| test_heal.py | 10 | SelfHeal parser, healthy exit-0, breaking exit-2, report (incl. empty), dry-run/apply patches |
| test_sdk.py | 10 | Python + TypeScript SDK generation |
| test_generator_protocol.py | 9 | AST validity, RFC 7807, cursor pagination, idempotency, Decimal, scoped auth, contract-suite + docs emission |
| test_patcher.py | 8 | TS/Python consumer patching, AST gate, dry-run |
| test_datapi.py | 7 | end-to-end generation incl. auth + mocks |
| test_e2e_integration.py | 7 | full generate→run cycles |
| test_cli_flags.py / test_cli_version.py / test_studio_dom.py / test_subresource_routes.py | 19 | CLI surface, `--version`, Studio DOM, FK subresource auth |

## Generated-project suite

Every generated project ships two test files. Verified on a `--db sqlite
--auth api-key` project over a 10k-row dataset:

```
pytest tests/   →  15 passed
```

- `tests/test_api.py` — functional CRUD/pagination/idempotency against TestClient.
- `tests/test_contract.py` — OpenAPI-conformance + hostile-input suite:
  spec declares 3.x + routes, list/item envelopes match declared schemas,
  404/422 are `application/problem+json`, hostile path inputs
  (`'; DROP TABLE…`, `../../etc/passwd`, `%00`, 4KB ids) return 400/404 never
  5xx, 8KB query params handled, non-object bodies → 422, auth contract
  rejects missing/wrong keys. POST check emitted only when `allow_create`.

## Security-relevant verification

- Scoped auth verified live: `read` key → GET 200 / POST 403; `read,write`
  key → 201; bogus key → 401; `API_KEY` merged during `API_KEYS` migration.
- `heal` exit codes verified: 0 healthy / 2 breaking / 1 bad consumer dir.
- Docker non-root check runs in CI (`id -u != 0` assertion).
- Memory-backend output verified byte-identical vs pre-sqlite main.

## Not yet covered (honest gaps)

- No coverage metric tooling wired into CI yet (unittest count only).
- No load/soak test beyond the in-process benchmarks in PERFORMANCE_REPORT.md.
- Studio DOM tests are shallow (6); no browser-driven Playwright suite.
- `serve` is tested as a local scaffold, not under concurrent load.

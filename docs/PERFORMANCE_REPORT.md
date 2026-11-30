# Performance Report

Measured 2026-11-30 on macOS arm64 (Apple Silicon), Python 3.11 (anaconda) for
the generated app, Python 3.14 for the compiler. In-process `TestClient`
latency — relative numbers, not production SLOs.

## Compiler throughput

| Operation | Input | Time |
|---|---|---|
| `datapi generate` (sqlite + auth + contract tests + docs + SDKs + terraform) | 10,000-row CSV, 8 columns | **0.28 s** |
| `datapi heal` diff + report | schema drift on small CSVs | <0.1 s |

Generation is single-pass string emission — effectively O(dataset columns +
rows sampled), bounded by schema inference which reads the full file for CSV.

## Generated service latency (sqlite backend, 10k rows, scoped auth on)

| Endpoint | Mean over 200 calls |
|---|---|
| `GET /products?limit=20` | 1.97 ms |
| `GET /products/5000` | 1.76 ms |
| `GET /products?q=Product+99&limit=10` | 1.20 ms |
| `GET /products?sort=price&order=desc&limit=20` | 1.16 ms |
| `POST /products` | 1.12 ms |

Notes:
- TestClient measures handler+serialization time; real uvicorn adds ~0.3–1 ms
  of ASGI overhead. These numbers show the generated code adds no meaningful
  per-request cost — the sqlite file backend keeps single-digit ms reads.
- `_load_api_key_scopes()` parses `API_KEYS` JSON per request. At measured
  latency this is negligible for typical key counts (<50); a very large key
  map would add linear cost per request — see KNOWN_LIMITATIONS.md.

## Test-suite wall time

| Suite | Time |
|---|---|
| Repo unittest suite (124 tests) | ~1.1–1.8 s |
| Generated-project pytest suite (15 tests) | ~0.5 s |

## Scaling characteristics

- **Compiler:** CPU- and I/O-bound on file read; no network, no external
  services — scales trivially with dataset file size for inference.
- **Generated `memory` backend:** O(n) list scans for search/sort; intended
  for ≤ ~100k rows or ephemeral dev.
- **Generated `sqlite` backend:** indexed PK lookups; pagination is keyset
  (cursor), not offset — no deep-scan degradation. Sort/filter on non-indexed
  columns is full-scan (SQLite), fine to mid-100k rows locally.
- **`datapi serve`:** synchronous local job runner; not load-tested as a
  multi-tenant service (scaffold status — KNOWN_LIMITATIONS.md).

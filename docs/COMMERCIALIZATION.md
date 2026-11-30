# Commercialization

## Model: open-core, honestly drawn

The compiler, generator, drift lifecycle (`diff`/`patch`/`heal`), Studio,
contract tests, and generated artifacts are **MIT-licensed open source**
(`LICENSE`). They are complete and useful forever — this is the wedge: a
developer can go CSV → authenticated documented deployed API without ever
paying us, and the generated code is theirs outright (no runtime lock-in, no
phone-home, no license callbacks).

The commercial layer is what sits **around** the compiler, not inside it:

| Layer | Status | Open source? |
|---|---|---|
| `datapi` CLI + generated services | Shipped (v0.2.0) | Yes — MIT |
| `datapi serve` control-plane scaffold | Shipped as local scaffold | Yes — MIT |
| Hosted generation/workspace service | Design (Approach B doc) | Planned commercial |
| Team workspaces, audit trails, org key management | Not built | Planned commercial |
| Managed drift monitoring (SelfHeal-as-a-service) | Local shipped; hosted not built | Planned commercial |

## Licensing

- **Core stays MIT.** No relicensing rug-pull: MIT on existing code is
  irrevocable, and the trust cost of a CLA-required "open source" product for
  a codegen tool would exceed the revenue benefit.
- **No CLA currently.** External contributions are covered by inbound=outbound
  (GitHub default). If hosted-service contributions ever need relicensing
  flexibility, introduce a CLA *before* accepting significant outside patches —
  flag as a decision for the first external-contributor milestone.
- **Optional deps:** `duckdb` is MIT — clean for commercial redistribution.

## Distribution channels (shipped)

- **PyPI** — `pip install datapi-cli` (name `datapi-cli`; `datapi` and
  `apigen` are taken on PyPI). OIDC Trusted Publisher release on `v*` tags.
- **Homebrew** — `brew install datapi` via `homebrew/datapi.rb` formula.
- **Docker** — generated projects ship their own Dockerfile; the CLI itself
  needs no container distribution.

## Developer onboarding (as shipped today)

```
pip install datapi-cli          # or: brew install datapi
datapi inspect --data my.csv    # 10 seconds to first insight
datapi generate --data my.csv --auth api-key --db sqlite --out myapi
cd myapi && pytest tests/       # 15 generated tests green
docker build -t myapi .         # deployable image
```

Time-to-first-value target: < 3 minutes from install to a running API —
verified end-to-end in RELEASE_EVIDENCE.md.

## Value metrics (for future metering — proposal, not implemented)

A hosted service would meter on **generated endpoints** and **drift events**,
not seats: the unit of value is a maintained API contract, not a login. See
PRICING_STRATEGY.md for the proposed structure.

## What we will NOT do

- No telemetry in the OSS CLI (permanent; it's the trust foundation).
- No generated-code lock-in (no runtime licenses, no proprietary imports).
- No "free tier that secretly requires a card" — the CLI is just free.

# Data Privacy

## Core posture: offline-first, zero telemetry

The `datapi` compiler runs **entirely on the operator's machine**. `inspect`,
`generate`, `diff`, `patch`, `heal`, `studio`, and `deploy` make **zero
outbound network requests** and collect **no telemetry, analytics, crash
reports, or usage metrics** of any kind. Datasets never leave the local
filesystem unless the operator explicitly deploys generated output.

## Data flows

| Flow | Where data goes | Third parties |
|---|---|---|
| `datapi inspect/generate/diff/patch/heal` | Local filesystem only | None |
| `datapi studio` | Browser local only (static HTML, no backend) | None |
| `datapi serve` | Loopback HTTP on the operator's machine | None |
| Generated service deployment | Operator-chosen cloud (GCP/AWS/Fly) | Operator's own cloud account |
| PyPI/Homebrew distribution | Release artifacts only (no user data) | PyPI, GitHub |

## Sample records in generated artifacts

Generated `app/main.py` embeds up to ~5 sample dataset rows as seed data, and
`README`/`docs` may quote inferred field names. **Operators must treat
generated output as containing a sample of the source dataset** — review
before publishing a generated repo or image. `docs/RELEASING.md` covers this.

## PII in datasets

Datapi does not classify, detect, redact, or transform PII. If a source
dataset contains personal data:

- It flows verbatim into generated seed records and the SQLite database file.
- Generated services will expose it via the API under whatever auth policy was
  generated — enforce `--auth api-key` and scope keys appropriately.
- Operators are the data controller for their generated services; Datapi is
  tooling, not a processor, in the open-source path.

## Retention & deletion

- **CLI:** all state is files the operator owns; deleting the generated
  directory and source copies removes everything. No hidden caches, no home-
  directory state, no phone-home deletion checks.
- **Generated services:** the `sqlite` backend stores data at `DATABASE_PATH`
  on the operator's infra; deletion = deleting that file/volume. `memory`
  backend holds data only for process lifetime.
- **`datapi serve`:** job artifacts live under `jobs/` in the working dir;
  delete the directory to purge.

## Subprocessors

The open-source path has **none** — no subprocessors, no hosted storage, no
third-party data sharing. (Any future hosted offering will document its own
subprocessor list in COMMERCIALIZATION.md before launch.)

## Secrets

`API_KEY`/`API_KEYS` are read from the runtime environment only — never
written into generated source, Terraform variables are `sensitive` with no
defaults, and nothing is logged. See SECURITY.md and THREAT_MODEL.md.

# Design System — datapi

## Source-of-truth hierarchy

1. **`docs/BRAND_KIT.md`** — canonical identity: name casing, mark geometry,
   token hex values, typography, positioning language. Disputes resolve here.
2. **`docs/brand-kit.html`** — interactive rendering of the same kit (asset downloads).
3. **`docs/DESIGN_SYSTEM_AND_UX_SPEC.md`** — Studio UX architecture spec (flows, personas, interaction budgets).
4. **`datapi/studio/index.html`** + `datapi/studio/assets/` — production implementation.
5. **`tests/test_studio_dom.py`** — executable brand invariants (banned claims, handler completeness); must stay green.

## Identity

- Name: **`datapi`**, always lowercase. Tagline: *"Build APIs. Keep them reliable."*
- Mark: three rounded bars — two Cobalt structure bars + one Pulse Mint signal bar; clearspace = one bar width.
- Positioning contract: **human-gated** reliability. Banned claims ("autonomous", "self-healing", "self-maintaining") are enforced by `test_no_banned_brand_claims_or_legacy_names`.

## Tokens (canonical, from BRAND_KIT §3)

| Token | Hex | Role |
|---|---|---|
| `--inkwell` | `#0A0F1E` | Deep surface / terminal bg |
| `--inkwell-deep` | `#060A15` | Canvas / gutters |
| `--panel` / `--panel-2` | `#0E1528` / `#111A30` | Panels, hover, elevated cards |
| `--line` | `#1E2A45` | Borders, dividers |
| `--signal` | `#2348D8` | Primary brand accent, CTA |
| `--signal-soft` | `#5F7CE6` | Links, hovers |
| `--mint` | `#3DDC97` | Success, live status, 200 OK |
| `--paper` | `#F5F7FA` | Inverted surfaces |
| `--slate` / `--slate-light` | `#5A6478` / `#93A0B8` | Muted labels, secondary text |
| `--text` | `#E9EDF5` | High-contrast body/headings |
| `--danger` | `#FF5C5C` | Errors, breaking-diff badges, 5xx |

Type: **Instrument Sans** (display/headings 600–700; UI 400–600, fallback `-apple-system`); **IBM Plex Mono** (code/numbers, fallback `ui-monospace`, Menlo).

## Implementation state

- Studio (`datapi/studio/index.html`, ~3.2k lines) uses the brand hex values via
  Tailwind arbitrary values (`bg-[#3DDC97]`), zero build step — consistent with
  the "standalone, zero-dep, statically hostable" distribution spec.
- SVG assets (`datapi-mark`, `datapi-logo`, `datapi-favicon`, `datapi-app-icon`)
  ship inside the wheel (`package-data`).
- Generated apps' docs UIs (Scalar/Swagger/ReDoc) use stock themes — brand
  reskin is a roadmap item, not shipped.

## Rules for contributors

- New UI surfaces reuse the token hexes above; no new accent colors.
- Keep the zero-build static-distribution property of Studio.
- Positioning copy must pass the banned-claims test — human-gated language only.
- Contrast: `--text` on `--inkwell`/`--panel` passes WCAG AA; `--slate` is for
  non-essential labels only (see UX_AUDIT for flagged pairs).

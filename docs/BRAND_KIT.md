# datapi — Official Brand Identity & Design System

> "Build APIs. Keep them reliable."

This document details the visual identity, design tokens, logo rules, and typography for **datapi** (derived from the official `docs/brand-kit.html`).

---

## 1. Identity & Wordmark

- **Company & Tool Name**: `datapi`
- **Casing**: Strictly lowercase (**datapi**). Never capitalize as "Datapi", "DataPI", or "DataApi".
- **Typography**: Instrument Sans Bold (`font-weight: 700`), tight tracking (`letter-spacing: -0.02em` / `-2px`).
- **Tagline**: *"Build APIs. Keep them reliable."*
- **Positioning**: The schema-to-API engine that turns raw data files into containerized microservices, type-safe SDKs, and human-gated drift patches in sub-50ms. Never "autonomous", never "self-healing" — patches are verified, merges stay human.

---

## 2. The Mark: Three Signal Bars

The logo mark is three vertical rounded bars — the data waveform:
- **Structure Bars**: Two Cobalt (`#2348D8`) bars at `(96, 176, 72×168)` and `(220, 96, 72×320)`, `rx: 36px` — the tall center bar carries the load.
- **Signal Bar**: One Pulse Mint (`#3DDC97`) bar at `(344, 216, 72×128)`, `rx: 36px` — the live signal riding the structure.
- **Meaning**: Structure (cobalt) carrying live data (mint). The third bar is the one that moves.

### Clearspace Rule
Clearspace is **one bar width** on all sides. Nothing enters it — no type, no rules, no other marks.

---

## 3. Color Palette & Design Tokens

| Token | Hex Value | Role / Usage |
|---|---|---|
| `--inkwell` | `#0A0F1E` | Primary deep surface, terminal background, icon tiles |
| `--inkwell-deep`| `#060A15` | Canvas background, activity bar, editor gutter |
| `--panel` | `#0E1528` | Window titlebar, panels, active tabs, dropdown menus |
| `--panel-2` | `#111A30` | Hover states, elevated cards, interactive containers |
| `--line` | `#1E2A45` | Structural borders, splitters, dividers |
| `--signal` | `#2348D8` | Primary brand accent (cobalt), primary CTA, active tab indicator |
| `--signal-soft`| `#5F7CE6` | Links, secondary accents, hover highlights |
| `--mint` | `#3DDC97` | Live agent status, success states, data nodes, 200 OK |
| `--paper` | `#F5F7FA` | Inverted surfaces, contrast documentation |
| `--slate` | `#5A6478` | Muted labels, line numbers, inactive controls |
| `--slate-light`| `#93A0B8` | Secondary body text, timestamps, breadcrumb paths |
| `--text` | `#E9EDF5` | High-contrast body text, headings, code editor text |
| `--danger` | `#FF5C5C` | Error toasts, breaking schema diff badges, 500 status |

---

## 4. Typography Scale

- **Display & Headings**: `Instrument Sans` (600, 700)
- **Body & UI**: `Instrument Sans`, `-apple-system`, `system-ui`, sans-serif (400, 500, 600)
- **Code & Numbers**: `IBM Plex Mono`, `ui-monospace`, `SF Mono`, Menlo, monospace

---

## 5. Asset Files

- `datapi/studio/assets/datapi-mark.svg` — The three-bar mark
- `datapi/studio/assets/datapi-logo.svg` — Horizontal lockup with wordmark
- `datapi/studio/assets/datapi-favicon.svg` — Browser favicon
- `datapi/studio/assets/datapi-app-icon.svg` — 512x512 rounded tile icon
- `docs/brand-kit.html` — Interactive brand kit presentation with one-click downloads

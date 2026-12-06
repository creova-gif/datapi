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

## 2. The Mark: API Brackets

The logo mark is a pair of API brackets carrying three signal bars — the request/response boundary with live data flowing through it (`viewBox="0 0 56 40"`):
- **Brackets**: Two chevron strokes `M14 7 L6 20 L14 33` and `M42 7 L50 20 L42 33` at `stroke-width: 4.5`, `stroke-linecap/join: round`.
- **Signal Bars**: Three vertical bars between the brackets — `19,24 4×9`, `26,18 4×15`, `33,26 4×7`, all `rx: 1`. The center bar is the tallest; the right bar renders in a lighter tint (`#F5B84C`) as the "live" signal.
- **On accent tiles** (favicon, app icon): brackets and bars render in On-Accent ink (`#1A1206`) on Amber (`#E8930C`), with the right bar in Paper (`#FFFFFF`).
- **Meaning**: Brackets = the API boundary; bars = the payload. Brackets contain, bars transmit.

### Clearspace Rule
Clearspace is **one bracket height** on all sides. Nothing enters it — no type, no rules, no other marks.

---

## 3. Color Palette & Design Tokens

| Token | Hex Value | Role / Usage |
|---|---|---|
| `--canvas` | `#0D0F12` | Deepest surface, gutter, terminal background |
| `--inkwell` | `#16191E` | Primary dark surface, icon tiles |
| `--panel` | `#1B1F26` | Window titlebar, panels, active tabs, dropdown menus |
| `--panel-2` | `#20242C` | Hover states, elevated cards, interactive containers |
| `--line` | `#2A2F37` | Structural borders, splitters, dividers |
| `--signal` | `#F0A93B` | Primary brand accent on dark surfaces (amber-dark), primary CTA, active indicator |
| `--signal-ink`| `#1A1206` | Text/icons on amber fills (on-accent) |
| `--signal-soft`| `#F5B84C` | Lighter amber tint — "live" bar, highlights |
| `--accent` | `#E8930C` | Brand amber on light surfaces |
| `--accent-ink`| `#8A5A00` | Amber text/links on light surfaces (contrast-safe) |
| `--accent-subtle`| `#FBF1DE` | Amber wash backgrounds on light surfaces |
| `--mint` | `#3DDC97` | Live agent status, success states, data nodes, 200 OK |
| `--paper` | `#F5F6F7` | Light canvas ground |
| `--slate` | `#7A828D` | Muted labels, line numbers, inactive controls |
| `--slate-light`| `#B9C0C9` | Secondary body text, timestamps, breadcrumb paths |
| `--text` | `#E8EAED` | High-contrast body text, headings, code editor text |
| `--danger` | `#FF5C5C` | Error toasts, breaking schema diff badges, 500 status |

---

## 4. Typography Scale

- **Display & Headings**: `Instrument Sans` (600, 700)
- **Body & UI**: `Instrument Sans`, `-apple-system`, `system-ui`, sans-serif (400, 500, 600)
- **Code & Numbers**: `IBM Plex Mono`, `ui-monospace`, `SF Mono`, Menlo, monospace

---

## 5. Asset Files

- `datapi/studio/assets/datapi-mark.svg` — The API-brackets mark
- `datapi/studio/assets/datapi-logo.svg` — Horizontal lockup with wordmark
- `datapi/studio/assets/datapi-favicon.svg` — Browser favicon
- `datapi/studio/assets/datapi-app-icon.svg` — 512x512 rounded tile icon
- `docs/brand-kit.html` — Interactive brand kit presentation with one-click downloads

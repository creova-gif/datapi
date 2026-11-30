# UX Audit — datapi surfaces

Audited 2026-11-30 against `docs/DESIGN_SYSTEM_AND_UX_SPEC.md` and WCAG 2.1 AA.

## Surfaces

| Surface | Scope |
|---|---|
| `datapi studio` (single-file SPA) | Dataset drop → schema preview → request simulator → ZIP export |
| `datapi` CLI | 7 subcommands, `--help`, `--version` |
| Generated app docs | `/scalar`, `/docs` (Swagger), `/redoc` |
| Generated README + OpenAPI | Onboarding docs for generated projects |

## Findings

### Studio

| # | Severity | Finding |
|---|---|---|
| 1 | High | **No ARIA attributes** — grep finds zero `aria-*`/`role=` in `index.html`. Screen readers get no landmarks, live regions, or control labels. Spec claims WCAG 2.1 AA; implementation is below it. |
| 2 | Medium | Keyboard support is partial: `Escape` closes overlays and Ctrl+Enter sends requests, but no focus management after dialogs/menus, and icon-only controls lack focusable names. |
| 3 | Medium | Dark theme only — no `prefers-color-scheme` handling or light theme. Acceptable for a dev tool but inconsistent with the spec's "accessibility" claims. |
| 4 | Low | Token values are inlined as Tailwind arbitrary hex (`bg-[#3DDC97]`, 142 uses of mint) instead of CSS variables — rebranding means a sweep; acceptable for the single-file constraint, document it. |
| 5 | Low | `--slate` (`#5A6478`) on `--inkwell` is ~4.0:1 — below AA for body text; it is used for muted labels only, borderline acceptable. `--slate-light` is compliant. |
| 6 | Info | DOM consistency tests exist (`test_studio_dom`): all `onclick` handlers resolve, banned brand claims enforced. Good regression net. |

### CLI

| # | Severity | Finding |
|---|---|---|
| 7 | Low | `datapi inspect`/`generate` help text is terse; examples exist in README but not in `--help` epilog. TTHW target (<30s) would benefit from inline examples. |
| 8 | Info | `serve` warns on non-loopback bind (added with the scaffold hardening). |

### Generated app

| # | Severity | Finding |
|---|---|---|
| 9 | Medium | Scalar/Swagger/ReDoc UIs are stock-themed, not datapi-branded — the generated product's "first impression" carries no brand. |
| 10 | Low | Generated README covers run/auth/db but not the full flag surface (pagination, idempotency, subresources) — developers must read main.py. |

## Verdict

Design *system* is coherent and enforced by tests; Studio is a distinctive,
non-generic UI that matches the spec's TTHW and transparency goals. The gap list
is **accessibility (aria/focus), light theme, generated-app brand skin** — all
non-blocking for the OSS CLI wedge, queued on the roadmap.

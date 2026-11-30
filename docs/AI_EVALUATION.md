# AI Evaluation

## Verdict: not applicable by design — and that is the product claim

Datapi is a **deterministic compiler**, not an LLM system. No model inference,
no prompt templates, no stochastic generation, no agentic loops exist anywhere
in the pipeline. The schema→plan→emit path is pure function over the input
dataset and declared intent flags.

This is deliberate (see `docs/adr/0001-deterministic-codegen-and-zero-dep-core.md`
and `docs/BRAND_KIT.md` voice rules): a codegen tool that emits different
output on re-runs cannot be reviewed, diffed, or trusted in CI. The brand kit
explicitly forbids "autonomous/self-healing AI" positioning — SelfHeal is a
human-gated verification loop, not an agent.

## Determinism verification (the "eval" that matters here)

| Check | Evidence |
|---|---|
| Byte-identical regeneration | `tests/test_generator_protocol.py` and the sqlite-backend work verify generated `main.py`/Dockerfile are byte-identical across runs and across the memory-backend baseline vs `main` |
| AST validity of every emission | Every generated `main.py`, `test_api.py`, `test_contract.py` is parsed by `ast.parse` in tests before behavioral assertions |
| Contract conformance | Generated `tests/test_contract.py` loads the emitted `openapi.json` and asserts the live service honors declared routes, response envelopes, RFC 7807 shapes, and auth contracts |
| Patcher correctness | `datapi patch` validates every write via `ast.parse`; invalid output raises instead of writing |

## Where AI could enter later (evaluation criteria, pre-registered)

If a future feature embeds model assistance (e.g., intent-planning help in
Studio, field-description enrichment), the gate is:

1. The deterministic core must remain the source of truth — model output may
   propose, never emit directly.
2. All model output passes the same `ast.parse` + contract-test pipeline as
   human-authored templates.
3. Eval suite: golden datasets → expected artifacts, regression-compared in
   CI; no probabilistic acceptance without a recorded eval plan and threshold.
4. Prompt-injection boundary: dataset field names are attacker-controlled;
   any future prompt construction must treat them as untrusted input
   (THREAT_MODEL.md T1).

Until such a feature exists, there is nothing to evaluate — and marketing
that implies otherwise would violate the epistemic-honesty rule in AGENTS.md.

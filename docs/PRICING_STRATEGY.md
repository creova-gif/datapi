# Pricing Strategy

**Status: proposal.** No billing exists today — this is the evidence-backed
design for the hosted layer, clearly separated from validated willingness to
pay (none collected yet; treat all price points as hypotheses to test).

## Market anchors (see COMPETITIVE_ANALYSIS.md)

| Competitor | Entry price | Model | Datapi angle |
|---|---|---|---|
| Postman | Free → $14/user/mo | per-seat collaboration | not seat-based |
| Hasura Cloud | Free → $99/mo | per-project + usage | targets Postgres, not files |
| Supabase | Free → $25/mo | hosted project | DB-first, not dataset-first |
| Apollo GraphOS | Free → ~$49+/mo | graph ops usage | GraphQL-only |
| Retool / Internal | Free → $10-20/user/mo | per-seat | different buyer (internal tools) |

Common complaints in the space: per-seat pricing punishes API consumers,
usage pricing is opaque, and "generate an API" tools trap you in their
hosted runtime — the exact lock-in Datapi's generated-code model avoids.

## Proposed structure

```
FREE (OSS, forever):   The full datapi CLI — generate, test, heal, deploy
                       artifacts, Studio. No account, no limits.

TEAM  (proposed ~$49/mo):  Hosted workspace (Approach B): shared projects,
                           versioned contracts, drift reports in a dashboard,
                           up to 5 managed API contracts.
                           Meter: managed contracts + drift events.

BUSINESS (proposed ~$199/mo):  Unlimited contracts, scheduled SelfHeal checks
                           (CI-nightly drift gates as a service), scoped-key
                           management UI, SSO, audit log, SLA.

ENTERPRISE (custom):   Self-hosted control plane, air-gapped generation,
                       custom auth policies (OIDC/RBAC in generated code),
                       support + onboarding.
```

## Why metering on contracts/drift, not seats

- The buyer's value scales with *maintained API contracts*, not people logged
  in. Seats would tax the audience the tool saves (backend engineers).
- Drift events are a natural usage unit: each `heal` run that detects and
  stages repairs is a discrete delivered value — measurable, honest, and
  already produced by the shipped CLI as a countable artifact (drift JSON).

## Infrastructure cost basis

Hosted generation is CPU-seconds + object storage for artifacts — cheap
(~$0.001–0.01/generation at Cloud Run pricing). The real cost drivers would be
storage of versioned contracts and scheduled drift scanning. At $49/mo the
margin is wide; the constraint is engineering time, not infra.

## Validation plan (before any price is charged)

1. Waitlist/landing page conversion test at the proposed price points.
2. 10 design-partner interviews: "what would you pay to never write a CRUD
   endpoint again, and to be paged when your contract drifts?"
3. Publish pricing only when ≥5 design partners commit at the Team tier.

**No prices are live. The OSS CLI is free and stays free.**

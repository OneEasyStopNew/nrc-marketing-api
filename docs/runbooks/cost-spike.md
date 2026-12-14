# Quota or cost spike, and the generation pause (NRC-26)

Alerts: `ProviderBudgetNearlyUsed`, `ProviderBudgetExhausted`, `SpendRateSpike`,
`TenantsHittingCreditCeiling`.

## The limits that already cap spend

| Limit | Setting (staging) | At the limit |
|---|---|---|
| Spend per provider, all tenants | `GENERATION_GLOBAL_BUDGET_USD` (default $40) | the job fails `BUDGET_EXHAUSTED` before submit |
| Price of one image | `GENERATION_MAX_COST_USD_PER_IMAGE` (default $0.10) | fails `COST_ABOVE_LIMIT` before submit |
| Credits per tenant per 24 h | `GENERATION_DAILY_CREDIT_CEILING_PER_TENANT` (100) | 429 `GENERATION_LIMIT_REACHED`, reason `CREDIT_CEILING` |
| Active jobs per tenant | `GENERATION_MAX_ACTIVE_JOBS_PER_TENANT` (default 2) | 429, reason `ACTIVE_JOB_LIMIT` |
| Generations in flight per provider | `GENERATION_MAX_IN_FLIGHT_PER_PROVIDER` (default 4) | the job waits, then `DEADLINE_EXCEEDED` |
| Worst case of one validation check (all its calls) | `VALIDATION_MAX_COST_USD_PER_CHECK` ($0.05) | call not made, run needs review (`VALIDATION_COST_LIMIT`) |
| Validation spend per tenant per 24 h | `VALIDATION_DAILY_BUDGET_USD_PER_TENANT` ($15) | 429 `VALIDATION_DAILY_BUDGET_REACHED`; in the worker, each paid call is reserved first and refused past it (run needs review) |

Every one has a hard upper bound in `app/core/config.py`, so a typo can't remove a cap.
`provider_spend` holds reserved (submitted, unsettled) and committed (billed) micro-USD per
provider.

## Triage

```sql
-- Validation spend per tenant in the last 24 hours (owner role)
-- (reserved rows count their worst case until settled)
SELECT tenant_id, purpose, model_id, state, count(*) AS calls, sum(cost_usd_micros) / 1e6 AS usd
FROM validation_spend WHERE created_at > now() - interval '24 hours'
GROUP BY 1, 2, 3, 4 ORDER BY usd DESC;

-- Budget use per provider (owner role, or marketing_worker)
SELECT provider, reserved_usd_micros / 1e6 AS reserved_usd,
       committed_usd_micros / 1e6 AS committed_usd, updated_at
FROM provider_spend;

-- Who is generating: jobs per tenant in the last hour (owner role)
SELECT tenant_id, count(*) AS jobs, sum(provider_cost_estimate_usd_micros) / 1e6 AS est_usd
FROM jobs WHERE created_at > now() - interval '1 hour'
GROUP BY tenant_id ORDER BY jobs DESC;
```

- One tenant far above the others: check it is real use with the client team. The ceiling
  already stops it at 100 images a day; lower `GENERATION_DAILY_CREDIT_CEILING_PER_TENANT` if needed.
- Estimates above the pinned price (`provider_cost_estimate_usd_micros`): Higgsfield changed its
  price or the model changed. Lower `GENERATION_MAX_COST_USD_PER_IMAGE` and raise it with the
  team before more jobs run.
- Committed spend far above the sum of estimates: reconcile with the Higgsfield billing page
  (`nrc-job-<job id>` keys) before anything else.

## Generation pause (emergency stop for provider spend)

Stops every Higgsfield call at once; the API keeps serving and accepted jobs wait.

```bash
# KEDA off (staging today)
kubectl -n nrc-marketing scale deploy/connector-worker --replicas=0
# KEDA on: scaling the Deployment by hand is undone by KEDA, so pause it instead
kubectl -n nrc-marketing annotate scaledobject connector-worker autoscaling.keda.sh/paused-replicas="0" --overwrite
```

While paused, new jobs still get 202 and hold credits. When the worker comes back, jobs past
their 15 min deadline that never reached Higgsfield fail `DEADLINE_EXCEEDED` with credits
released; accepted ones carry on polling. The next `helm upgrade` puts the replica count back,
so tell whoever deploys. To keep generation off across deploys, set
`GENERATION_GLOBAL_BUDGET_USD` to `0` in `values-staging.yaml` instead: every submit then fails
`BUDGET_EXHAUSTED` with nothing billed.

Resume: `kubectl -n nrc-marketing scale deploy/connector-worker --replicas=1`, or remove the
annotation (`autoscaling.keda.sh/paused-replicas-`).

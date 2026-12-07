# Emergency publish pause (pending NRC-14)

Publishing to Meta is NRC-14 and is not built: `connect` answers 501 and nothing is ever posted
to an ad account. There is nothing to pause today. This page records the control NRC-14 has to
ship with, so the runbook exists before the feature does.

## Intended control

- One switch per environment, `PUBLISHING_PAUSED`, plus a per-tenant pause, both stored in the
  database (not only an environment variable), so they apply within seconds without a deploy.
- While paused: `POST` publish requests get 503 `PUBLISHING_PAUSED`; the publish worker leases
  no publish events; scheduled posts stay scheduled. Nothing is cancelled or lost, and resuming
  publishes what is still due.
- Setting or clearing the pause is an audited operator action (who, why, when), like
  `scripts/job_operations.py`, and is logged at WARNING so it shows in the alert stream.
- A test proves a paused environment makes no call to Meta.

## Until then

Generation spend has its own stop: the generation pause in [cost-spike.md](cost-spike.md).

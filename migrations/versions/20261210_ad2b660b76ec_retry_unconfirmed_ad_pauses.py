"""Let the worker retry ad pauses Meta has not confirmed (NRC-52 review).

ad_runs_to_pause() also returns runs that are UNKNOWN with a PAUSE claim on a campaign: a pause
whose answer was lost, or the re-pause after a late activation that Meta did not confirm. The
worker pauses them again until Meta confirms. reason: EMERGENCY_STOP or RECRUITMENT_ENDED as
before, otherwise the run's own pause_reason (MANUAL when none was recorded). A run whose stop
Meta refused for good (UNKNOWN/PAUSE_REFUSED) is never picked again: an operator pauses it in Ads
Manager or retries it with POST /ad-runs/{id}/pause.

CREATE OR REPLACE keeps the signature, so the REVOKE from PUBLIC and the worker's EXECUTE from
cffa90ce0c04 stay; downgrade puts that revision's body back. No table changes.

down_revision is the end of the release chain (NRC-65 IRB optional, 057e0b4c6512), so the
worker retry can be tested on staging with the chain.

Revision ID: ad2b660b76ec
Revises: 057e0b4c6512
Create Date: 2026-12-10 10:42:49.823385
"""

from collections.abc import Sequence

from alembic import op

revision: str = "ad2b660b76ec"
down_revision: str | None = "057e0b4c6512"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RECRUITMENT_OVER = """(
        latest.recruitment_status IS NULL
        OR latest.recruitment_status = 'closed'
        OR latest.recruitment_ends_at <= clock_timestamp()
    )"""
_FROM = """
    FROM public.ad_runs AS r
    LEFT JOIN public.tenant_ad_controls AS c ON c.tenant_id = r.tenant_id
    LEFT JOIN LATERAL (
        SELECT s.recruitment_status, s.recruitment_ends_at
        FROM public.study_snapshots AS s
        WHERE s.tenant_id = r.tenant_id AND s.study_id = r.study_id
        ORDER BY s.version DESC
        LIMIT 1
    ) AS latest ON true"""
_HEADER = """
CREATE OR REPLACE FUNCTION ad_runs_to_pause(batch integer)
RETURNS TABLE (ad_run_id uuid, tenant_id uuid, reason text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$"""
_FOOTER = """
    ORDER BY r.updated_at
    LIMIT LEAST(GREATEST(batch, 1), 100)
$$
"""

RETRYING = f"""{_HEADER}
    SELECT r.id, r.tenant_id,
           CASE WHEN c.stopped THEN 'EMERGENCY_STOP'
                WHEN {_RECRUITMENT_OVER} THEN 'RECRUITMENT_ENDED'
                ELSE coalesce(r.pause_reason, 'MANUAL') END{_FROM}
    WHERE (
        (r.state = 'ACTIVE' OR (r.state = 'UNKNOWN' AND r.meta_campaign_id IS NOT NULL))
        AND coalesce(r.state_code, '') <> 'PAUSE_REFUSED'
        AND (coalesce(c.stopped, false) OR {_RECRUITMENT_OVER})
    ) OR (
        r.state = 'UNKNOWN' AND r.pending_operation = 'PAUSE' AND r.meta_campaign_id IS NOT NULL
    ){_FOOTER}"""

PREVIOUS = f"""{_HEADER}
    SELECT r.id, r.tenant_id,
           CASE WHEN c.stopped THEN 'EMERGENCY_STOP' ELSE 'RECRUITMENT_ENDED' END{_FROM}
    WHERE (r.state = 'ACTIVE' OR (r.state = 'UNKNOWN' AND r.meta_campaign_id IS NOT NULL))
      AND (coalesce(c.stopped, false) OR {_RECRUITMENT_OVER}){_FOOTER}"""


def upgrade() -> None:
    op.execute(RETRYING)


def downgrade() -> None:
    op.execute(PREVIOUS)

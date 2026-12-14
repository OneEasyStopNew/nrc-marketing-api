"""NRC Connect's recruitment stages and the stage groups marketing stores (NRC-54).

The recruitment module (the patient front door release) moves each lead through 16 eClinPro
stages, from lead to enrolled, and every lead carries its ad's campaign code (NRC-63). It reports
to marketing through record_stage_counts: how many people reached each stage, per campaign code
and moment. Here each stage is folded into its group (STAGE_GROUPS) and each moment into the ad
account's reporting day, then the one writer saves the totals with source recruitment_module.
Counts only cross: a code, a stage name, a moment and a number.

A stage missing from STAGE_GROUPS refuses the whole call (UnmappedRecruitmentStageError), so a
new or renamed stage is never counted in a guessed group. Adding the stages needs no migration:
the groups are the stored columns.
"""

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnmappedRecruitmentStageError
from app.models.recruitment_results import ImportVia, ResultSource, StageGroup
from app.schemas.recruitment_results import MAX_COUNT, RecruitmentCounts, RecruitmentImportReport
from app.services.recruitment_writer import TotalsRow, WriteRun, reporting_days, write_totals

# TODO(NRC-54): the 16 eClinPro recruitment stage names, each mapped to its StageGroup. Asked
# of Prabhu on 10 Dec. Empty until the list arrives, so every stage is refused, never guessed.
STAGE_GROUPS: Final[Mapping[str, StageGroup]] = MappingProxyType({})
MODULE_ACTOR: Final = "nrc-connect-recruitment"
MODULE_LABEL: Final = "NRC Connect recruitment module"
_CODE: Final = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)


@dataclass(frozen=True, slots=True)
class StageCount:
    # How many people with this campaign code reached this stage at this moment.

    campaign_code: str
    stage: str
    occurred_at: datetime
    count: int

    def __post_init__(self) -> None:
        if not _CODE.fullmatch(self.campaign_code):
            raise ValueError("campaign_code must be 1 to 64 letters, digits, '-' or '_'")
        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must carry its time zone")
        if not 0 <= self.count <= MAX_COUNT:
            raise ValueError(f"count must be from 0 to {MAX_COUNT}, not {self.count}")


def group_of(stage: str, stage_groups: Mapping[str, StageGroup] = STAGE_GROUPS) -> StageGroup:
    """The group of one stage.

    Raises:
        UnmappedRecruitmentStageError: the stage is not mapped.
    """
    group = stage_groups.get(stage)
    if group is None:
        raise UnmappedRecruitmentStageError(details={"stages": [stage]})
    return group


async def record_stage_counts(
    db: AsyncSession,
    tenant_id: UUID,
    counts: Sequence[StageCount],
    *,
    stage_groups: Mapping[str, StageGroup] = STAGE_GROUPS,
) -> RecruitmentImportReport:
    """Save the recruitment module's stage counts as totals per code, day and stage group.

    A call replaces the stored totals of every (code, day) it covers, so it must carry all the
    counts of those days. Codes on no ad run in the tenant are skipped and listed.

    Raises:
        UnmappedRecruitmentStageError: a stage is not in stage_groups; nothing is written.
    """
    unmapped = sorted({item.stage for item in counts if item.stage not in stage_groups})
    if unmapped:
        raise UnmappedRecruitmentStageError(details={"stages": unmapped})
    days = await reporting_days(
        db, tenant_id, [(item.campaign_code, item.occurred_at) for item in counts]
    )
    totals: dict[tuple[str, date], dict[str, int]] = defaultdict(
        lambda: dict.fromkeys((group.value for group in StageGroup), 0)
    )
    for item, found in zip(counts, days, strict=True):
        totals[(item.campaign_code, found.day)][stage_groups[item.stage].value] += item.count
    keys = sorted(totals)
    rows = [
        TotalsRow(line, code, day, RecruitmentCounts(**totals[(code, day)]))
        for line, (code, day) in enumerate(keys, start=1)
    ]
    canonical = json.dumps(
        [[code, day.isoformat(), totals[(code, day)]] for code, day in keys],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    run = WriteRun(
        tenant_id=tenant_id,
        actor=MODULE_ACTOR,
        source=ResultSource.RECRUITMENT_MODULE,
        via=ImportVia.MODULE,
        label=MODULE_LABEL,
        dry_run=False,
        digest=hashlib.sha256(canonical.encode()).hexdigest(),
    )
    return await write_totals(db, run, rows)

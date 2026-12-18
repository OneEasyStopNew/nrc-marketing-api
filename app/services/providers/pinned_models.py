# Approved Higgsfield models and their pinned settings (F24, Vishnu's review of 17 Nov 2026).
# Plain data with no client imports, so the API can list models and check requests without
# loading the provider adapter (provider calls run only in the worker).

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from types import MappingProxyType
from typing import Final

from app.models.enums import ImageKind
from app.services.providers.prompt_templates import PromptTemplate


@dataclass(frozen=True, slots=True)
class PinnedModel:
    """The approved configuration of one model (F24, Vishnu's review of 17 Nov 2026).

    Every request to the model sends exactly `params`, never a provider default and never a
    caller's override, so the free /estimate prices the same body that is submitted.
    """

    aspect_ratios: frozenset[str]
    params: Mapping[str, str]
    # The whole prompt sent (template plus brief): the provider's limit, or ours if it has none.
    max_prompt_chars: int
    # TODO(F28, Firoz): temporary room kept for the server-side style template, which isn't built
    # yet. Remove when templates are stored per version: compute the brief room from the actual
    # template length instead, and update test_brief_room_leaves_space_for_the_template.
    template_reserve_chars: int
    # The style template for a draft with no image text and for one with, picked from the draft
    # (GENERATION_PROMPT_TEMPLATES_ENABLED on). None: the model is not used for that kind, so a
    # request of that kind is refused before anything is estimated: no image goes out without
    # its template. Marketing Studio and Soul 2 do no image text; Ideogram does only that.
    no_text_template: PromptTemplate | None
    text_template: PromptTemplate | None
    # Shown in the web app's model picker, so the frontend never hard-codes model names.
    label: str
    # Provider estimate for one image at 1:1 with a typical template-plus-brief prompt, and the
    # day it was checked. An estimate, never the billed amount (that comes from reconciliation).
    estimated_usd_per_image: Decimal
    price_checked_at: date
    # False when the provider prices by tokens, so the actual estimate varies with the prompt
    # and ratio; each job is still estimated exactly before submission.
    price_is_fixed: bool
    # What the picker shows as the recommended model for each kind of draft, None for neither.
    recommended_for: ImageKind | None = None

    @property
    def text_in_image(self) -> bool:
        # Renders the draft's image text.
        return self.text_template is not None

    @property
    def no_text(self) -> bool:
        # Makes images without text.
        return self.no_text_template is not None

    def template_for(self, *, image_text: bool) -> PromptTemplate | None:
        return self.text_template if image_text else self.no_text_template


# Probed for free with /estimate (10, 16 and 17 Nov 2026) and confirmed by paid runs. Add a model
# only after probing its ratios and prompt limit with the smoke script's estimate.
PINNED_MODELS: Final[Mapping[str, PinnedModel]] = MappingProxyType(
    {
        # Soul 2: flat $0.006 at 1080p for prompts of 8 to 20,000 characters and every ratio
        # below; no provider prompt limit was found, so 5,000 is our bound.
        "higgsfield-ai/soul/v2/standard": PinnedModel(
            aspect_ratios=frozenset({"9:16", "16:9", "4:3", "3:4", "1:1", "2:3", "3:2"}),
            params=MappingProxyType({"resolution": "1080p"}),
            max_prompt_chars=5000,
            template_reserve_chars=1200,
            no_text_template=PromptTemplate.NT_A_V1,
            text_template=None,
            label="Soul 2",
            estimated_usd_per_image=Decimal("0.006"),
            price_checked_at=date(2026, 11, 18),
            price_is_fixed=True,
        ),
        # Marketing Studio Image: token-priced underneath; low quality at 2k is $0.018-0.048 by
        # ratio and prompt length. Its default (high, 2k) is $0.444, so quality is always sent.
        # 5,000 characters is the provider's limit (5,001 is a 400).
        "marketing-studio/image": PinnedModel(
            aspect_ratios=frozenset({"1:1", "9:16", "16:9", "4:3", "3:4"}),
            params=MappingProxyType({"quality": "low", "resolution": "2k"}),
            max_prompt_chars=5000,
            template_reserve_chars=1200,
            no_text_template=PromptTemplate.NT_A_V1,
            text_template=None,
            # $0.028 at 1:1 for the ~1,000-character tmpl-v2 prompts (18 Nov); 9:16 $0.022-0.023.
            label="Marketing Studio",
            estimated_usd_per_image=Decimal("0.028"),
            price_checked_at=date(2026, 11, 18),
            price_is_fixed=False,
            recommended_for=ImageKind.NO_TEXT,
        ),
        # Ideogram 4.0: text in images. Only rendering_speed changes its price (DEFAULT $0.060);
        # it has no resolution field. 2,048 characters is the provider's limit.
        "ideogram/v4.0": PinnedModel(
            aspect_ratios=frozenset({"1:1", "9:16", "16:9", "4:5", "3:4"}),
            params=MappingProxyType({"rendering_speed": "DEFAULT"}),
            max_prompt_chars=2048,
            # TA's wording plus the longest image text (MAX_IMAGE_TEXT_CHARS over the line limit)
            # measured 882 for both ratios; test_ta_worst_case_fits_the_room_kept keeps it true.
            template_reserve_chars=900,
            no_text_template=None,
            text_template=PromptTemplate.TA_V1,
            label="Ideogram 4.0",
            estimated_usd_per_image=Decimal("0.060"),
            price_checked_at=date(2026, 11, 18),
            price_is_fixed=True,
            recommended_for=ImageKind.TEXT,
        ),
        # Recraft 4.1 (16 Dec 2026): flat $0.035, 1k only (the 2k tier is another endpoint), prompt
        # limit 10,000 characters per the docs (10,001 is a 400 on /estimate); 5,000 is our bound
        # like Soul 2. It does both kinds: exact text in its 8 Dec images (ta-v1, 1:1).
        "recraft/v4.1/text-to-image": PinnedModel(
            aspect_ratios=frozenset({"1:1", "9:16", "16:9", "4:3", "3:4"}),
            params=MappingProxyType({"resolution": "1k"}),
            max_prompt_chars=5000,
            template_reserve_chars=1200,
            no_text_template=PromptTemplate.NT_A_V1,
            text_template=PromptTemplate.TA_V1,
            label="Recraft 4.1",
            estimated_usd_per_image=Decimal("0.035"),
            price_checked_at=date(2026, 12, 16),
            price_is_fixed=True,
        ),
        # Recraft 4.1 Utility: same fields, limit and flat price as Recraft 4.1; no image text
        # (the evidence for text is Recraft 4.1's, not this endpoint's).
        "recraft/v4.1/utility/text-to-image": PinnedModel(
            aspect_ratios=frozenset({"1:1", "9:16", "16:9", "4:3", "3:4"}),
            params=MappingProxyType({"resolution": "1k"}),
            max_prompt_chars=5000,
            template_reserve_chars=1200,
            no_text_template=PromptTemplate.NT_A_V1,
            text_template=None,
            label="Recraft 4.1 Utility",
            estimated_usd_per_image=Decimal("0.035"),
            price_checked_at=date(2026, 12, 16),
            price_is_fixed=True,
        ),
        # Grok Imagine 2.0 (16 Dec 2026): quality medium at 1k is $0.060 whatever the prompt
        # length; the schema has no prompt limit (the estimate took 5,000 characters), so 5,000 is
        # our bound. Output is about 1024 px, upscaled to the format by the worker.
        "xai/grok-imagine-image-2.0": PinnedModel(
            aspect_ratios=frozenset({"1:1", "9:16", "16:9", "4:3", "3:4", "3:2", "2:3"}),
            params=MappingProxyType({"quality": "medium", "resolution": "1k"}),
            max_prompt_chars=5000,
            template_reserve_chars=1200,
            no_text_template=PromptTemplate.NT_A_V1,
            text_template=None,
            label="Grok Imagine 2.0",
            estimated_usd_per_image=Decimal("0.060"),
            price_checked_at=date(2026, 12, 16),
            price_is_fixed=True,
        ),
    }
)


def max_brief_chars(model: str) -> int:
    # Characters left for the creator's brief once the template's room is kept.
    pinned = PINNED_MODELS[model]
    return pinned.max_prompt_chars - pinned.template_reserve_chars

"""Brief checks beyond single fields (NRC-2).

Saving a draft checks each field on its own (length, https, CTA value) plus the site against the
study snapshot the draft is pinned to. Rules that span fields, such as "a post with a link needs a
CTA", never block a save: drafts autosave while the user is still filling them in. They are
reported as brief_issues instead, and approval (NRC-12) refuses a version that still has any.
"""

import unicodedata
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from app.core.errors import FieldValidationError
from app.models.enums import (
    BriefField,
    Channel,
    FormatSpec,
    MediaKind,
    PostFormat,
    TextFormatSpec,
    brief_spec,
)
from app.schemas.creatives import BriefIssue, BriefIssueCode
from app.schemas.tenancy import StudyFacts

SITE_NOT_APPROVED = "site_not_approved"
NOT_ON_CHANNEL = "not_on_channel"
NOT_ON_FORMAT = "not_on_format"
# Content fields that belong to one kind of media: the words drawn into a generated image, or the
# script and the uploaded file of a video (NRC-9).
_MEDIA_FIELDS: Final = MappingProxyType(
    {
        "image_text": MediaKind.IMAGE,
        "video_script": MediaKind.VIDEO,
        "video_asset_id": MediaKind.VIDEO,
    }
)


def _spec(channel: Channel, post_format: PostFormat) -> FormatSpec | TextFormatSpec:
    spec = brief_spec(channel, post_format)
    if spec is None:
        # Stored versions passed CreativeCreate's check, so this is a data or code bug.
        raise ValueError(f"no format spec for {channel.value!r} {post_format.value!r}")
    return spec


def brief_issues(
    channel: Channel, post_format: PostFormat, values: Mapping[BriefField, object | None]
) -> list[BriefIssue]:
    """The link fields still empty when some are filled, in BriefField order."""
    link_fields = _spec(channel, post_format).link_fields
    if all(values.get(field) is None for field in link_fields):
        return []
    return [
        BriefIssue(field=field, code=BriefIssueCode.REQUIRED_WITH_LINK)
        for field in BriefField
        if field in link_fields and values.get(field) is None
    ]


def check_site(site: str | None, facts: Mapping[str, object]) -> None:
    """Refuse a site that isn't one of the snapshot's approved sites (exact match after NFC).

    Raises:
        FieldValidationError: the site is not in the snapshot's sites.
    """
    if site is None:
        return
    approved = {
        unicodedata.normalize("NFC", name).strip()
        for name in StudyFacts.model_validate(facts).sites
    }
    if site not in approved:
        raise FieldValidationError(
            BriefField.SITE.value,
            "must be one of the study's approved sites",
            SITE_NOT_APPROVED,
        )


def check_channel_fields(
    channel: Channel, post_format: PostFormat, values: Mapping[str, object | None]
) -> None:
    """Refuse brief fields the channel has no place for (an Instagram post carries no link,
    so no headline, call to action or destination URL). Checked on every save, unlike the link
    fields' readiness, because no later edit could make such a field publishable.

    Raises:
        FieldValidationError: the first such field that is filled, in BriefField order.
    """
    refused = _spec(channel, post_format).refused_fields
    for field in BriefField:
        if field in refused and values.get(field.value) is not None:
            raise FieldValidationError(
                field.value,
                f"posts on {channel.value} have no link; leave this out",
                NOT_ON_CHANNEL,
            )


def check_format_fields(
    channel: Channel, post_format: PostFormat, values: Mapping[str, object | None]
) -> None:
    """Refuse a content field the format's media has no place for: image text on a video, a
    video script on an image. Checked on every save, like the channel's fields.

    Raises:
        FieldValidationError: the first such field that is filled.
    """
    spec = _spec(channel, post_format)
    if isinstance(spec, TextFormatSpec):
        # A text post has no media; its caption is the whole post.
        return
    media = spec.media_kind
    for name, kind in _MEDIA_FIELDS.items():
        if kind is not media and values.get(name) is not None:
            raise FieldValidationError(
                name, f"only {kind.value} post formats take this field", NOT_ON_FORMAT
            )

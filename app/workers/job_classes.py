# Job classes of the connector worker's events and how many of each may run at once (NRC-6).
#
# A class groups the event types that share one concurrency cap across every connector worker:
# the cap is enforced by lease_outbox_event_capped() (migration 15d972b1e172). A new event type
# gets a class here before the worker can lease it; classes_for() refuses to start otherwise.

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from app.core.config import Settings
from app.services.alert_emails import ALERT_EMAIL_EVENT
from app.services.analytics.exports import EXPORT_EVENT
from app.services.jobs import RUN_EVENT
from app.services.publications import PUBLICATION_EVENT
from app.services.validations import VALIDATION_RUN_EVENT
from app.workers.common import WorkerConfigError


class JobClass(StrEnum):
    GENERATION = "generation"
    VALIDATION = "validation"
    PUBLICATION = "publication"
    ANALYTICS_EXPORT = "analytics_export"
    ALERT_EMAIL = "alert_email"


# Text and image validation share "validation.run", so they share one cap (decided 11 Dec).
EVENT_CLASSES: Final[Mapping[str, JobClass]] = MappingProxyType(
    {
        RUN_EVENT: JobClass.GENERATION,
        VALIDATION_RUN_EVENT: JobClass.VALIDATION,
        PUBLICATION_EVENT: JobClass.PUBLICATION,
        EXPORT_EVENT: JobClass.ANALYTICS_EXPORT,
        ALERT_EMAIL_EVENT: JobClass.ALERT_EMAIL,
    }
)

_CAPS: Final[Mapping[JobClass, Callable[[Settings], int]]] = MappingProxyType(
    {
        JobClass.GENERATION: lambda settings: settings.generation_max_concurrent_events,
        JobClass.VALIDATION: lambda settings: settings.validation_max_concurrent_events,
        JobClass.PUBLICATION: lambda settings: settings.publication_max_concurrent_events,
        JobClass.ANALYTICS_EXPORT: lambda settings: settings.analytics_export_max_concurrent_events,
        JobClass.ALERT_EMAIL: lambda settings: settings.alert_email_max_concurrent_events,
    }
)


@dataclass(slots=True)
class ClassTurns:
    # Whose turn is next, kept across run_once calls by the worker loop: each call starts after
    # the class tried last, so a low WORKER_MAX_EVENTS_PER_RUN can't serve only the first class.
    next: int = 0


def class_cap(settings: Settings, job_class: JobClass) -> int:
    return _CAPS[job_class](settings)


def classes_for(event_types: Iterable[str]) -> tuple[tuple[JobClass, tuple[str, ...]], ...]:
    """Group the event types a worker handles by class, in JobClass order.

    Raises:
        WorkerConfigError: an event type has no class, so nothing would cap it.
    """
    types = tuple(event_types)
    unclassed = sorted(event_type for event_type in types if event_type not in EVENT_CLASSES)
    if unclassed:
        raise WorkerConfigError(f"Event types without a job class: {', '.join(unclassed)}")
    return tuple(
        (job_class, members)
        for job_class in JobClass
        if (members := tuple(t for t in types if EVENT_CLASSES[t] is job_class))
    )

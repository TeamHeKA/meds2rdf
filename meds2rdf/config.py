# meds2rdf/config.py
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from urllib.parse import urlsplit


class MEDSSchema(Enum):
    """Enumerates the top-level MEDS datasets (schema types) that can be exported."""

    DATASET_METADATA = auto()
    CODES = auto()
    LABELS = auto()
    SPLITS = auto()

    @classmethod
    def all(cls) -> set[MEDSSchema]:
        """Return a set containing all schema members."""
        return set(cls)


DEFAULT_BASE_IRI = "https://teamheka.github.io/meds-data/"

_IRI_UNSAFE = re.compile(r'[\x00-\x20<>"{}|^`\\]')


def normalize_base_iri(base_iri: str) -> str:
    """The base IRI, ending with "/", "#" or ":" (a "/" is appended, or ":" for a URN).

    Raises ValueError unless it is an absolute IRI with an authority
    (https://example.org/meds/) or a URN (urn:example:meds:), without a query,
    a fragment, or characters that are illegal in an IRI.
    """
    parts = urlsplit(base_iri)
    if not (parts.netloc or parts.scheme.lower() == "urn") or _IRI_UNSAFE.search(base_iri):
        raise ValueError(f"base IRI must be an absolute IRI, got {base_iri!r}")
    if parts.query or "#" in base_iri[:-1]:
        raise ValueError(f"base IRI must not contain a query or a fragment, got {base_iri!r}")
    if base_iri.endswith(("/", "#", ":")):
        return base_iri
    return base_iri + (":" if parts.scheme.lower() == "urn" else "/")


class SemanticMode(Enum):
    """Controls how events are linked to subjects."""

    BASE = auto()
    PARTIAL = auto()
    FULL = auto()


@dataclass(slots=True)
class Config:
    """Configuration for the RDF export process.

    Attributes
    ----------
    schemas:
        Set of `MEDSSchema` entries that should be exported.
    batch_size:
        Number of triples / rows that mapping functions should buffer before
        flushing to the sink.
    mode:
        Controls how event relationships are materialized.
    show_progress:
        Show a progress bar for each exported part.
    label_tasks:
        The prediction tasks whose labels are exported, as task name -> folder
        of its label files (every parquet file under it, at any depth), relative
        to the MEDS dataset unless absolute. MEDS stores each task's labels in
        $TASK_ROOT/$TASK_NAME/ and leaves both to the user; without
        `label_tasks`, each folder in labels/ is taken to be a task named after
        it. Setting it exports the labels.
    workers:
        Number of processes converting the event data files in parallel; 1
        converts them in this process. More than 1 needs an `NTriplesSink`.
        Each process holds one data file in memory. The output is the same
        for any number of workers.
    base_iri:
        Namespace of the generated instance IRIs (subjects, events, codes, labels,
        ...). Use one that you control, distinct for each dataset, so that
        graphs of different datasets can be merged without their subjects and
        events being joined: an IRI with an authority (https://...) or a URN. A "/"
        (":" for a URN) is appended when it does not end with "/", "#" or ":".
    """

    schemas: set[MEDSSchema] = field(default_factory=set)
    batch_size: int = 256_000
    mode: SemanticMode = SemanticMode.BASE
    show_progress: bool = True
    base_iri: str = DEFAULT_BASE_IRI
    workers: int = 1
    label_tasks: dict[str, str | Path] | None = None

    def __post_init__(self) -> None:
        if self.label_tasks is not None:
            if not self.label_tasks or any(not str(name) for name in self.label_tasks):
                raise ValueError(
                    "label_tasks must name at least one task, and no task may be empty"
                )
            self.schemas = set(self.schemas) | {MEDSSchema.LABELS}
        self.base_iri = normalize_base_iri(self.base_iri)
        if self.workers < 1:
            raise ValueError(f"workers must be at least 1, not {self.workers}")

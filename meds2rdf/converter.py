# meds2rdf/converter.py
from __future__ import annotations

import hashlib
import json
import logging
import multiprocessing
import shutil
from functools import partial
from pathlib import Path

import polars as pl
from rdflib import Namespace, URIRef

from meds2rdf.config import Config, MEDSSchema

from .mapping.code_mapper import map_code_df
from .mapping.event_mapper import map_event_df, map_event_nodes
from .mapping.label_mapper import map_label_df
from .mapping.metadata_mapper import map_dataset_metadata_df
from .mapping.provenance_mapper import map_conversion
from .mapping.split_mapper import map_split_df
from .namespace import MEDS_INSTANCES
from .sinks.base import TripleSink
from .sinks.nt_file_sink import NTriplesSink
from .utils.load_utils import (
    count_rows,
    load_json,
    load_parquets,
    load_task_labels_files,
    map_on_load,
    progress_bar,
    raise_if_not_exist,
)

logger = logging.getLogger(__name__)


def dataset_metadata_uri(path: Path, base: Namespace = MEDS_INSTANCES) -> URIRef:
    """IRI of the dataset metadata, derived from the content of dataset.json.

    The same metadata always gets the same IRI, so converting a dataset twice
    gives the same graph; different metadata gets a different IRI.
    """
    raise_if_not_exist(path)
    canonical = json.dumps(json.loads(path.read_text()), sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode()).hexdigest()[:16]
    return URIRef(base[f"dataset_metadata/{digest}"])


class MedsRDFConverter:
    """Stateless converter that materializes MEDS dataset content as RDF triples.

    The converter is intentionally stateless: it reads source files from
    `meds_root`, uses mapping functions to convert rows/records into RDF triples,
    and forwards those triples to a provided `TripleSink` (which controls
    persistence).

    Example
    -------
    >>> from meds2rdf import Config, MedsRDFConverter, MEDSSchema, NTriplesSink
    >>> sink = NTriplesSink(Path("out/"), batch_size=100_000, gzip_mode=True)
    >>> cfg = Config(schemas={MEDSSchema.DATASET_METADATA, MEDSSchema.LABELS}, batch_size=100_000)
    >>> conv = MedsRDFConverter("/path/to/meds")
    >>> conv.convert(sink=sink, cfg=cfg)
    """

    def __init__(self, meds_root: str | Path):
        self.meds_root = Path(meds_root)

    def convert(self, sink: TripleSink, cfg: Config) -> None:
        """Export selected MEDS artifacts to the provided sink.

        The converter consults `cfg.schemas` to decide which parts of the
        dataset to materialize. For each selected schema, it calls a mapping
        function which returns an iterator of triples; those triples are sent
        to the provided `sink`.

        Parameters
        ----------
        sink:
            A `TripleSink` implementation that will persist or stream triples.
            The caller creates the sink; the converter closes it when the
            export ends, also when it fails, so the triples written so far
            are flushed and files are closed.
        cfg:
            Export configuration. Use `cfg.schemas` to control which artifacts
            are exported and `cfg.batch_size` to control batch sizing.

        Raises
        ------
        FileNotFoundError:
            If required source files referenced by the mapping functions are missing.
        """
        try:
            self._convert(sink, cfg)
        finally:
            sink.close()

    def _convert(self, sink: TripleSink, cfg: Config) -> None:
        # Check every requested part first, so that a missing one fails the
        # conversion before the events, which can take hours, are written.
        for schema, (relative, what) in _PARTS.items():
            if schema in cfg.schemas and not (schema is MEDSSchema.LABELS and cfg.label_tasks):
                raise_if_not_exist(self.meds_root / relative, what)
        label_tasks = self._label_tasks(cfg) if MEDSSchema.LABELS in cfg.schemas else []

        dataset_uri: URIRef | None = None
        base = Namespace(cfg.base_iri)

        # 1. Dataset metadata
        if MEDSSchema.DATASET_METADATA in cfg.schemas:
            metadata_path = self.meds_root / "metadata" / "dataset.json"
            dataset_uri = dataset_metadata_uri(metadata_path, base)

            map_on_load(
                data=load_json(metadata_path),
                map_fn=partial(map_dataset_metadata_df, base=base),
                sink=sink,
                entity="DatasetMetadata",
                batch_size=cfg.batch_size,
                show_progress=cfg.show_progress,
                provenance=dataset_uri,
            )

        # The conversion itself: meds2rdf version, options, and what it used
        sink.add_many(map_conversion(cfg, dataset_uri))

        # 2. Events. Files are read in sorted order: event IRIs number the rows
        # across files, so the order must not depend on the file system.
        data_files = sorted((self.meds_root / "data").rglob("*.parquet"))
        _convert_events(data_files, sink, cfg, dataset_uri)

        # The subjects and codes the events point to, each written once for
        # the whole conversion rather than once per batch
        written_codes: set[URIRef] = set()
        if data_files:
            sink.add_many(
                map_event_nodes(
                    subject_ids=_distinct(data_files, "subject_id"),
                    codes=_distinct(data_files, "code"),
                    written_codes=written_codes,
                    base=base,
                )
            )

        # 3. Codes
        if MEDSSchema.CODES in cfg.schemas:
            map_on_load(
                data=load_parquets([self.meds_root / "metadata" / "codes.parquet"]),
                entity="Code",
                map_fn=partial(map_code_df, base=base, written_codes=written_codes),
                sink=sink,
                batch_size=cfg.batch_size,
                show_progress=cfg.show_progress,
                provenance=dataset_uri,
            )

        # 4. Splits
        if MEDSSchema.SPLITS in cfg.schemas:
            map_on_load(
                data=load_parquets([self.meds_root / "metadata" / "subject_splits.parquet"]),
                entity="SubjectSplit",
                map_fn=partial(map_split_df, base=base),
                sink=sink,
                batch_size=cfg.batch_size,
                show_progress=cfg.show_progress,
                provenance=dataset_uri,
            )

        # 5. Labels, one task at a time: each label records its task
        if MEDSSchema.LABELS in cfg.schemas:
            for task, files in label_tasks:
                map_on_load(
                    data=load_parquets(files),
                    entity=f"Label ({task})",
                    map_fn=partial(map_label_df, task=task, base=base),
                    batch_size=cfg.batch_size,
                    show_progress=cfg.show_progress,
                    sink=sink,
                    provenance=dataset_uri,
                )

    def _label_tasks(self, cfg: Config) -> list[tuple[str, list[Path]]]:
        """(task name, label files) of each task to export, files in sorted order."""
        if cfg.label_tasks is None:
            tasks = load_task_labels_files(self.meds_root / "labels")
            names = {name for name, _ in tasks}
            if names and names <= _SPLIT_NAMES:
                logger.warning(
                    "The folders of %s are named like splits (%s): if they hold the labels "
                    "of one task, name it with Config.label_tasks (--labels TASK=labels)",
                    self.meds_root / "labels",
                    ", ".join(sorted(names)),
                )
            return tasks

        tasks = []
        for name, folder in cfg.label_tasks.items():
            path = Path(folder) if Path(folder).is_absolute() else self.meds_root / folder
            raise_if_not_exist(path, f"label folder of task {name!r}")
            tasks.append((str(name), sorted(path.rglob("*.parquet"))))
        return tasks


_SPLIT_NAMES = {"train", "tuning", "held_out"}

# Requested part -> its path in a MEDS dataset, and its name in errors
_PARTS = {
    MEDSSchema.DATASET_METADATA: ("metadata/dataset.json", "dataset metadata"),
    MEDSSchema.CODES: ("metadata/codes.parquet", "code metadata"),
    MEDSSchema.SPLITS: ("metadata/subject_splits.parquet", "subject splits"),
    MEDSSchema.LABELS: ("labels", "labels folder"),
}


def _distinct(files: list[Path], column: str) -> list[str]:
    """Distinct non-null values of a column across files, as strings, in order of first appearance.

    The files are read one at a time, with the column cast to text: files may
    store it with different types (Int32 or Int64 subject ids, String or
    Categorical codes), and only one file's values are held at once.
    """
    values: dict[str, None] = {}
    for f in files:
        distinct = (
            pl.scan_parquet(f)
            .select(pl.col(column).cast(pl.String))
            .drop_nulls()
            .unique(maintain_order=True)
            .collect(engine="streaming")
        )
        values.update(dict.fromkeys(distinct.to_series().to_list()))
    return list(values)


def _convert_events(
    data_files: list[Path], sink: TripleSink, cfg: Config, dataset_uri: URIRef | None
) -> None:
    """Write the events of the data files, in this process or in `cfg.workers` processes.

    Each data file gets its own parts, and its rows are numbered from the
    rows of the files before it, so the output is the same either way.
    """
    rows = [count_rows([f]) for f in data_files]
    offsets = [sum(rows[:k]) for k in range(len(rows))]
    options = (cfg.batch_size, cfg.mode, cfg.base_iri, dataset_uri)

    with progress_bar(sum(rows), "Processing Event", cfg.show_progress) as pbar:
        if cfg.workers == 1 or len(data_files) < 2:
            for path, offset in zip(data_files, offsets, strict=True):
                sink.start_new_part()
                pbar.update(_map_events_file(path, offset, sink, *options))
            sink.start_new_part()
            return

        if not isinstance(sink, NTriplesSink):
            raise ValueError("Config.workers > 1 needs an NTriplesSink")
        scratch = sink.output_dir / ".meds2rdf-parts"
        shutil.rmtree(scratch, ignore_errors=True)
        sink_options = (
            sink.batch_size,
            sink.gzip_mode,
            sink.compresslevel,
            sink.max_triples_per_file,
        )
        # spawn: forking a process that runs polars threads can deadlock
        context = multiprocessing.get_context("spawn")
        jobs = [
            (path, offset, scratch / f"{k:05d}", sink_options, options)
            for k, (path, offset) in enumerate(zip(data_files, offsets, strict=True))
        ]
        try:
            # Leaving the with block terminates the workers: when one fails, or
            # on Ctrl-C, the others stop at once instead of finishing their file.
            with context.Pool(cfg.workers) as pool:
                for parts, n_rows in pool.imap(_convert_events_job, jobs):  # in file order
                    sink.adopt_parts(parts)
                    pbar.update(n_rows)
                pool.close()
                pool.join()
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


def _map_events_file(
    path: Path,
    offset: int,
    sink: TripleSink,
    batch_size: int,
    mode,
    base_iri: str,
    dataset_uri: URIRef | None,
) -> int:
    """Write the events of one data file, numbered from `offset`; return its number of rows."""
    base = Namespace(base_iri)
    frame = pl.read_parquet(path)
    for start in range(0, len(frame), batch_size):
        batch = frame.slice(start, batch_size)
        sink.add_many(
            map_event_df(batch, offset + start, dataset_uri, mode, base=base, emit_nodes=False)
        )
    return len(frame)


def _convert_events_job(job: tuple) -> tuple[list[Path], int]:
    return _convert_events_file(*job)


def _convert_events_file(
    path: Path, offset: int, out_dir: Path, sink_options: tuple, options: tuple
) -> tuple[list[Path], int]:
    """Worker process: write the events of one data file as part files in `out_dir`."""
    batch_size, gzip_mode, compresslevel, max_triples_per_file = sink_options
    sink = NTriplesSink(
        out_dir, batch_size=batch_size, gzip_mode=gzip_mode, compresslevel=compresslevel
    )
    sink.max_triples_per_file = max_triples_per_file
    try:
        n_rows = _map_events_file(path, offset, sink, *options)
    finally:
        sink.close()
    return sorted(out_dir.glob("part-*")), n_rows

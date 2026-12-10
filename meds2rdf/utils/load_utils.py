import logging
from collections.abc import Generator
from pathlib import Path
from typing import Any

import polars as pl
import pyarrow.parquet as pq
from rdflib import URIRef
from tqdm import tqdm

from meds2rdf.config import SemanticMode

from ..sinks.base import TripleSink

logger = logging.getLogger(__name__)

# --------------------------------------------------
# Utilities
# --------------------------------------------------


def progress_bar(total: int | None, desc: str, show_progress: bool = True) -> tqdm:
    """A progress bar of rows; hidden when `show_progress` is False or TQDM_DISABLE is set."""
    return tqdm(
        total=total,
        desc=desc,
        dynamic_ncols=True,
        unit="rows",
        # only force the bar off: otherwise tqdm keeps its defaults, which
        # honour the TQDM_DISABLE environment variable
        **({} if show_progress else {"disable": True}),
    )


def map_on_load(
    data: Generator[pl.LazyFrame, Any, None],
    map_fn,
    entity: str,
    sink: TripleSink,
    batch_size: int,
    provenance: URIRef | None = None,
    total_rows: None | int = None,
    mode: None | SemanticMode = None,
    show_progress: bool = True,
):
    """
    Fully streaming execution.
    Storage-agnostic.
    """

    offset = 0

    # total_rows = data.select(pl.len()).collect(engine="streaming")[0, 0]
    # num_slices = math.ceil(total_rows / batch_size)

    with progress_bar(total_rows, f"Processing {entity}", show_progress) as pbar:
        for f in data:
            for batch in f.collect(engine="streaming").iter_slices(n_rows=batch_size):
                if batch.is_empty():
                    continue

                sink.add_many(map_fn(batch, offset, provenance, mode))

                offset += len(batch)
                pbar.update(len(batch))


def raise_if_not_exist(path: Path, what: str = "file"):
    """Raise FileNotFoundError naming `what` (the part of the MEDS dataset) if `path` is missing."""
    if not path.exists():
        raise FileNotFoundError(f"MEDS {what} not found: {path} does not exist")


def count_rows(files):
    return sum(pq.ParquetFile(f).metadata.num_rows for f in files)


def load_parquets(files_path: list[Path]):
    for f in files_path:
        raise_if_not_exist(f)

        yield pl.scan_parquet(f)


def load_json(path: Path):
    raise_if_not_exist(path)

    yield pl.read_json(path).lazy()


def load_task_labels_files(root: Path) -> list[tuple[str, list[Path]]]:
    """(task name, label files) per task directory, tasks and files in sorted order.

    MEDS stores the labels of each task under labels/<task name>/; parquet files
    directly under labels/ belong to no task and are skipped with a warning.
    """
    labels_per_tasks_files = []
    for task_dir in sorted(root.iterdir()):
        if not task_dir.is_dir():
            if task_dir.suffix == ".parquet":
                logger.warning("Skipping %s: labels must be in a task directory", task_dir)
            continue
        files = sorted(task_dir.rglob("*.parquet"))
        if not files:
            continue
        labels_per_tasks_files.append((task_dir.name, files))

    return labels_per_tasks_files

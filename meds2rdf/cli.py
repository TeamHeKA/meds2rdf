"""Command-line interface: ``meds2rdf MEDS_ROOT -o OUTPUT_DIR``."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from .config import DEFAULT_BASE_IRI, Config, MEDSSchema, SemanticMode, normalize_base_iri

# CLI name -> schema, and the file or folder of a MEDS dataset it is read from
SCHEMAS: dict[str, tuple[MEDSSchema, str]] = {
    "metadata": (MEDSSchema.DATASET_METADATA, "metadata/dataset.json"),
    "codes": (MEDSSchema.CODES, "metadata/codes.parquet"),
    "splits": (MEDSSchema.SPLITS, "metadata/subject_splits.parquet"),
    "labels": (MEDSSchema.LABELS, "labels"),
}


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("meds2rdf")
    except PackageNotFoundError:
        return "unknown"


def build_parser() -> argparse.ArgumentParser:
    default_batch = Config().batch_size
    parser = argparse.ArgumentParser(
        prog="meds2rdf",
        description=(
            "Convert a MEDS dataset into RDF (N-Triples) with the MEDS ontology. "
            "Events in MEDS_ROOT/data are always exported; the other parts are "
            "chosen with --schemas."
        ),
        epilog=(
            "example: meds2rdf /data/MEDS_cohort -o graph/ --mode full "
            "--schemas metadata codes splits"
        ),
    )
    parser.add_argument("meds_root", type=Path, metavar="MEDS_ROOT", help="MEDS dataset folder")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        metavar="OUTPUT_DIR",
        help="folder for the part-NNNNN.nt[.gz] files (part files already there are replaced)",
    )
    parser.add_argument(
        "-s",
        "--schemas",
        nargs="+",
        choices=[*SCHEMAS, "all", "none"],
        metavar="SCHEMA",
        help=(
            "parts to export besides the events: metadata, codes, splits, labels, "
            "all or none (default: every part found in MEDS_ROOT)"
        ),
    )
    parser.add_argument(
        "--labels",
        action="append",
        metavar="TASK=DIR",
        help=(
            "export the labels of task TASK from folder DIR (relative to MEDS_ROOT unless "
            "absolute); repeat for several tasks; DIR alone names the task after the folder. "
            "Without it, each folder in MEDS_ROOT/labels is a task"
        ),
    )
    parser.add_argument(
        "-m",
        "--mode",
        choices=[m.name.lower() for m in SemanticMode],
        default=SemanticMode.BASE.name.lower(),
        help="how events are linked to subjects (default: base)",
    )
    parser.add_argument(
        "--base-iri",
        default=DEFAULT_BASE_IRI,
        metavar="IRI",
        help=(
            "namespace of the generated subjects, events, codes, ...; use one of your own, "
            f"distinct for each dataset (default: {DEFAULT_BASE_IRI})"
        ),
    )
    parser.add_argument(
        "--no-gzip", action="store_true", help="write plain .nt files instead of .nt.gz"
    )
    parser.add_argument(
        "--gzip-level",
        type=int,
        default=6,
        choices=range(1, 10),
        metavar="LEVEL",
        help="gzip compression level, 1 (fastest) to 9 (smallest) (default: 6)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=default_batch,
        metavar="N",
        help=f"rows mapped per batch (default: {default_batch:_})",
    )
    parser.add_argument(
        "-j",
        "--workers",
        type=int,
        default=1,
        metavar="N",
        help=(
            "processes converting the data files in parallel; each holds one data file "
            "in memory, and the output is the same for any N (default: 1)"
        ),
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="hide progress bars")
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    return parser


def _schemas(names: list[str] | None, meds_root: Path) -> set[MEDSSchema]:
    if names is None:  # every part present in the dataset
        return {schema for schema, path in SCHEMAS.values() if (meds_root / path).exists()}
    if "none" in names:
        return set()
    if "all" in names:
        return MEDSSchema.all()
    return {SCHEMAS[name][0] for name in names}


def _label_tasks(specs: list[str] | None) -> dict[str, str | Path] | None:
    """--labels TASK=DIR (or DIR) options -> task name -> folder."""
    if not specs:
        return None
    tasks: dict[str, str | Path] = {}
    for spec in specs:
        name, sep, folder = spec.partition("=")
        if not sep:
            name, folder = Path(spec).name, spec
        if not name or not folder:
            raise ValueError(f"--labels {spec!r}: expected TASK=DIR or DIR")
        if name in tasks:
            raise ValueError(f"--labels: task {name!r} is given twice")
        tasks[name] = folder
    return tasks


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    try:
        label_tasks = _label_tasks(args.labels)
    except ValueError as err:
        parser.error(str(err))
    try:
        normalize_base_iri(args.base_iri)
    except ValueError as err:
        parser.error(f"--base-iri: {err}")
    if not (args.meds_root / "data").is_dir():
        parser.error(f"{args.meds_root} is not a MEDS dataset: no data/ folder")
    # imported here so that --help and --version stay fast
    from .converter import MedsRDFConverter
    from .sinks import NTriplesSink

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    cfg = Config(
        schemas=_schemas(args.schemas, args.meds_root),
        batch_size=args.batch_size,
        mode=SemanticMode[args.mode.upper()],
        show_progress=not args.quiet,
        base_iri=args.base_iri,
        workers=args.workers,
        label_tasks=label_tasks,
    )
    sink = NTriplesSink(
        args.output,
        batch_size=args.batch_size,
        gzip_mode=not args.no_gzip,
        compresslevel=args.gzip_level,
    )
    try:
        MedsRDFConverter(args.meds_root).convert(sink=sink, cfg=cfg)
    except (FileNotFoundError, ValueError) as err:
        print(f"meds2rdf: error: {err}", file=sys.stderr)
        return 1

    if not args.quiet:
        parts = sorted(p.name for p in args.output.glob("part-*.nt*"))
        exported = ", ".join(sorted(s.name.lower() for s in cfg.schemas)) or "none"
        print(
            f"Wrote {len(parts)} file(s) to {args.output} (mode: {args.mode}; events + {exported})",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

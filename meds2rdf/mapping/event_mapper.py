from collections.abc import Generator, Iterable

import polars as pl
from rdflib import Literal, Namespace, URIRef
from rdflib.namespace import PROV, RDF, XSD

from meds2rdf.config import SemanticMode

from ..namespace import MEDS, MEDS_INSTANCES
from ..utils.rdf_utils import code_predicate_name, double_literal, generate_code, generate_code_uri


def map_event_df(
    df: pl.DataFrame,
    offset: int,
    dataset_uri: URIRef | None = None,
    mode=SemanticMode.BASE,
    base: Namespace = MEDS_INSTANCES,
    emit_nodes: bool = True,
) -> Generator[tuple[URIRef, URIRef, URIRef | Literal], None, None]:
    """
    Yield triples for a batch of events.
    Optimized for large DataFrames (500k+ rows).
    Avoids to_list() materialization.

    With ``emit_nodes`` (the default) the batch also yields the triples of
    the subject and code nodes its events point to, once per batch. The
    converter passes ``emit_nodes=False`` and writes those nodes once for
    the whole conversion with `map_event_nodes`.
    """

    # ---- Precompute column indices (O(n_cols), done once) ----
    col_idx = {name: i for i, name in enumerate(df.columns)}

    has_time = "time" in col_idx
    has_numeric = "numeric_value" in col_idx
    has_text = "text_value" in col_idx

    # ---- Caches (major performance wins at scale) ----
    seen_subjects: set = set()
    code_cache: dict = {}
    predicate_cache: dict = {}

    # ---- Row streaming iteration (no Python list materialization) ----
    for i, row in enumerate(df.iter_rows()):
        sid = row[col_idx["subject_id"]]
        code_str = row[col_idx["code"]]

        subject_uri = URIRef(base[f"subject/{sid}"])

        # ---- Deduplicate subjects per batch ----
        if emit_nodes and sid not in seen_subjects:
            seen_subjects.add(sid)
            yield (subject_uri, RDF.type, MEDS.Subject)
            yield (subject_uri, MEDS.subjectId, Literal(str(sid), datatype=XSD.string))

        row_index = offset + i
        event_uri = URIRef(base[f"event/{sid}_{row_index}"])

        # meds:hasSubject is emitted in every mode; PARTIAL/FULL add a
        # code-specific subject -> event relation on top of it.
        yield (event_uri, RDF.type, MEDS.Event)
        yield (event_uri, MEDS.hasSubject, subject_uri)

        if mode in (SemanticMode.PARTIAL, SemanticMode.FULL):
            if (predicate := predicate_cache.get(code_str)) is None:
                # PARTIAL keeps the code's first part (its vocabulary), FULL the whole code
                part = str(code_str) if mode is SemanticMode.FULL else str(code_str).split("//")[0]
                predicate = predicate_cache[code_str] = MEDS[code_predicate_name(part)]
            yield (subject_uri, predicate, event_uri)

        # ---- Code literal ----
        yield (
            event_uri,
            MEDS.codeString,
            Literal(str(code_str), datatype=XSD.string),
        )

        # ---- Cached code generation ----
        # Code node triples are emitted once per batch, not once per event.
        if (code_uri := code_cache.get(code_str)) is None:
            if emit_nodes:
                code_uri, node_triples = generate_code(code_str=code_str, base=base)
                yield from node_triples
            else:
                code_uri = generate_code_uri(code_str, base=base)
            code_cache[code_str] = code_uri

        yield (event_uri, MEDS.hasCode, code_uri)

        # ---- Provenance ----
        if dataset_uri is not None:
            yield (event_uri, PROV.wasDerivedFrom, dataset_uri)

        # ---- Optional literals ----
        if has_time:
            time_val = row[col_idx["time"]]
            if time_val is not None:
                yield (event_uri, MEDS.time, Literal(time_val, datatype=XSD.dateTime))

        if has_numeric:
            numeric_val = row[col_idx["numeric_value"]]
            if numeric_val is not None:
                yield (event_uri, MEDS.numericValue, double_literal(numeric_val))

        if has_text:
            text_val = row[col_idx["text_value"]]
            if text_val is not None and text_val != "":
                yield (
                    event_uri,
                    MEDS.textValue,
                    Literal(str(text_val), datatype=XSD.string),
                )


def map_event_nodes(
    subject_ids: Iterable,
    codes: Iterable[str],
    written_codes: set[URIRef],
    base: Namespace = MEDS_INSTANCES,
) -> Generator[tuple[URIRef, URIRef, URIRef | Literal], None, None]:
    """Yield the triples of the subject and code nodes that events point to.

    Each subject id and code should be given once. Code IRIs already in
    ``written_codes`` are skipped, and the IRIs written are added to it, so
    the codes metadata written next does not repeat them.
    """
    for sid in subject_ids:
        subject_uri = URIRef(base[f"subject/{sid}"])
        yield (subject_uri, RDF.type, MEDS.Subject)
        yield (subject_uri, MEDS.subjectId, Literal(str(sid), datatype=XSD.string))

    for code_str in codes:
        code_uri, node_triples = generate_code(code_str=code_str, base=base)
        if code_uri not in written_codes:
            written_codes.add(code_uri)
            yield from node_triples

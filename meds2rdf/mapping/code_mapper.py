from collections.abc import Generator

import polars as pl
from rdflib import Literal, Namespace, URIRef
from rdflib.namespace import PROV, XSD

from ..namespace import MEDS, MEDS_INSTANCES
from ..utils.rdf_utils import generate_code


def _map_parent_codes(
    value, parent_cache, written, internal_code_uri, base: Namespace = MEDS_INSTANCES
):
    parent_codes = value if isinstance(value, list | tuple) else [value]

    for parent_code in parent_codes:
        if parent_code:
            # Cache external codes too; their node triples are emitted only
            # the first time their IRI is written.
            if parent_code not in parent_cache:
                parent_cache[parent_code] = generate_code(
                    code_str=parent_code,
                    external=True,
                    base=base,
                )
            parent_uri, node_triples = parent_cache[parent_code]
            if parent_uri not in written:
                written.add(parent_uri)
                yield from node_triples

            yield (
                internal_code_uri,
                MEDS.parentCode,
                parent_uri,
            )


def map_code_df(
    df: pl.DataFrame,
    offset: int,
    dataset_uri: URIRef | None = None,
    mode=None,
    base: Namespace = MEDS_INSTANCES,
    written_codes: set[URIRef] | None = None,
) -> Generator[
    tuple[URIRef, URIRef, URIRef | Literal],
    None,
    None,
]:
    """
    Yield triples for a batch of MEDS CodeSchema rows.
    Optimized for large DataFrames (500k+ rows).
    Avoids list materialization and repeated code generation.

    The node triples of a code (its type and code string) are written once
    per IRI: ``written_codes`` holds the IRIs already written, by earlier
    batches or by the events, and is updated. Without it, once per batch.
    """

    # ---- Precompute column indices (O(n_cols)) ----
    col_idx = {name: i for i, name in enumerate(df.columns)}
    has_description = "description" in col_idx
    has_parent = "parent_codes" in col_idx

    # ---- Cache for generated codes (critical for scale) ----
    code_cache: dict[str, URIRef] = {}
    parent_cache: dict[str, tuple[URIRef, list]] = {}
    written = set() if written_codes is None else written_codes

    # ---- Row streaming iteration ----
    for _, row in enumerate(df.iter_rows()):
        # Same IRI and node triples as map_event_df, so the metadata is
        # attached to the code node that the events point to.
        code = row[col_idx["code"]]
        if code is None:
            continue
        if (code_uri := code_cache.get(code)) is None:
            code_uri, node_triples = generate_code(code_str=code, base=base)
            code_cache[code] = code_uri
            if code_uri not in written:
                written.add(code_uri)
                yield from node_triples

        # ---- Optional description ----
        if has_description:
            desc = row[col_idx["description"]]
            if desc is not None and desc != "":
                yield (
                    code_uri,
                    MEDS.codeDescription,
                    Literal(str(desc), datatype=XSD.string),
                )

        # ---- Optional parent codes ----
        if has_parent:
            parent_val = row[col_idx["parent_codes"]]
            if parent_val:
                yield from _map_parent_codes(
                    parent_val, parent_cache, written, internal_code_uri=code_uri, base=base
                )

        # ---- Provenance ----
        if dataset_uri is not None:
            yield (
                code_uri,
                PROV.wasDerivedFrom,
                dataset_uri,
            )

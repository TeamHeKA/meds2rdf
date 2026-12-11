from collections.abc import Generator
from urllib.parse import quote

import polars as pl
from rdflib import PROV, RDF, RDFS, XSD, Literal, Namespace, URIRef
from rdflib.namespace import DCTERMS as DCT

from ..namespace import MEDS, MEDS_INSTANCES
from ..utils.rdf_utils import double_literal

_literals_dict = {
    "description": (MEDS.codeDescription, XSD.string),
    "prediction_time": (MEDS.predictionTime, XSD.dateTime),
    "boolean_value": (MEDS.booleanValue, XSD.boolean),
    "integer_value": (MEDS.integerValue, XSD.integer),
    "float_value": (MEDS.floatValue, XSD.double),
    "categorical_value": (MEDS.categoricalValue, XSD.string),
}


def map_label_df(
    df: pl.DataFrame,
    offset: int,
    dataset_uri: URIRef | None = None,
    mode=None,
    task: str | None = None,
    base: Namespace = MEDS_INSTANCES,
) -> Generator[
    tuple[URIRef, URIRef, URIRef | Literal],
    None,
    None,
]:
    """
    Yield triples for a batch of MEDS LabelSchema rows.
    Optimized for large DataFrames (500k+ rows).
    Avoids list materialization.

    With `task`, the labels belong to that task: their IRIs are
    label/<task>/<subject>_<row>, with rows counted within the task, and each
    one is linked to the task node (task/<task>) by dct:isPartOf. The task
    node, labelled with the task name, is written with the first batch.
    """
    task_uri = None
    if task is not None:
        task_key = quote(task, safe="-._~")
        task_uri = URIRef(base[f"task/{task_key}"])
        if offset == 0:
            yield (task_uri, RDFS.label, Literal(task, datatype=XSD.string))

    # ---- Precompute column indices ----
    col_idx = {name: i for i, name in enumerate(df.columns)}

    # ---- Determine available literal columns once ----
    literal_columns = {
        name: (col_idx[name], p, dtype)
        for name, (p, dtype) in _literals_dict.items()
        if name in col_idx
    }

    # ---- Streaming iteration ----
    for i, row in enumerate(df.iter_rows()):
        subject_id = row[col_idx["subject_id"]]
        subject_uri = URIRef(base[f"subject/{subject_id}"])

        if task_uri is None:
            label_uri = URIRef(base[f"label/{subject_id}_{offset + i}"])
        else:
            label_uri = URIRef(base[f"label/{task_key}/{subject_id}_{offset + i}"])

        yield (label_uri, RDF.type, MEDS.LabelSample)
        yield (label_uri, MEDS.hasSubject, subject_uri)
        if task_uri is not None:
            yield (label_uri, DCT.isPartOf, task_uri)

        # ---- Literal fields ----
        for _, (idx, predicate, dtype) in literal_columns.items():
            value = row[idx]
            if value is not None:
                literal = (
                    double_literal(value) if dtype == XSD.double else Literal(value, datatype=dtype)
                )
                yield (label_uri, predicate, literal)

        # ---- Provenance ----
        if dataset_uri is not None:
            yield (
                label_uri,
                PROV.wasDerivedFrom,
                dataset_uri,
            )

import hashlib
from collections.abc import Generator

import polars as pl
from rdflib import Literal, Namespace, URIRef
from rdflib.namespace import DCAT, PROV, RDF, RDFS, XSD
from rdflib.namespace import DCTERMS as DCT

from ..namespace import MEDS, MEDS_INSTANCES
from ..utils.rdf_utils import _encode_iri_chars, is_valid_nt_iri, to_literal


def _first(d: dict, key: str):
    """First value of column `key`, or None when absent or null."""
    col = d.get(key)
    if col is None or col.len() == 0:
        return None
    return col[0]


def _iri_or_literal(value) -> URIRef | Literal:
    """An absolute IRI as a URIRef (illegal characters percent-encoded), anything
    else (a local path, a relative reference) as an xsd:anyURI literal.

    rdflib only warns when given an invalid IRI, and the N-Triples sink then fails
    on it, so the value is checked here.
    """
    text = str(value)
    if is_valid_nt_iri(iri := _encode_iri_chars(text)):
        return URIRef(iri)
    return to_literal(text, XSD.anyURI)


# Mapping for simple literal properties (dataset-level)
# NOTE: ETL fields are handled separately (as a prov:Activity)
_literals_dict = {
    "dataset_name": (DCT.title, XSD.string),
    "meds_version": (MEDS.medsVersion, XSD.string),
    "created_at": (DCT.created, XSD.dateTime),
    # keep description_uri/location handled via distribution (see below)
}

# MEDS-specific repeated-literal properties (one triple per column)
_column_list_dict = {
    "site_id_columns": (MEDS.siteIdColumn, XSD.string),
    "subject_id_columns": (MEDS.subjectIdColumn, XSD.string),
    "raw_source_id_columns": (MEDS.rawSourceIdColumn, XSD.string),
    "code_modifier_columns": (MEDS.codeModifierColumn, XSD.string),
    "additional_value_modality_columns": (MEDS.additionalValueModalityColumn, XSD.string),
    "other_extension_columns": (MEDS.otherExtensionColumn, XSD.string),
}


def _derived_uri(kind: str, dataset_uri: URIRef, base: Namespace = MEDS_INSTANCES) -> URIRef:
    """IRI of a node that belongs to the dataset (license, distribution, ETL),
    derived from the dataset IRI so that it is the same on every run."""
    digest = hashlib.sha256(str(dataset_uri).encode()).hexdigest()[:16]
    return URIRef(base[f"{kind}/{digest}"])


def etl_activity_uri(dataset_uri: URIRef, base: Namespace = MEDS_INSTANCES) -> URIRef:
    """IRI of the ETL activity that generated the dataset."""
    return _derived_uri("etl", dataset_uri, base)


def map_dataset_metadata_df(
    df: pl.DataFrame,
    offset: int,
    dataset_uri: URIRef,
    mode=None,
    base: Namespace = MEDS_INSTANCES,
) -> Generator[tuple[URIRef, URIRef, URIRef | Literal], None, None]:
    """
    Yield RDF triples for a DatasetMetadataSchema dict.

    Fully streaming, no graph mutation; returns triples like
    map_event_df/map_label_df for consistency.
    """
    _dict = df.to_dict()

    # ---- Types ----
    yield (dataset_uri, RDF.type, MEDS.DatasetMetadata)
    yield (dataset_uri, RDF.type, DCAT.Dataset)

    # ---- Simple literal fields ----
    for field, (prop, dtype) in _literals_dict.items():
        if field in _dict and _dict[field][0] is not None:
            yield (dataset_uri, prop, to_literal(_dict[field][0], dtype))

    # ---- Repeated literal column lists ----
    for field, (prop, dtype) in _column_list_dict.items():
        if field in _dict and _dict[field].len() > 0 and _dict[field][0] is not None:
            for v in _dict[field][0].to_list():
                if v is not None:
                    yield (dataset_uri, prop, to_literal(v, dtype))

    # ---- Dataset version ----
    if "dataset_version" in _dict and _dict["dataset_version"][0] is not None:
        version_uri = URIRef(f"{dataset_uri}_{_encode_iri_chars(str(_dict['dataset_version'][0]))}")
        yield (dataset_uri, DCT.hasVersion, version_uri)

    # ---- License ----
    if "license" in _dict and _dict["license"][0] is not None:
        license_uri = _derived_uri("dataset_license", dataset_uri, base)
        yield (license_uri, RDF.type, DCT.LicenseDocument)
        yield (license_uri, RDFS.label, to_literal(_dict["license"][0], XSD.string))
        yield (dataset_uri, DCT.license, license_uri)

    # ---- Distribution ----
    if (location := _first(_dict, "location_uri")) is not None:
        dist_uri = _derived_uri("distribution", dataset_uri, base)
        yield (dist_uri, RDF.type, DCAT.Distribution)
        yield (dist_uri, DCAT.downloadURL, _iri_or_literal(location))
        if (description := _first(_dict, "description_uri")) is not None:
            yield (dist_uri, DCAT.accessURL, _iri_or_literal(description))
        yield (dataset_uri, DCAT.distribution, dist_uri)

    # ---- ETL activity ----
    activity_uri = etl_activity_uri(dataset_uri, base)
    yield (activity_uri, RDF.type, PROV.Activity)
    yield (dataset_uri, PROV.wasGeneratedBy, activity_uri)

    if (etl_name := _first(_dict, "etl_name")) is not None:
        yield (activity_uri, RDFS.label, to_literal(etl_name, XSD.string))
    if (etl_version := _first(_dict, "etl_version")) is not None:
        yield (
            activity_uri,
            DCT.hasVersion,
            URIRef(f"{activity_uri}_{_encode_iri_chars(str(etl_version))}"),
        )

    notes = "\n\n".join(
        n for n in (_first(_dict, "etl_notes"), _first(_dict, "protocol_notes")) if n
    )
    if notes != "":
        yield (activity_uri, RDFS.comment, to_literal(notes, XSD.string))

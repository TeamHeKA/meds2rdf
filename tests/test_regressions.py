"""Regression tests for bugs found in v2.0.0."""

import gzip
import math
from collections import Counter

import polars as pl
import pytest
from rdflib import RDF, XSD, Graph, Literal, URIRef

from meds2rdf import Config, MedsRDFConverter, MEDSSchema, NTriplesSink, SemanticMode
from meds2rdf.mapping.code_mapper import map_code_df
from meds2rdf.mapping.event_mapper import map_event_df
from meds2rdf.mapping.label_mapper import map_label_df
from meds2rdf.mapping.metadata_mapper import map_dataset_metadata_df
from meds2rdf.namespace import MEDS, MEDS_INSTANCES
from meds2rdf.utils.rdf_utils import curie_to_uri, generate_code_uri, is_valid_nt_iri

TRICKY = [
    "Normal <3 Seconds",
    "Abnormal >3 Seconds",
    'say "hi"',
    "a\\b",
    "x  y",
    "[ref]",
    "__x__",
    "{a|b}",
    "line1\nline2",
    "tab\there",
    "trailing ",
]


def _events(codes, **cols):
    return pl.DataFrame({"subject_id": [1] * len(codes), "code": codes, **cols})


@pytest.mark.parametrize("mode", list(SemanticMode))
def test_event_triples_are_not_duplicated(mode):
    triples = list(map_event_df(_events(["A//1", "A//2", "A//1", "A//1"]), 0, mode=mode))
    dup = [t for t, n in Counter(triples).items() if n > 1]
    assert dup == []
    ev = URIRef(MEDS_INSTANCES["event/1_0"])
    assert (ev, MEDS.hasSubject, URIRef(MEDS_INSTANCES["subject/1"])) in triples


def test_text_and_code_literals_are_preserved(tmp_path):
    df = _events(TRICKY, text_value=TRICKY)
    sink = NTriplesSink(tmp_path, gzip_mode=False)
    sink.add_many(map_event_df(df, 0))
    sink.close()
    g = Graph().parse(tmp_path / "part-00000.nt", format="nt")  # must be valid N-Triples
    texts = {str(o) for o in g.objects(None, MEDS.textValue)}
    codes = {str(o) for s, o in g.subject_objects(MEDS.codeString) if "/event/" in str(s)}
    assert texts == set(TRICKY)
    assert codes == set(TRICKY)


def test_code_metadata_attaches_to_event_code_node():
    code = 'LAB  1"x" (mg) '
    ev_code = next(o for _, p, o in map_event_df(_events([code]), 0) if p == MEDS.hasCode)
    triples = list(map_code_df(pl.DataFrame({"code": [code], "description": ['desc <1> "q"']}), 0))
    assert (ev_code, RDF.type, MEDS.Code) in triples
    assert (ev_code, MEDS.codeString, Literal(code, datatype=XSD.string)) in triples
    assert (ev_code, MEDS.codeDescription, Literal('desc <1> "q"', datatype=XSD.string)) in triples


def test_parent_code_triples_emitted_once_per_batch():
    df = pl.DataFrame({"code": ["A", "B"], "parent_codes": [["LOINC/1-2"], ["LOINC/1-2"]]})
    triples = list(map_code_df(df, 0))
    assert [n for n in Counter(triples).values() if n > 1] == []
    assert sum(1 for _, p, _ in triples if p == MEDS.parentCode) == 2


def test_external_code_iri_is_valid():
    uri = curie_to_uri("SNOMED/123 456<x>")
    assert " " not in uri and "<" not in uri
    assert uri == URIRef("http://purl.bioontology.org/ontology/SNOMED/123%20456%3Cx%3E")
    assert curie_to_uri("LOINC/2347-3") == URIRef("http://purl.bioontology.org/ontology/LNC/2347-3")


def test_label_string_literals_are_preserved():
    df = pl.DataFrame({"subject_id": [1], "categorical_value": ["<5 days"]})
    assert (
        URIRef(MEDS_INSTANCES["label/1_0"]),
        MEDS.categoricalValue,
        Literal("<5 days", datatype=XSD.string),
    ) in list(map_label_df(df, 0))


def test_metadata_nulls_do_not_become_literals():
    uri = URIRef(MEDS_INSTANCES["dataset_metadata/x"])
    df = pl.DataFrame(
        {
            "dataset_name": ["d"],
            "etl_name": [None],
            "etl_version": [None],
            "location_uri": [None],
            "etl_notes": [None],
            "protocol_notes": ["p"],
            "site_id_columns": [None],
        },
        schema_overrides={"site_id_columns": pl.List(pl.Utf8)},
    )
    triples = list(map_dataset_metadata_df(df, 0, uri))
    assert all(str(o) != "None" for _, _, o in triples)
    assert any(str(o) == "p" for _, _, o in triples)  # protocol notes without a leading "\n\n"


def _write_meds(root):
    (root / "data").mkdir(parents=True)
    (root / "metadata").mkdir()
    (root / "labels" / "task_a").mkdir(parents=True)
    (root / "labels" / "task_b").mkdir(parents=True)
    pl.DataFrame({"subject_id": [1, 2], "code": ["A", "B"]}).write_parquet(
        root / "data" / "0.parquet"
    )
    for t, v in [("task_a", True), ("task_b", False)]:
        pl.DataFrame({"subject_id": [1], "boolean_value": [v]}).write_parquet(
            root / "labels" / t / "0.parquet"
        )


def _parse_parts(out):
    """The graph of every part file in `out`, each parsed on its own as N-Triples."""
    g = Graph()
    for part in sorted(out.glob("part-*.nt*")):
        opener = gzip.open if part.suffix == ".gz" else open
        g.parse(data=opener(part, "rt").read(), format="nt")
    return g


def test_converter_exports_labels_from_task_directories(tmp_path):
    _write_meds(tmp_path / "meds")
    MedsRDFConverter(tmp_path / "meds").convert(
        NTriplesSink(tmp_path / "out", gzip_mode=False), Config(schemas={MEDSSchema.LABELS})
    )
    g = _parse_parts(tmp_path / "out")
    assert len(set(g.subjects(RDF.type, MEDS.LabelSample))) == 2


def test_nt_sink_rotation_leaves_no_empty_file(tmp_path):
    sink = NTriplesSink(tmp_path, gzip_mode=True)
    sink.max_triples_per_file = 2
    for i in range(4):
        sink.add(URIRef(f"http://a/{i}"), URIRef("http://p"), URIRef("http://o"))
    sink.close()
    parts = sorted(tmp_path.iterdir())
    assert [p.name for p in parts] == ["part-00000.nt.gz", "part-00001.nt.gz"]
    assert all(len(gzip.open(p, "rt").read().splitlines()) == 2 for p in parts)


def test_distinct_codes_get_distinct_iris():
    codes = ["LAB//Hämoglobin", "LAB//Hömoglobin", "A B", "A_B", "A/B", "A//B", "A///B", "A////B"]
    uris = [generate_code_uri(c) for c in codes]
    assert len(set(uris)) == len(codes)
    assert all(is_valid_nt_iri(str(u)) for u in uris)
    assert generate_code_uri("LAB//GLUCOSE") == URIRef(MEDS_INSTANCES["code/LAB/GLUCOSE"])
    assert generate_code_uri("MEDS_BIRTH") == URIRef(MEDS_INSTANCES["code/MEDS_BIRTH"])


def test_meds_style_external_code_has_no_double_slash():
    expected = URIRef("http://purl.bioontology.org/ontology/ICD10CM/E11.9")
    assert curie_to_uri("ICD10CM//E11.9") == expected
    assert curie_to_uri("ICD10CM/E11.9") == expected
    assert curie_to_uri("ICD10CM:E11.9") == expected
    assert curie_to_uri("http://example.org/a//b") == URIRef("http://example.org/a//b")


def _code_predicates(codes, mode):
    skip = {MEDS.hasSubject, MEDS.hasCode}
    return [
        p
        for s, p, _ in map_event_df(_events(codes), 0, mode=mode)
        if "/subject/" in str(s)
        and p.startswith(str(MEDS))
        and p not in skip
        and p != MEDS.subjectId
    ]


def test_full_mode_predicates_are_valid_and_case_sensitive(tmp_path):
    codes = ["LAB//pH #2", "MED//50% dextrose", "lab//Glucose", "LAB//Glucose", "LAB//GLUCOSE"]
    preds = _code_predicates([*codes, "X//[a]{b}"], SemanticMode.FULL)
    assert len(preds) == len(set(preds)) == len(codes) + 1
    assert MEDS.hasLabGlucose in preds  # all-caps codes keep the readable name
    assert all(str(p).count("#") == 1 and is_valid_nt_iri(str(p)) for p in preds)
    assert any(str(p).startswith(str(MEDS) + "hasLabPh%232_") for p in preds)
    sink = NTriplesSink(tmp_path, gzip_mode=False)
    sink.add_many(map_event_df(_events(codes), 0, mode=SemanticMode.FULL))
    sink.close()
    Graph().parse(tmp_path / "part-00000.nt", format="nt")  # must be valid N-Triples


def test_partial_mode_predicate_uses_code_vocabulary():
    preds = _code_predicates(["LAB//1", "LAB//2", "lab//3", "ENTRY_MODE//6"], SemanticMode.PARTIAL)
    assert preds[0] == preds[1] == MEDS.hasLab
    assert preds[2].startswith(str(MEDS) + "hasLab_")
    assert preds[3] == MEDS.hasEntryMode


@pytest.mark.parametrize(
    ("value", "lexical"), [(math.nan, "NaN"), (math.inf, "INF"), (-math.inf, "-INF")]
)
def test_special_doubles_use_xsd_lexical_forms(value, lexical):
    event = list(map_event_df(_events(["A"], numeric_value=[value]), 0))
    label = list(map_label_df(pl.DataFrame({"subject_id": [1], "float_value": [value]}), 0))
    expected = Literal(lexical, datatype=XSD.double)
    assert any(p == MEDS.numericValue and o.n3() == expected.n3() for _, p, o in event)
    assert any(p == MEDS.floatValue and o.n3() == expected.n3() for _, p, o in label)


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("s3://bucket/meds/", URIRef("s3://bucket/meds/")),
        ("https://x.org/my data", URIRef("https://x.org/my%20data")),
        ("/data/my dataset", Literal("/data/my dataset", datatype=XSD.anyURI)),
        ("relative/dir", Literal("relative/dir", datatype=XSD.anyURI)),
    ],
)
def test_distribution_location_is_valid_n_triples(tmp_path, location, expected):
    uri = URIRef(MEDS_INSTANCES["dataset_metadata/x"])
    df = pl.DataFrame({"location_uri": [location], "description_uri": [location]})
    triples = list(map_dataset_metadata_df(df, 0, uri))
    assert sum(1 for _, _, o in triples if o == expected) == 2
    sink = NTriplesSink(tmp_path, gzip_mode=False)
    sink.add_many(triples)
    sink.close()
    Graph().parse(tmp_path / "part-00000.nt", format="nt")


def test_nt_sink_removes_part_files_of_an_earlier_run(tmp_path):
    def run(n, gzip_mode):
        sink = NTriplesSink(tmp_path, gzip_mode=gzip_mode)
        sink.max_triples_per_file = 1
        for i in range(n):
            sink.add(URIRef(f"http://a/{i}"), URIRef("http://p"), URIRef("http://o"))
        sink.close()

    (tmp_path / "notes.txt").write_text("keep")
    run(3, gzip_mode=True)
    run(2, gzip_mode=False)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "notes.txt",
        "part-00000.nt",
        "part-00001.nt",
    ]


def test_converter_closes_the_sink_when_conversion_fails(tmp_path):
    _write_meds(tmp_path / "meds")
    (tmp_path / "meds" / "metadata" / "codes.parquet").write_text("not parquet")
    with pytest.raises(Exception, match="parquet"):  # fails after the events are written
        MedsRDFConverter(tmp_path / "meds").convert(
            NTriplesSink(tmp_path / "out", gzip_mode=True), Config(schemas={MEDSSchema.CODES})
        )
    # the events written before the failure are flushed into complete gzip files
    g = _parse_parts(tmp_path / "out")
    assert len(set(g.subjects(RDF.type, MEDS.Event))) == 2


def _write_meds_files(root):
    """Two event files and two label files per task, to exercise file ordering."""
    _write_meds(root)
    pl.DataFrame({"subject_id": [3], "code": ["C"]}).write_parquet(root / "data" / "1.parquet")
    pl.DataFrame({"subject_id": [3], "boolean_value": [True]}).write_parquet(
        root / "labels" / "task_a" / "1.parquet"
    )


def _convert_to_text(meds, out, cfg):
    MedsRDFConverter(meds).convert(NTriplesSink(out, gzip_mode=False), cfg)
    return "".join(p.read_text() for p in sorted(out.glob("part-*.nt")))


def test_output_does_not_depend_on_file_listing_order(tmp_path, monkeypatch):
    from pathlib import Path

    _write_meds_files(tmp_path / "meds")
    cfg = Config(schemas={MEDSSchema.LABELS})
    expected = _convert_to_text(tmp_path / "meds", tmp_path / "a", cfg)
    rglob, iterdir = Path.rglob, Path.iterdir
    monkeypatch.setattr(Path, "rglob", lambda self, pat: reversed(list(rglob(self, pat))))
    monkeypatch.setattr(Path, "iterdir", lambda self: reversed(list(iterdir(self))))
    assert _convert_to_text(tmp_path / "meds", tmp_path / "b", cfg) == expected


def test_conversion_is_reproducible(tmp_path):
    import json

    meds = tmp_path / "meds"
    _write_meds_files(meds)
    metadata = {
        "dataset_name": "demo",
        "dataset_version": "1",
        "etl_name": "etl",
        "etl_version": "2",
        "meds_version": "0.4.0",
        "created_at": "2025-01-01T00:00:00",
        "license": "CC BY 4.0",
        "location_uri": "https://example.org/demo",
    }
    (meds / "metadata" / "dataset.json").write_text(json.dumps(metadata))
    cfg = Config(schemas={MEDSSchema.DATASET_METADATA, MEDSSchema.LABELS})
    first = _convert_to_text(meds, tmp_path / "a", cfg)
    assert first == _convert_to_text(meds, tmp_path / "b", cfg)
    # the same metadata, formatted differently, keeps its IRIs
    (meds / "metadata" / "dataset.json").write_text(json.dumps(metadata, indent=2))
    assert first == _convert_to_text(meds, tmp_path / "c", cfg)
    # different metadata gets a different dataset IRI
    (meds / "metadata" / "dataset.json").write_text(
        json.dumps({**metadata, "dataset_version": "3"})
    )
    dataset = {s for s, _, _ in Graph().parse(data=first, format="nt") if "/dataset_metadata/" in s}
    other = _convert_to_text(meds, tmp_path / "d", cfg)
    assert len(dataset) == 1 and next(iter(dataset)) not in other


def test_labels_record_their_task(tmp_path, caplog):
    from rdflib.namespace import DCTERMS, RDFS

    meds = tmp_path / "meds"
    _write_meds_files(meds)
    (meds / "labels" / "task_b").rename(meds / "labels" / "task b")
    pl.DataFrame({"subject_id": [9], "boolean_value": [True]}).write_parquet(
        meds / "labels" / "loose.parquet"
    )
    g = Graph().parse(
        data=_convert_to_text(meds, tmp_path / "out", Config(schemas={MEDSSchema.LABELS})),
        format="nt",
    )
    tasks = {str(o): s for s, o in g.subject_objects(RDFS.label) if "/task/" in s}
    assert set(tasks) == {"task_a", "task b"}
    assert tasks["task b"] == URIRef(MEDS_INSTANCES["task/task%20b"])
    per_task = Counter(
        g.value(lbl, DCTERMS.isPartOf) for lbl in g.subjects(RDF.type, MEDS.LabelSample)
    )
    assert per_task == {tasks["task_a"]: 2, tasks["task b"]: 1}
    # subject 1 has a label in both tasks: two distinct label nodes, rows counted per task
    assert (URIRef(MEDS_INSTANCES["label/task_a/1_0"]), DCTERMS.isPartOf, tasks["task_a"]) in g
    assert (URIRef(MEDS_INSTANCES["label/task%20b/1_0"]), DCTERMS.isPartOf, tasks["task b"]) in g
    assert "loose.parquet" in caplog.text


def test_splits_and_labels_link_to_the_dataset(tmp_path):
    from rdflib import PROV

    meds = tmp_path / "meds"
    _write_meds_files(meds)
    (meds / "metadata" / "dataset.json").write_text('{"dataset_name": "demo"}')
    pl.DataFrame({"subject_id": [1, 2], "split": ["train", "held_out"]}).write_parquet(
        meds / "metadata" / "subject_splits.parquet"
    )
    cfg = Config(schemas={MEDSSchema.DATASET_METADATA, MEDSSchema.SPLITS, MEDSSchema.LABELS})
    g = Graph().parse(data=_convert_to_text(meds, tmp_path / "out", cfg), format="nt")
    dataset = g.value(None, RDF.type, MEDS.DatasetMetadata)
    labels = set(g.subjects(RDF.type, MEDS.LabelSample))
    assert labels and all((lbl, PROV.wasDerivedFrom, dataset) in g for lbl in labels)
    for sid in (1, 2):
        subject = URIRef(MEDS_INSTANCES[f"subject/{sid}"])
        assert (subject, PROV.wasDerivedFrom, dataset) in g


def test_conversion_records_its_provenance(tmp_path):
    from rdflib import PROV, RDFS
    from rdflib.namespace import DCTERMS

    from meds2rdf.mapping.provenance_mapper import meds2rdf_version
    from meds2rdf.namespace import MEDS_ONTOLOGY_VERSION

    meds = tmp_path / "meds"
    _write_meds_files(meds)
    (meds / "metadata" / "dataset.json").write_text('{"dataset_name": "demo", "etl_name": "e"}')
    cfg = Config(schemas={MEDSSchema.DATASET_METADATA, MEDSSchema.LABELS}, mode=SemanticMode.FULL)
    g = Graph().parse(data=_convert_to_text(meds, tmp_path / "out", cfg), format="nt")

    dataset = g.value(None, RDF.type, MEDS.DatasetMetadata)
    etl = g.value(dataset, PROV.wasGeneratedBy)
    conversion = g.value(None, PROV.used, dataset)
    agent = g.value(conversion, PROV.wasAssociatedWith)
    assert (conversion, RDF.type, PROV.Activity) in g
    assert (conversion, PROV.used, MEDS_ONTOLOGY_VERSION) in g
    assert (conversion, PROV.wasInformedBy, etl) in g
    assert (agent, RDF.type, PROV.SoftwareAgent) in g
    assert str(g.value(agent, DCTERMS.hasVersion)) == meds2rdf_version()
    comment = str(g.value(conversion, RDFS.comment))
    assert "semantic mode: FULL" in comment and "parts: events, dataset_metadata, labels" in comment
    # the dataset is still generated by the ETL only
    assert set(g.objects(dataset, PROV.wasGeneratedBy)) == {etl}

    # without dataset metadata, the conversion is recorded without a dataset
    g = Graph().parse(
        data=_convert_to_text(meds, tmp_path / "out2", Config(schemas={MEDSSchema.LABELS})),
        format="nt",
    )
    conversions = set(g.subjects(RDF.type, PROV.Activity))
    assert (
        len(conversions) == 1
        and g.value(next(iter(conversions)), PROV.used) == MEDS_ONTOLOGY_VERSION
    )


def test_base_iri_sets_the_namespace_of_every_instance(tmp_path):
    import json

    meds = tmp_path / "meds"
    _write_meds_files(meds)
    (meds / "metadata" / "dataset.json").write_text(
        json.dumps({"dataset_name": "demo", "license": "CC0", "location_uri": "https://x.org/d"})
    )
    pl.DataFrame({"code": ["A"], "parent_codes": [["ICD10CM//E11.9", "LOCAL//P"]]}).write_parquet(
        meds / "metadata" / "codes.parquet"
    )
    pl.DataFrame({"subject_id": [1], "split": ["train"]}).write_parquet(
        meds / "metadata" / "subject_splits.parquet"
    )
    cfg = Config(schemas=MEDSSchema.all(), mode=SemanticMode.FULL, base_iri="https://h.org/meds")
    assert cfg.base_iri == "https://h.org/meds/"
    text = _convert_to_text(meds, tmp_path / "out", cfg)
    g = Graph().parse(data=text, format="nt")

    assert "teamheka.github.io/meds-data" not in text
    for cls in (MEDS.Subject, MEDS.Event, MEDS.Code, MEDS.LabelSample, MEDS.DatasetMetadata):
        nodes = set(g.subjects(RDF.type, cls))
        assert nodes, cls
        # external codes keep their vocabulary IRIs
        local = {n for n in nodes if "bioontology.org" not in n}
        assert all(n.startswith("https://h.org/meds/") for n in local), cls
    assert (URIRef("https://h.org/meds/code/LOCAL/P"), RDF.type, MEDS.Code) in g


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://h.org/meds/", "https://h.org/meds/"),
        ("https://h.org/meds", "https://h.org/meds/"),
        ("https://h.org/meds#", "https://h.org/meds#"),
        ("urn:example:meds", "urn:example:meds:"),
        ("relative/path", None),
        ("C:/data", None),
        ("https://h.org/a b", None),
        ("https://h.org/m?x=1", None),
        ("https://h.org/m#x", None),
    ],
)
def test_base_iri_is_validated(base, expected):
    if expected is None:
        with pytest.raises(ValueError):
            Config(base_iri=base)
    else:
        assert Config(base_iri=base).base_iri == expected


def test_meds2rdf_works_without_pyshacl():
    import subprocess
    import sys

    code = """
import sys
sys.modules["pyshacl"] = None  # as if pyshacl were not installed
import meds2rdf, meds2rdf.cli, meds2rdf.utils
from rdflib import Graph
try:
    meds2rdf.utils.run_shacl_validation(Graph(), "shapes.ttl")
except ImportError as err:
    assert "meds2rdf[shacl]" in str(err), err
else:
    raise AssertionError("no ImportError")
"""
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr


def test_output_has_no_duplicates_and_does_not_depend_on_batch_size(tmp_path):
    """Code, subject and split nodes used to be written once per batch, so a
    graph had duplicate triples and its content depended on the batch size."""
    from test_converter import write_meds_dataset

    meds = tmp_path / "meds"
    write_meds_dataset(meds)

    outputs = []
    for batch_size in (1, 2, 256_000):
        out = tmp_path / f"out_{batch_size}"
        MedsRDFConverter(meds).convert(
            sink=NTriplesSink(out, batch_size=batch_size, gzip_mode=False),
            cfg=Config(schemas=MEDSSchema.all(), batch_size=batch_size, show_progress=False),
        )
        lines = [line for part in sorted(out.glob("part-*.nt")) for line in part.open()]
        assert len(lines) == len(set(lines)), f"duplicates with batch_size={batch_size}"
        outputs.append(lines)

    assert outputs[0] == outputs[1] == outputs[2]


def test_gzip_level_defaults_to_6_and_is_configurable(tmp_path):
    """Part files were compressed at level 9, about three times slower than level 6."""

    def write(out, **kwargs):
        sink = NTriplesSink(out, **kwargs)
        sink.add(URIRef("urn:s"), URIRef("urn:p"), Literal("o"))
        sink.close()
        return (out / "part-00000.nt.gz").read_bytes()

    # byte 8 of a gzip header (XFL): 2 for level 9, 4 for level 1, 0 otherwise
    assert write(tmp_path / "default")[8] == 0
    assert write(tmp_path / "level9", compresslevel=9)[8] == 2
    assert write(tmp_path / "level1", compresslevel=1)[8] == 4
    with pytest.raises(ValueError):
        NTriplesSink(tmp_path / "bad", compresslevel=0)


def _write_sharded_meds(root):
    """A MEDS dataset with three data files of a few events each, plus codes."""
    (root / "data" / "train").mkdir(parents=True)
    (root / "data" / "held_out").mkdir(parents=True)
    (root / "metadata").mkdir()
    shards = {
        "train/0.parquet": ([1, 1, 2], ["LAB//A", "LAB//B", "LAB//A"]),
        "train/1.parquet": ([3, 3], ["LAB//C", "LAB//A"]),
        "held_out/0.parquet": ([4], ["LAB//B"]),
    }
    for name, (sids, codes) in shards.items():
        pl.DataFrame(
            {"subject_id": sids, "code": codes, "numeric_value": [1.5] * len(sids)}
        ).write_parquet(root / "data" / name)
    pl.DataFrame({"code": ["LAB//A", "LAB//B"], "description": ["a", "b"]}).write_parquet(
        root / "metadata" / "codes.parquet"
    )


@pytest.mark.parametrize("gzip_mode", [False, True])
def test_parallel_conversion_writes_the_same_parts_as_sequential(tmp_path, gzip_mode):
    meds = tmp_path / "meds"
    _write_sharded_meds(meds)

    def convert(workers):
        out = tmp_path / f"out_{workers}_{gzip_mode}"
        sink = NTriplesSink(out, gzip_mode=gzip_mode)
        sink.max_triples_per_file = 7  # several parts per data file
        cfg = Config(schemas={MEDSSchema.CODES}, batch_size=2, show_progress=False, workers=workers)
        MedsRDFConverter(meds).convert(sink=sink, cfg=cfg)
        opener = gzip.open if gzip_mode else open
        return {p.name: opener(p, "rb").read() for p in sorted(out.iterdir())}

    sequential, parallel = convert(1), convert(3)
    assert len(sequential) > 3
    assert parallel == sequential  # same part files, same bytes, no scratch folder left
    lines = [line for data in sequential.values() for line in data.splitlines()]
    assert len(lines) == len(set(lines))
    # event IRIs number the rows across the sorted data files
    events = {line.split()[0] for line in lines if b"/event/" in line.split()[0]}
    assert len(events) == 6
    assert any(b"/event/4_0>" in e for e in events)  # held_out/0.parquet sorts first


def test_parallel_conversion_needs_an_ntriples_sink(tmp_path):
    from rdflib import Graph as _Graph

    from meds2rdf import GraphSink

    meds = tmp_path / "meds"
    _write_sharded_meds(meds)
    with pytest.raises(ValueError, match="NTriplesSink"):
        MedsRDFConverter(meds).convert(
            sink=GraphSink(_Graph()), cfg=Config(workers=2, show_progress=False)
        )
    with pytest.raises(ValueError, match="workers"):
        Config(workers=0)


def test_parallel_conversion_reports_a_worker_failure_and_cleans_up(tmp_path):
    meds = tmp_path / "meds"
    _write_sharded_meds(meds)
    pl.DataFrame({"subject_id": [9]}).write_parquet(
        meds / "data" / "train" / "2.parquet"
    )  # no code
    out = tmp_path / "out"
    with pytest.raises(KeyError):
        MedsRDFConverter(meds).convert(
            sink=NTriplesSink(out, gzip_mode=False), cfg=Config(workers=2, show_progress=False)
        )
    assert not (out / ".meds2rdf-parts").exists()


def test_a_missing_part_fails_before_the_events_are_written(tmp_path):
    meds = tmp_path / "meds"
    _write_sharded_meds(meds)  # no labels folder
    with pytest.raises(FileNotFoundError, match="labels folder"):
        MedsRDFConverter(meds).convert(
            sink=NTriplesSink(tmp_path / "out"), cfg=Config(schemas={MEDSSchema.LABELS})
        )
    assert list((tmp_path / "out").iterdir()) == []


def _write_split_sharded_labels(root):
    """Labels of one task stored by split, as ACES writes them: labels/<split>/0.parquet."""
    _write_sharded_meds(root)
    for split, sids in {"train": [1, 2], "tuning": [3], "held_out": [4]}.items():
        (root / "labels" / split).mkdir(parents=True)
        pl.DataFrame({"subject_id": sids, "boolean_value": [True] * len(sids)}).write_parquet(
            root / "labels" / split / "0.parquet"
        )


def _label_tasks_of(out):
    from rdflib import RDFS
    from rdflib.namespace import DCTERMS

    g = _parse_parts(out)
    labels = set(g.subjects(RDF.type, MEDS.LabelSample))
    tasks = {
        str(o): set(g.subjects(DCTERMS.isPartOf, t))
        for t, o in g.subject_objects(RDFS.label)
        if "/task/" in str(t)
    }
    return labels, tasks


def test_label_tasks_name_the_folder_of_each_task(tmp_path):
    """MEDS leaves the task folder to the user: labels/ split by split held one task,
    but each split folder was exported as a task named train, tuning or held_out."""
    meds = tmp_path / "meds"
    _write_split_sharded_labels(meds)
    (meds / "tasks" / "mortality" / "30d").mkdir(parents=True)
    pl.DataFrame({"subject_id": [2], "boolean_value": [False]}).write_parquet(
        meds / "tasks" / "mortality" / "30d" / "0.parquet"
    )
    cfg = Config(
        label_tasks={"los": "labels", "mortality/30d": meds / "tasks" / "mortality" / "30d"},
        show_progress=False,
    )
    assert MEDSSchema.LABELS in cfg.schemas
    MedsRDFConverter(meds).convert(sink=NTriplesSink(tmp_path / "out", gzip_mode=False), cfg=cfg)

    labels, tasks = _label_tasks_of(tmp_path / "out")
    assert set(tasks) == {"los", "mortality/30d"}
    assert len(tasks["los"]) == 4 and len(tasks["mortality/30d"]) == 1
    assert labels == tasks["los"] | tasks["mortality/30d"]
    assert any("/label/mortality%2F30d/2_0" in str(label) for label in labels)


def test_split_named_label_folders_are_reported(tmp_path, caplog):
    meds = tmp_path / "meds"
    _write_split_sharded_labels(meds)
    MedsRDFConverter(meds).convert(
        sink=NTriplesSink(tmp_path / "out", gzip_mode=False),
        cfg=Config(schemas={MEDSSchema.LABELS}, show_progress=False),
    )
    assert "named like splits" in caplog.text and "label_tasks" in caplog.text
    _, tasks = _label_tasks_of(tmp_path / "out")
    assert set(tasks) == {"train", "tuning", "held_out"}  # default discovery is unchanged


def test_a_missing_label_task_folder_fails_before_the_events(tmp_path):
    meds = tmp_path / "meds"
    _write_sharded_meds(meds)
    with pytest.raises(FileNotFoundError, match="label folder of task 'los'"):
        MedsRDFConverter(meds).convert(
            sink=NTriplesSink(tmp_path / "out"), cfg=Config(label_tasks={"los": "nowhere"})
        )
    assert list((tmp_path / "out").iterdir()) == []
    with pytest.raises(ValueError):
        Config(label_tasks={})


def test_data_files_may_store_ids_and_codes_with_different_types(tmp_path):
    """The subject and code nodes were collected by concatenating the column of every
    data file, which failed when files stored it with different types."""
    meds = tmp_path / "meds"
    (meds / "data").mkdir(parents=True)
    pl.DataFrame(
        {"subject_id": pl.Series([1, 2], dtype=pl.Int64), "code": ["LAB//A", "LAB//B"]}
    ).write_parquet(meds / "data" / "0.parquet")
    pl.DataFrame(
        {
            "subject_id": pl.Series([2, 3], dtype=pl.Int32),
            "code": pl.Series(["LAB//B", "LAB//C"], dtype=pl.Categorical),
        }
    ).write_parquet(meds / "data" / "1.parquet")
    MedsRDFConverter(meds).convert(
        sink=NTriplesSink(tmp_path / "out", gzip_mode=False), cfg=Config(show_progress=False)
    )
    g = _parse_parts(tmp_path / "out")
    assert len(set(g.subjects(RDF.type, MEDS.Subject))) == 3
    assert len(set(g.subjects(RDF.type, MEDS.Code))) == 3
    lines = [line for p in sorted((tmp_path / "out").glob("part-*")) for line in p.open()]
    assert len(lines) == len(set(lines))

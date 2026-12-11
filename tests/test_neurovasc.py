# tests/test_shacl_validation.py
import os
from pathlib import Path

import pytest
from rdflib import Graph

from meds2rdf.config import Config, MEDSSchema
from meds2rdf.converter import MedsRDFConverter
from meds2rdf.sinks.graph_sink import GraphSink
from meds2rdf.sinks.nt_file_sink import NTriplesSink
from meds2rdf.utils.rdf_utils import run_shacl_validation

# Folder of the NEUROVASC MEDS dataset (the one holding data/ and metadata/)
NEUROVASC_MEDS = os.getenv("NEUROVASC_MEDS")

pytestmark = pytest.mark.skipif(
    not NEUROVASC_MEDS,
    reason="set NEUROVASC_MEDS to the NEUROVASC MEDS dataset folder to run this test",
)


def test_neurovasc_conversion(tmp_path):
    """
    Tests that the output RDF graph from MedsRDFConverter conforms to the MEDS SHACL shapes.
    """

    # meds-ontology v1.0.2 shacl/meds-shapes.ttl, kept in tests/data so the tests run offline
    SHACL_SHAPES = Path(__file__).parent / "data" / "meds-shapes-1.0.2.ttl"

    engine = MedsRDFConverter(NEUROVASC_MEDS)

    data_graph = Graph()
    cfg = Config(schemas={MEDSSchema.DATASET_METADATA, MEDSSchema.CODES, MEDSSchema.SPLITS})

    engine.convert(
        sink=GraphSink(data_graph),
        cfg=cfg,
    )

    if data_graph is not None:
        run_shacl_validation(data_graph, SHACL_SHAPES)

    engine.convert(sink=NTriplesSink(tmp_path, gzip_mode=True), cfg=cfg)

    assert tmp_path.glob("*.nt.gz").__next__()

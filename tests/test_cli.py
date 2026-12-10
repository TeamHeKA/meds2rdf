import gzip
import subprocess
import sys

import polars as pl
import pytest
from rdflib import RDF, Graph

from meds2rdf.cli import main
from meds2rdf.namespace import MEDS


def _write_meds(root, labels=True):
    (root / "data").mkdir(parents=True)
    (root / "metadata").mkdir()
    pl.DataFrame({"subject_id": [1, 2], "code": ["LAB//A", "LAB//B"]}).write_parquet(
        root / "data" / "0.parquet"
    )
    pl.DataFrame({"code": ["LAB//A"], "description": ["a"]}).write_parquet(
        root / "metadata" / "codes.parquet"
    )
    pl.DataFrame({"subject_id": [1, 2], "split": ["train", "held_out"]}).write_parquet(
        root / "metadata" / "subject_splits.parquet"
    )
    if labels:
        (root / "labels" / "task").mkdir(parents=True)
        pl.DataFrame({"subject_id": [1], "boolean_value": [True]}).write_parquet(
            root / "labels" / "task" / "0.parquet"
        )


def _graph(out):
    g = Graph()
    for part in sorted(out.glob("part-*.nt*")):
        opener = gzip.open if part.suffix == ".gz" else open
        g.parse(data=opener(part, "rt").read(), format="nt")
    return g


def test_cli_exports_every_part_found(tmp_path):
    _write_meds(tmp_path / "meds", labels=False)  # no labels folder, no dataset.json
    assert main([str(tmp_path / "meds"), "-o", str(tmp_path / "out"), "-q", "-m", "full"]) == 0
    g = _graph(tmp_path / "out")
    assert len(set(g.subjects(RDF.type, MEDS.Event))) == 2
    assert len(set(g.subjects(RDF.type, MEDS.SubjectSplit))) == 3
    assert (None, MEDS.codeDescription, None) in g
    assert (None, MEDS.hasLabA, None) in g


def test_cli_schema_selection_and_plain_nt(tmp_path):
    _write_meds(tmp_path / "meds")
    args = [str(tmp_path / "meds"), "-o", str(tmp_path / "out"), "-q", "--no-gzip"]
    assert main([*args, "--schemas", "labels"]) == 0
    g = _graph(tmp_path / "out")
    assert {p.suffix for p in (tmp_path / "out").iterdir()} == {".nt"}
    assert (None, RDF.type, MEDS.LabelSample) in g
    assert (None, RDF.type, MEDS.SubjectSplit) not in g


def test_cli_reports_missing_requested_part(tmp_path, capsys):
    _write_meds(tmp_path / "meds")
    code = main([str(tmp_path / "meds"), "-o", str(tmp_path / "out"), "-q", "-s", "metadata"])
    assert code == 1
    assert "dataset.json" in capsys.readouterr().err


def test_cli_rejects_a_folder_without_data(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main([str(tmp_path), "-o", str(tmp_path / "out")])
    assert exc.value.code == 2


def test_python_dash_m_entry_point():
    result = subprocess.run(
        [sys.executable, "-m", "meds2rdf", "--help"], capture_output=True, text=True, check=True
    )
    assert "MEDS_ROOT" in result.stdout


def test_cli_quiet_hides_progress_bars(tmp_path):
    _write_meds(tmp_path / "meds")
    args = [sys.executable, "-m", "meds2rdf", str(tmp_path / "meds"), "-o"]
    quiet = subprocess.run([*args, str(tmp_path / "q"), "-q"], capture_output=True, text=True)
    loud = subprocess.run([*args, str(tmp_path / "l")], capture_output=True, text=True)
    assert quiet.returncode == loud.returncode == 0
    assert quiet.stderr == ""
    assert "Processing Event" in loud.stderr


def test_cli_base_iri(tmp_path, capsys):
    _write_meds(tmp_path / "meds")
    out = tmp_path / "out"
    assert main([str(tmp_path / "meds"), "-o", str(out), "-q", "--base-iri", "urn:h:meds"]) == 0
    events = set(_graph(out).subjects(RDF.type, MEDS.Event))
    assert events and all(e.startswith("urn:h:meds:event/") for e in events)
    with pytest.raises(SystemExit) as exit_info:
        main([str(tmp_path / "meds"), "-o", str(out), "--base-iri", "not an iri"])
    assert exit_info.value.code == 2
    assert "--base-iri" in capsys.readouterr().err


def test_tqdm_disable_environment_variable_is_honoured(tmp_path):
    import os

    _write_meds(tmp_path / "meds")
    env = {**os.environ, "TQDM_DISABLE": "1"}
    run = subprocess.run(
        [sys.executable, "-m", "meds2rdf", str(tmp_path / "meds"), "-o", str(tmp_path / "o")],
        capture_output=True,
        text=True,
        env=env,
    )
    assert run.returncode == 0
    assert "Processing" not in run.stderr


def test_cli_gzip_level(tmp_path, capsys):
    _write_meds(tmp_path / "meds")
    args = [str(tmp_path / "meds"), "-o", str(tmp_path / "out"), "-q"]
    assert main([*args, "--gzip-level", "9"]) == 0
    assert (tmp_path / "out" / "part-00000.nt.gz").read_bytes()[8] == 2  # XFL of level 9
    with pytest.raises(SystemExit) as exc:
        main([*args, "--gzip-level", "0"])
    assert exc.value.code == 2


def test_cli_workers(tmp_path):
    _write_meds(tmp_path / "meds")
    pl.DataFrame({"subject_id": [3], "code": ["LAB//C"]}).write_parquet(
        tmp_path / "meds" / "data" / "1.parquet"
    )
    for n in ("1", "2"):
        assert main([str(tmp_path / "meds"), "-o", str(tmp_path / n), "-q", "-j", n]) == 0
    one = {p.name: gzip.open(p).read() for p in (tmp_path / "1").iterdir()}
    two = {p.name: gzip.open(p).read() for p in (tmp_path / "2").iterdir()}
    assert one == two
    with pytest.raises(SystemExit) as exc:
        main([str(tmp_path / "meds"), "-o", str(tmp_path / "x"), "-q", "-j", "0"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("part", "missing", "named"),
    [
        ("labels", "labels", "labels folder"),
        ("codes", "metadata/codes.parquet", "code metadata"),
        ("splits", "metadata/subject_splits.parquet", "subject splits"),
    ],
)
def test_cli_names_a_missing_requested_part(tmp_path, capsys, part, missing, named):
    """A missing labels folder gave a raw '[Errno 2] No such file or directory' message."""
    import shutil

    _write_meds(tmp_path / "meds")
    target = tmp_path / "meds" / missing
    shutil.rmtree(target) if target.is_dir() else target.unlink()
    assert main([str(tmp_path / "meds"), "-o", str(tmp_path / "out"), "-q", "-s", part]) == 1
    err = capsys.readouterr().err
    assert f"MEDS {named} not found" in err and str(target) in err
    assert "Errno" not in err


def test_cli_labels_option(tmp_path):
    from rdflib import RDFS

    _write_meds(tmp_path / "meds", labels=False)
    for split in ("train", "held_out"):
        (tmp_path / "meds" / "labels" / split).mkdir(parents=True)
        pl.DataFrame({"subject_id": [1], "boolean_value": [True]}).write_parquet(
            tmp_path / "meds" / "labels" / split / "0.parquet"
        )
    meds, out = str(tmp_path / "meds"), tmp_path / "out"
    assert main([meds, "-o", str(out), "-q", "-s", "none", "--labels", "los=labels"]) == 0
    assert {str(o) for o in _graph(out).objects(None, RDFS.label)} >= {"los"}
    assert main([meds, "-o", str(out), "-q", "--labels", "labels/train"]) == 0  # named "train"
    assert "train" in {str(o) for o in _graph(out).objects(None, RDFS.label)}
    for bad in (["--labels", "=labels"], ["--labels", "a=labels", "--labels", "a=labels"]):
        with pytest.raises(SystemExit) as exc:
            main([meds, "-o", str(out), "-q", *bad])
        assert exc.value.code == 2

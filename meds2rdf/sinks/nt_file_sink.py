# meds2rdf/sinks/ntriples_sink.py
from __future__ import annotations

import gzip
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import TextIO

from rdflib import Literal, URIRef

from meds2rdf.sinks.base import Triple, TripleSink

# ECHAR escapes required inside an N-Triples STRING_LITERAL_QUOTE
_NT_ESCAPES = str.maketrans({"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r"})


# part files written by this sink, compressed or not
_PART_FILE = re.compile(r"part-\d{5}\.nt(\.gz)?")


def _nt(term) -> str:
    """Serialize an rdflib term as N-Triples.

    rdflib's ``Literal.n3()`` emits Turtle triple-quoted strings for values
    containing newlines, which is not valid N-Triples, so literals are
    escaped here; other terms use ``n3()``.
    """
    if isinstance(term, Literal):
        lex = f'"{str(term).translate(_NT_ESCAPES)}"'
        if term.language:
            return f"{lex}@{term.language}"
        if term.datatype:
            return f"{lex}^^<{term.datatype}>"
        return lex
    return term.n3()


class NTriplesSink(TripleSink):
    """
    Buffered N-Triples (NT) file sink with optional gzip compression.

    that writes into multiple files inside a target directory.

    Files are named:

        part-00000.nt.gz
        part-00001.nt.gz
        part-00002.nt.gz
        ...

    Rotation occurs after `max_triples_per_file`, and at each call of
    `start_new_part`. A part file is created when its first triple is
    written, so no part file is empty. It buffers triples to reduce syscall
    overhead and to increase throughput.

    Parameters
    ----------
     output_dir : Path
        Directory where part files will be created. If `gzip_mode=True`
        the file will be a gzip compressed `.nt.gz` file.
    batch_size:
        Number of triples to buffer before calling `flush`.
    gzip_mode:
        If True, open the destination file using gzip compression.
    compresslevel:
        gzip compression level, from 1 (fastest) to 9 (smallest files). The
        default, 6, is gzip's own default: about three times faster than 9
        for files only slightly larger.

    Notes
    -----
    * The sink uses `node.n3()` to serialize rdflib terms so that Literals,
      base URIs and language/datatype information are preserved.
    * The sink will create parent directories of `path` automatically.
    * Part files of an earlier run in `output_dir` (``part-NNNNN.nt`` and
      ``part-NNNNN.nt.gz``) are deleted when the sink is created, so a re-run
      with less output does not leave stale parts behind. Other files are kept.
    """

    def __init__(
        self,
        output_dir: Path,
        batch_size: int = 200_000,
        gzip_mode: bool = True,
        compresslevel: int = 6,
    ):
        if not 1 <= compresslevel <= 9:
            raise ValueError(f"compresslevel must be between 1 and 9, not {compresslevel}")
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.batch_size = batch_size
        self.max_triples_per_file = 1_000_000
        self.gzip_mode = gzip_mode
        self.compresslevel = compresslevel

        self._buffer: list[Triple] = []
        self._file_index = 0
        self._triples_in_current_file = 0
        self._file: TextIO | None = None

        for stale in self.output_dir.iterdir():
            if stale.is_file() and _PART_FILE.fullmatch(stale.name):
                stale.unlink()

    # --------------------------------------------------
    # File handling
    # --------------------------------------------------

    def _build_filename(self) -> Path:
        suffix = ".nt.gz" if self.gzip_mode else ".nt"
        return self.output_dir / f"part-{self._file_index:05d}{suffix}"

    def _open_new_file(self) -> TextIO:
        self._close_file()

        file_path = self._build_filename()

        file: TextIO
        if self.gzip_mode:
            file = gzip.open(file_path, "wt", encoding="utf-8", compresslevel=self.compresslevel)
        else:
            file = open(file_path, "w", encoding="utf-8")

        self._file = file
        self._triples_in_current_file = 0
        self._file_index += 1
        return file

    def _close_file(self):
        if self._file:
            self._file.close()
            self._file = None

    # --------------------------------------------------
    # Sink API
    # --------------------------------------------------

    def add(self, s: URIRef, p: URIRef, o: URIRef) -> None:
        self._buffer.append((s, p, o))
        if len(self._buffer) >= self.batch_size:
            self.flush()

    def add_many(self, triples: Iterable[Triple]) -> None:
        self._buffer.extend(triples)
        if len(self._buffer) >= self.batch_size:
            self.flush()

    def flush(self) -> None:
        if not self._buffer:
            return

        file = self._file
        for s, p, o in self._buffer:
            # Open lazily, before writing, so no part file is left empty.
            if file is None or self._triples_in_current_file >= self.max_triples_per_file:
                file = self._open_new_file()

            file.write(f"{s.n3()} {p.n3()} {_nt(o)} .\n")
            self._triples_in_current_file += 1

        self._buffer.clear()

    def start_new_part(self) -> None:
        """Write the next triples into a new part file."""
        self.flush()
        self._close_file()

    def adopt_parts(self, parts: list[Path]) -> None:
        """Move part files written elsewhere into the output folder, in order.

        They become the next parts, after the triples written so far, and the
        triples written next go to a new part. The files must be on the same
        file system as the output folder.
        """
        self.start_new_part()
        for part in parts:
            os.replace(part, self._build_filename())
            self._file_index += 1

    def close(self) -> None:
        self.flush()
        self._close_file()

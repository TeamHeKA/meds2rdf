import hashlib
import math
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from rdflib import PROV, RDF, Graph, Literal, Namespace, URIRef
from rdflib.namespace import XSD

from ..namespace import MEDS, MEDS_INSTANCES, PREFIX_MAP_BIOPORTAL


def run_shacl_validation(graph: Graph, shacl_file: str | Path):
    """Validate `graph` against SHACL shapes; raise ValueError if it does not conform.

    Needs pyshacl, an optional dependency: pip install "meds2rdf[shacl]".
    """
    try:
        from pyshacl import validate
    except ImportError as err:
        raise ImportError(
            'SHACL validation needs pyshacl: install it with pip install "meds2rdf[shacl]"'
        ) from err

    conforms, results_graph, results_text = validate(
        data_graph=graph,
        shacl_graph=str(shacl_file),
        # inference='rdfs',
        abort_on_first=False,
        debug=False,
    )

    if not conforms:
        raise ValueError(f"SHACL validation failed. {results_text}\n{results_graph}")

    return conforms


def double_literal(value) -> Literal:
    """xsd:double literal; NaN and infinities use the XSD lexical forms (NaN, INF, -INF)."""
    value = float(value)
    if math.isnan(value):
        return Literal("NaN", datatype=XSD.double)
    if math.isinf(value):
        return Literal("INF" if value > 0 else "-INF", datatype=XSD.double)
    return Literal(value, datatype=XSD.double)


def to_literal(value, dtype):
    if isinstance(value, datetime):
        return Literal(value.isoformat(), datatype=XSD.dateTime)
    return Literal(str(value), datatype=dtype)


NT_IRI_REGEX = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:[^\s<>\"{}|^`\\]+$")

# characters that may not appear in an N-Triples IRIREF (percent-encoded when found)
IRI_UNSAFE = re.compile(r'[\x00-\x20<>"{}|^`\\]')


def _encode_iri_chars(s: str) -> str:
    """Percent-encode only the characters that are illegal in an IRI."""
    return IRI_UNSAFE.sub(lambda m: "".join(f"%{b:02X}" for b in m.group().encode("utf-8")), s)


# characters not allowed in an IRI fragment, plus '%' so that no false escape appears
_FRAGMENT_UNSAFE = re.compile(r'[\x00-\x20<>"{}|^`\\#%\[\]]')

# word separators of a code when it becomes a predicate name
_PREDICATE_SEPARATORS = re.compile(r"[\s_]+|//")


def code_predicate_name(code_str: str) -> str:
    """Local name of the subject -> event predicate of a code (PARTIAL/FULL modes).

    The words between separators (``//``, ``_``, whitespace) are joined in camel
    case: ``ENTRY_MODE//6`` gives ``hasEntryMode6``. Camel case loses the letter
    case of a word, so when the code has lower-case letters (``LAB//Glucose``) an
    8-hex suffix from its SHA-1 is added (``hasLabGlucose_1a2b3c4d``); codes that
    differ only in case (``LAB//GLUCOSE``) never share a predicate. Characters not
    allowed in an IRI fragment (``#``, ``%``, ``<``, ...) are percent-encoded.
    Codes that differ only in their separators (``A_B``, ``A B``, ``A//B``) share
    a predicate.
    """
    words = [w for w in _PREDICATE_SEPARATORS.split(code_str) if w]
    name = "has" + "".join(w.capitalize() for w in words)
    if any(c.islower() for c in code_str):
        name += "_" + hashlib.sha1(code_str.encode("utf-8")).hexdigest()[:8]
    return _FRAGMENT_UNSAFE.sub(
        lambda m: "".join(f"%{b:02X}" for b in m.group().encode("utf-8")), name
    )


def is_valid_nt_iri(iri: str) -> bool:
    return bool(NT_IRI_REGEX.match(iri))


def encode_code(code_str: str) -> str:
    """Injective, IRI-safe local name for a MEDS code.

    The MEDS separator ``//`` becomes ``/``; every other character outside the
    URI unreserved set (``A-Z a-z 0-9 - . _ ~``), including a single ``/``, is
    percent-encoded as UTF-8. Distinct codes therefore always get distinct
    names (``LAB//Hämoglobin`` and ``LAB//Hömoglobin``, or ``A B`` and ``A_B``).
    """
    return "/".join(quote(part, safe="-._~") for part in code_str.split("//"))


def generate_code_uri(code_str: str, external=False, base: Namespace = MEDS_INSTANCES):
    if external:
        return curie_to_uri(code_str, base=base)

    return URIRef(base[f"code/{encode_code(code_str)}"])


def generate_code(
    code_str: str,
    dataset_uri: URIRef | None = None,
    external=False,
    base: Namespace = MEDS_INSTANCES,
) -> tuple[URIRef, list]:
    triples = []
    code_uri = generate_code_uri(code_str, external, base=base)
    triples.append((code_uri, RDF.type, MEDS.Code))
    triples.append((code_uri, MEDS.codeString, Literal(str(code_str), datatype=XSD.string)))
    if dataset_uri:
        triples.append((code_uri, PROV.wasDerivedFrom, dataset_uri))
    return (code_uri, triples)


def to_subject_node(subject_id: str, base: Namespace = MEDS_INSTANCES) -> URIRef:
    if (subject_uri := URIRef(base[f"subject/{subject_id}"])) is None:
        raise ValueError(f"Cannot create subject uri with id: ${subject_id}")
    return subject_uri


def curie_to_uri(
    curie: str,
    prefix_map: Mapping[str, str] = PREFIX_MAP_BIOPORTAL,
    base: Namespace = MEDS_INSTANCES,
) -> URIRef:
    """
    Convert a CURIE (e.g. 'LOINC:2347-3'), a prefix-path (e.g. 'LOINC/2347-3')
    or a MEDS-style code (e.g. 'LOINC//2347-3') to a full URI.

    If the prefix is not found, the input is assumed to already
    be a full URI and is returned as-is.
    """
    for sep in ("//", ":", "/"):
        if sep in curie:
            prefix, local = curie.split(sep, 1)
            prefix = prefix.upper()
            if prefix in prefix_map:
                # percent-encode characters not allowed in an IRI (spaces, <>, "...)
                return URIRef(f"{prefix_map[prefix].rstrip('/')}/{_encode_iri_chars(local)}")

    if is_valid_nt_iri(curie):
        return URIRef(curie)

    return URIRef(base[f"code/{encode_code(curie)}"])


def sanitize_text(s: str, mode: str = "escape_newlines") -> str:
    """
    Sanitize a text string for safe N-Triples serialization.

    mode:
      - "escape_newlines":   replace actual newline chars with two-char '\\n' sequences
      - "unicode_escape":    use python unicode-escape for control chars
                             (not recommended for display)
    """
    if s is None:
        raise RuntimeError("Text to sanitize can not be None")

    if mode == "escape_newlines":
        # Preserve backslashes correctly: first escape existing backslashes,
        # then convert newlines into literal backslash + 'n' sequences.
        # This makes the literal contain the two characters '\' and 'n'.
        # Note: serializers may further escape backslashes when producing N-Triples,
        # but the result will remain one physical line.
        s2 = " ".join(
            s.replace("\\", "\\\\")
            .replace("\r\n", "\n")
            .replace("\t", "\n")
            .replace("\r", "\n")
            .replace('"', "")
            .split()
        )

        unsafe_chars = r'[<>"{}|\\^`\[\]]'

        s2 = re.sub(unsafe_chars, "_", s2)
        # s2 = re.sub(r"\s+", "_", s2)
        s2 = re.sub(r"_+", "_", s2)
        return s2.strip("_")

    if mode == "unicode_escape":
        # This returns an ASCII str where control chars become \n, \t, \uXXXX etc.
        return s.encode("unicode_escape").decode("ascii")

    raise ValueError("unknown sanitize mode: " + repr(mode))


def to_camel_case(s: str) -> str:
    parts = s.replace(" ", "_").split("_")
    return parts[0].lower() + "".join(word.capitalize() for word in parts[1:])

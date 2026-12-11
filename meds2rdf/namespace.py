from rdflib import Namespace, URIRef

MEDS = Namespace("https://teamheka.github.io/meds-ontology#")
# default namespace of instance IRIs; Config.base_iri sets another one
MEDS_INSTANCES = Namespace("https://teamheka.github.io/meds-data/")
# version of the MEDS ontology that the generated triples follow
MEDS_ONTOLOGY_VERSION = URIRef("https://teamheka.github.io/meds-ontology/1.0.2")

PREFIX_MAP_BIOPORTAL = {
    "ATC": "http://purl.bioontology.org/ontology/ATC",
    "ICD10PCS": "http://purl.bioontology.org/ontology/ICD10PCS",
    "ICD10CM": "http://purl.bioontology.org/ontology/ICD10CM",
    "LOINC": "http://purl.bioontology.org/ontology/LNC",
    "RXNORM": "http://purl.bioontology.org/ontology/RXNORM",
    "ICD9CM": "http://purl.bioontology.org/ontology/ICD9CM",
    "SNOMED": "http://purl.bioontology.org/ontology/SNOMED",
}

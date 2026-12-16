"""Carstat is domain-agnostic: core holds no domain knowledge, and new data types are plugins."""

import re
from pathlib import Path

import pytest

from carstat.normalize import normalize, registry

ROOT = Path(__file__).resolve().parents[1] / "carstat"
PLUGIN_DIR = ROOT / "normalize" / "schemas"  # the only place domain schemas live
DOMAIN_WORDS = re.compile(
    r"\b(vin|vehicle|odometer|mileage|bmw|iaai|copart|camry|auction|real[_ ]estate|bedrooms|sku)\b", re.I
)


def test_core_has_no_domain_knowledge():
    offenders = []
    for f in ROOT.rglob("*.py"):
        if PLUGIN_DIR in f.parents:
            continue
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if DOMAIN_WORDS.search(line):
                offenders.append(f"{f.relative_to(ROOT)}:{n}: {line.strip()}")
    assert not offenders, "domain terms in core:\n" + "\n".join(offenders)


def test_storage_tables_are_schema_agnostic():
    from carstat.storage.models import Base

    cols = {c.name for t in Base.metadata.tables.values() for c in t.columns}
    assert not cols & {"vin", "make", "model", "year", "mileage", "lot", "sku", "price"}


def test_unknown_data_defaults_to_generic():
    rows = normalize([{"name": "Concert", "when": "2027-01-05", "venue": "Arena"}], source="tickets.example")
    assert rows[0].schema == "generic" and rows[0].valid
    assert rows[0].data["title"] == "Concert" and rows[0].data["attributes"] == {"when": "2027-01-05", "venue": "Arena"}


def test_new_data_type_as_plugin_without_core_changes(monkeypatch):
    monkeypatch.setenv("CARSTAT_PLUGINS", "tests.plugins.job_posting")
    monkeypatch.setattr(registry, "_loaded", False)
    assert "job_posting" in registry.schema_names()

    # via its site mapping
    rows = normalize(
        [{"role": "Data Engineer", "org": "Acme", "link": "https://jobs.example/1", "comp": "90k"}],
        source="jobs.example",
    )
    r = rows[0]
    assert r.schema == "job_posting" and r.valid
    assert r.data == {"title": "Data Engineer", "url": "https://jobs.example/1", "employer": "Acme", "salary": "90k"}

    # via JSON-LD @type on any site
    page = {"json_ld": [{"@type": "JobPosting", "title": "Chef", "hiringOrganization": "Bistro"}], "title": "x"}
    assert normalize(page, source="other.example")[0].data["employer"] == "Bistro"

    # via its declared field names
    assert normalize([{"jobTitle": "Nurse", "salary": "50k"}], source="z.example")[0].schema == "job_posting"


@pytest.mark.parametrize("schema", ["product", "real_estate", "generic"])
def test_non_vehicle_schemas_normalize(schema):
    row = {"title": "Thing", "url": "https://a.example/t/1", "price": "€1.200,50", "sku": "S1", "bedrooms": "3"}
    r = normalize([row], source="a.example", schema_hint=schema)[0]
    assert r.valid and r.schema == schema and r.data["price"] == "1200.50" and r.data["currency"] == "EUR"

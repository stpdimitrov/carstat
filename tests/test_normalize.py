from decimal import Decimal

import pytest

from carstat.normalize import normalize, schema_names
from carstat.normalize.parse import parse_currency, parse_date, parse_number
from carstat.normalize.pipeline import detect_schema, extract_rows

IAAI_ROWS = {
    "columns": ["title", "url", "details"],
    "rows": [
        [
            "2027 BMW 550 XE",
            "https://www.iaai.com/VehicleDetail/46810409~US",
            "Stock #: 46310210 | Front End | 3,528 mi | VIN WBA13FK05VC****** | San Diego (CA) | ACV $86,067 USD",
        ],
        [
            "2012 BMW 550 XI",
            "https://www.iaai.com/VehicleDetail/46000001~CA",
            "Saskatchewan | Water/Flood | 227,437 km | Parts only",
        ],
    ],
}


@pytest.mark.parametrize(
    ("raw", "num"),
    [
        ("1,234.50", "1234.50"),
        ("1.234,50", "1234.50"),
        ("86,067", "86067"),
        ("€19.99", "19.99"),
        ("1 234", "1234"),
        ("12,5", "12.5"),
        (19, "19"),
        (None, None),
        ("n/a", None),
    ],
)
def test_parse_number(raw, num):
    assert parse_number(raw) == (Decimal(num) if num else None)


def test_parse_currency_and_date():
    assert parse_currency("$86,067 USD") == "USD"
    assert parse_currency("€19.99") == "EUR"
    assert parse_currency("12 лв") == "BGN"
    assert parse_date("2026-12-16").year == 2026
    assert parse_date("16.12.2026").month == 12
    assert parse_date(1765843200000).year == 2025


def test_registry_has_builtins():
    assert {"generic", "vehicle", "product", "real_estate"} <= set(schema_names())


def test_iaai_catalog_rows_to_vehicle():
    rows = normalize(IAAI_ROWS, source="iaai")
    assert [r.valid for r in rows] == [True, True]
    a, b = (r.data for r in rows)
    assert rows[0].schema == "vehicle"
    assert a["year"] == 2027 and a["make"] == "BMW" and a["model"] == "550 XE"
    assert a["vin_masked"] == "WBA13FK05VC******" and "vin" not in a
    assert a["mileage"] == "3528" and a["mileage_unit"] == "mi"
    assert a["source_lot_id"] == "46310210"
    assert b["mileage_unit"] == "km" and b["source_lot_id"] == "46000001"  # from URL
    assert rows[0].dedupe_key == "v:WBA13FK05VC******:iaai:46310210"
    assert a["attributes"]["acv"] == "$86,067 USD" and "price" not in a


def test_invalid_row_kept_with_errors():
    rows = normalize(
        [{"title": "x", "vin": "NOTAVIN", "url": "https://a.com/1"}], source="a.com", schema_hint="vehicle"
    )
    assert len(rows) == 1 and not rows[0].valid
    assert rows[0].errors[0]["loc"] == "vin"
    assert rows[0].data["vin"] == "NOTAVIN"  # nothing dropped


def test_full_vin_extracted_from_text():
    rows = normalize(
        [{"title": "2019 Toyota Camry SE", "details": "VIN: 4T1B11HK5KU123456"}], source="x", schema_hint="vehicle"
    )
    assert rows[0].data["vin"] == "4T1B11HK5KU123456"
    assert rows[0].dedupe_key == "v:4T1B11HK5KU123456:x:"


def test_jsonld_product_detected_and_priced(fixture_html):
    data = {
        "title": "Blue Widget",
        "json_ld": [
            {
                "@type": "Product",
                "name": "Blue Widget",
                "sku": "BW-1",
                "brand": {"@type": "Brand", "name": "Acme"},
                "offers": {"@type": "Offer", "price": "19.99", "priceCurrency": "EUR"},
            }
        ],
    }
    rows = normalize(data, source="shop.example", source_url="https://shop.example/w/blue")
    r = rows[0]
    assert r.schema == "product" and r.valid
    assert r.data["price"] == "19.99" and r.data["currency"] == "EUR" and r.data["brand"] == "Acme"
    assert r.dedupe_key == "sku:shop.example:BW-1"
    assert r.data["url"] == "https://shop.example/w/blue"


def test_selector_fields_zip_into_rows_and_unknown_go_to_attributes():
    data = {"title": "Books", "fields": {"title": ["A", "B"], "price": ["£51.77", "£53.74"], "stars": ["3", "1"]}}
    rows = normalize(data, source="books.toscrape.com")
    assert [r.data["title"] for r in rows] == ["A", "B"]
    assert rows[0].schema == "generic"
    assert rows[0].data["currency"] == "GBP" and rows[1].data["price"] == "53.74"
    assert rows[0].data["attributes"] == {"stars": "3"}
    assert rows[0].dedupe_key != rows[1].dedupe_key


def test_page_fallback_generic_row():
    rows = normalize({"title": "Hello", "json_ld": [], "links": 3}, source="a.com", source_url="https://a.com/x")
    assert rows[0].data["title"] == "Hello" and rows[0].data["url"] == "https://a.com/x"
    assert rows[0].dedupe_key.startswith("u:")


def test_detect_schema_by_keys():
    assert detect_schema([{"Odometer": "1"}]) == "vehicle"
    assert detect_schema([{"bedrooms": 2}]) == "real_estate"
    assert detect_schema([{"title": "x"}]) == "generic"
    assert detect_schema([{"title": "x"}], "product") == "product"


def test_extract_rows_api_shapes():
    assert extract_rows([{"a": 1}])[0] == [{"a": 1}]
    assert extract_rows({"columns": ["a"], "rows": [[1], [2]]})[0] == [{"a": 1}, {"a": 2}]
    assert extract_rows({"x": 1})[0] == [{"x": 1}]

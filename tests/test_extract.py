from scrapling.parser import Selector

from carstat.extract.html import extract_page


def test_extract_generic_and_selectors(fixture_html, tmp_path):
    page = Selector(
        fixture_html("static_product.html"),
        url="https://shop.example/widgets/blue",
        adaptive=True,
        storage_args={"storage_file": str(tmp_path / "a.db"), "url": "https://shop.example"},
    )
    data, hits = extract_page(page, {"price": ".price::text", "lot": ".lot a::text"})
    assert data["title"] == "Blue Widget | Example Shop"
    assert data["canonical"] == "https://shop.example/widgets/blue"
    assert data["json_ld"][0]["sku"] == "BW-1"
    assert data["fields"]["price"] == ["€19.99"]
    assert data["fields"]["lot"] == ["Lot 1", "Lot 2"]
    assert hits == 3


def test_adaptive_relocates_after_layout_change(fixture_html, tmp_path):
    store = {"storage_file": str(tmp_path / "a.db"), "url": "https://shop.example"}
    page = Selector(fixture_html("static_product.html"), url="https://shop.example/", adaptive=True, storage_args=store)
    extract_page(page, {"price": ".price"})  # first run saves the element fingerprint
    changed = fixture_html("static_product.html").replace(b'class="price"', b'class="amount-v2"')
    page2 = Selector(changed, url="https://shop.example/", adaptive=True, storage_args=store)
    data, _ = extract_page(page2, {"price": ".price"})
    assert data["fields"]["price"] == ["€19.99"]

from typing import ClassVar

from carstat.normalize.registry import BaseRecord, register


@register
class Product(BaseRecord):
    name = "product"
    jsonld_types = ("Product", "IndividualProduct", "ProductModel")
    detect_keys = ("sku", "gtin", "gtin13", "asin", "mpn")
    aliases: ClassVar[dict[str, tuple[str, ...]]] = BaseRecord.aliases | {
        "sku": ("sku", "productid", "itemid", "asin", "gtin", "gtin13", "mpn"),
        "brand": ("brand", "manufacturer"),
        "availability": ("availability", "stock", "instock"),
    }

    sku: str | None = None
    brand: str | None = None
    availability: str | None = None

    def dedupe_key(self, source: str | None) -> str:
        if self.sku:
            return f"sku:{source or ''}:{self.sku}"
        return super().dedupe_key(source)

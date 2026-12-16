from decimal import Decimal
from typing import ClassVar

from carstat.normalize.registry import BaseRecord, register


@register
class RealEstate(BaseRecord):
    name = "real_estate"
    jsonld_types = ("RealEstateListing", "Residence", "Apartment", "House", "SingleFamilyResidence", "Accommodation")
    detect_keys = ("bedrooms", "bathrooms", "sqm", "floorsize", "listingid")
    aliases: ClassVar[dict[str, tuple[str, ...]]] = BaseRecord.aliases | {
        "listing_id": ("listingid", "propertyid", "ref", "reference", "id"),
        "address": ("address", "location", "streetaddress"),
        "bedrooms": ("bedrooms", "beds", "rooms", "numberofrooms"),
        "bathrooms": ("bathrooms", "baths"),
        "area_m2": ("area", "aream2", "size", "floorsize", "sqm"),
    }

    listing_id: str | None = None
    address: str | None = None
    bedrooms: Decimal | None = None
    bathrooms: Decimal | None = None
    area_m2: Decimal | None = None

    def dedupe_key(self, source: str | None) -> str:
        if self.listing_id:
            return f"lid:{source or ''}:{self.listing_id}"
        return super().dedupe_key(source)

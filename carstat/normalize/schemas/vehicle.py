"""Vehicle plugin: schema + its site mappings. All vehicle-specific knowledge lives in this one module."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, ClassVar

from pydantic import field_validator

from carstat.normalize.parse import parse_number
from carstat.normalize.registry import BaseRecord, register

# ISO 3779: 17 chars, no I/O/Q
VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
# Partially masked VIN as auction sites publish it: WBA13FK05VC******
VIN_MASKED_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{9,16}\*{1,8}(?![A-Z0-9*])")
_TITLE_RE = re.compile(r"^\s*((?:19|20)\d{2})\s+([A-Za-z][\w-]*(?:\s+Benz)?)\s+(.+?)\s*$")
_MILEAGE_RE = re.compile(r"([\d][\d,.\s]*)\s*(mi|miles|km|kms)\b", re.I)
_LOT_RE = re.compile(r"\b(?:stock|lot|item)\s*(?:#|no\.?|number)?\s*:?\s*([A-Z0-9-]{4,})", re.I)
_MONEY_PAIR_RE = re.compile(r"(?:^|[|;\n]\s*|\s)([A-Za-z][A-Za-z ]{1,24}?):?\s*([$€£]\s?[\d,.]+\s*(?:[A-Z]{3})?)")


@register
class Vehicle(BaseRecord):
    name = "vehicle"
    jsonld_types = ("Vehicle", "Car", "Motorcycle", "MotorizedBicycle", "BusOrCoach")
    detect_keys = ("vin", "odometer", "mileage", "mileagefromodometer", "modelyear")
    detect_text = re.compile(rf"{VIN_RE.pattern}|{VIN_MASKED_RE.pattern}|(?i:{_MILEAGE_RE.pattern})")
    aliases: ClassVar[dict[str, tuple[str, ...]]] = BaseRecord.aliases | {
        "vin": ("vin", "vehicleidentificationnumber", "chassis"),
        "year": ("year", "modelyear", "vehiclemodeldate", "productiondate"),
        "make": ("make", "brand", "manufacturer"),
        "model": ("model",),
        "mileage": ("mileage", "odometer", "miles", "km", "mileagefromodometer"),
        "mileage_unit": ("mileageunit", "odometerunit"),
        "source_lot_id": ("lot", "lotid", "lotnumber", "stock", "stocknumber", "stockno", "itemid", "id"),
        "damage": ("damage", "primarydamage", "losstype"),
        "date": ("date", "saledate", "auctiondate", "enddate"),
        "location": ("location", "branch", "yard", "city"),
    }

    vin: str | None = None
    vin_masked: str | None = None
    year: int | None = None
    make: str | None = None
    model: str | None = None
    mileage: Decimal | None = None
    mileage_unit: str | None = None
    source_lot_id: str | None = None
    damage: str | None = None
    location: str | None = None

    @field_validator("vin", mode="before")
    @classmethod
    def _vin(cls, v: Any) -> Any:
        if v is None:
            return None
        s = str(v).strip().upper()
        if not VIN_RE.fullmatch(s):
            raise ValueError(f"invalid VIN {s!r} (17 chars, no I/O/Q)")
        return s

    @field_validator("year", mode="before")
    @classmethod
    def _year(cls, v: Any) -> Any:
        if v is None or isinstance(v, int):
            return v
        m = re.search(r"(19|20)\d{2}", str(v))
        return int(m.group(0)) if m else None

    @field_validator("year")
    @classmethod
    def _year_range(cls, v: int | None) -> int | None:
        if v is not None and not 1886 <= v <= 2100:
            raise ValueError(f"year out of range: {v}")
        return v

    @field_validator("mileage", mode="before")
    @classmethod
    def _mileage(cls, v: Any) -> Any:
        if isinstance(v, dict):  # schema.org QuantitativeValue
            v = v.get("value")
        return parse_number(v) if isinstance(v, str) else v

    @field_validator("source_lot_id", mode="before")
    @classmethod
    def _lot(cls, v: Any) -> Any:
        return str(v) if v is not None else None

    @classmethod
    def enrich(cls, data: dict[str, Any]) -> dict[str, Any]:
        v = data.get("vin")
        if isinstance(v, str) and "*" in v:
            data["vin_masked"] = data.pop("vin").strip().upper()
        text = " | ".join(str(v) for v in [data.get("title"), data.get("description")] if v)
        if data.get("title") and not (data.get("year") and data.get("make")):
            m = _TITLE_RE.match(str(data["title"]))
            if m:
                data.setdefault("year", m.group(1))
                data.setdefault("make", m.group(2))
                data.setdefault("model", m.group(3))
        if not data.get("vin"):
            m = VIN_RE.search(text.upper())
            if m:
                data["vin"] = m.group(0)
            elif mm := VIN_MASKED_RE.search(text.upper()):
                data.setdefault("vin_masked", mm.group(0))
        if not data.get("mileage"):
            m = _MILEAGE_RE.search(text)
            if m:
                data["mileage"] = m.group(1)
                data.setdefault("mileage_unit", "km" if m.group(2).lower().startswith("km") else "mi")
        if not data.get("source_lot_id"):
            m = _LOT_RE.search(text)
            if m:
                data["source_lot_id"] = m.group(1)
        # "Label: $86,067 USD" in free text: a money figure that isn't the asking price (an estimate, a bid)
        # is kept as an attribute under its own label
        for m in _MONEY_PAIR_RE.finditer(str(data.get("description") or "")):
            key = re.sub(r"\W+", "_", m.group(1).strip().lower()).strip("_")
            if key and key not in ("price", "preis", "цена", "prix", "precio", "prezzo", "cena"):
                data.setdefault("attributes", {}).setdefault(key, m.group(2).strip())
        if not data.get("source_lot_id") and data.get("url"):
            # .../VehicleDetail/46810409~US, .../lot/12345 -> trailing numeric id
            m = re.search(r"/(\d{5,})(?:[~/?#]|$)", str(data["url"]))
            if m:
                data["source_lot_id"] = m.group(1)
        return data

    def dedupe_key(self, source: str | None) -> str:
        # VIN + source lot: the same car re-listed in a new auction is a new record; same lot re-seen is not.
        vin = self.vin or self.vin_masked
        if vin or self.source_lot_id:
            return f"v:{vin or ''}:{source or ''}:{self.source_lot_id or ''}"
        return super().dedupe_key(source)

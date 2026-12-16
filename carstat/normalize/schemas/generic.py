from carstat.normalize.registry import BaseRecord, register


@register
class Generic(BaseRecord):
    """Fallback for any site: title, url, price, currency, date, attributes."""

    name = "generic"

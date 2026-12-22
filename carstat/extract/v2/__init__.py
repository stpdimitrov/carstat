"""Extraction engine v2: generate candidate lists from every source, keep the one that passes validation.

Order (cheapest and most deterministic first):
  1. recipes this site taught us before (CSS, learned once by Claude, run without it)
  2. structured data the page carries: JSON-LD, JSON scripts (__NEXT_DATA__ ...), inline state
     (window.__INITIAL_STATE__ = {...}), Next.js flight data (self.__next_f.push)
  3. the v1 repeated-card groups, as candidates only (validated like any other)
  4. Claude reads a compacted page: typed listings + a CSS recipe, kept on the site profile when the recipe
     reproduces what Claude read

Design note: docs/extraction-v2.md. Turned on with CARSTAT_EXTRACT_ENGINE=v2.
"""

from carstat.extract.v2.engine import extract, extract_sync

__all__ = ["extract", "extract_sync"]

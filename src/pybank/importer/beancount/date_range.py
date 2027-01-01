"""A beangulp hook that drops the rows outside an importer's date range.

Two sources can cover the same rows, such as after a move to another broker.
A date range on one of them keeps each row from booking twice.
"""

import datetime
import logging
import os
from collections.abc import Mapping
from typing import NamedTuple

import beangulp
from beancount.core import data

from .hooks import Group

_DAY = datetime.timedelta(days=1)

logger = logging.getLogger(__name__)


class DateRange(NamedTuple):
    """The first and last day to import, both included."""

    first: datetime.date = datetime.date.min
    last: datetime.date = datetime.date.max


def book(
    ranges: Mapping[beangulp.Importer, DateRange],
    extracted: list[Group],
    existing: data.Entries,
) -> list[Group]:
    """Drops each entry outside the range of its importer.

    Logs how many entries it dropped.
    An importer that `ranges` leaves out keeps all its entries.
    """
    result = []
    for filepath, entries, account, importer in extracted:
        first, last = ranges.get(importer, DateRange())
        kept = [entry for entry in entries if first <= _day(entry) <= last]
        if len(kept) < len(entries):
            logger.info(
                "Dropped %d of %d entries outside the date range in %s.",
                len(entries) - len(kept),
                len(entries),
                os.path.basename(filepath),
            )
        result.append((filepath, kept, account, importer))
    return result


def _day(entry: data.Directive) -> datetime.date:
    # A balance holds at the start of its day. It closes the day before.
    return entry.date - _DAY if isinstance(entry, data.Balance) else entry.date

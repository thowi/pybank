import datetime
import logging

import pytest
from beancount.core import amount, data, flags

from pybank.importer.beancount import date_range, dkb

ACCOUNT = "Assets:Bank:Checking"
FIRST = datetime.date(2020, 1, 10)
LAST = datetime.date(2020, 1, 20)


def _importer():
    return dkb.CheckingImporter({"0000": ACCOUNT}, "EUR")


def _transaction(day):
    return data.Transaction(
        {}, day, flags.FLAG_OKAY, None, "Row", data.EMPTY_SET, data.EMPTY_SET, []
    )


def _balance(day):
    return data.Balance({}, day, ACCOUNT, amount.Amount(data.Decimal(1), "EUR"), None, None)


def _kept(entry):
    importer = _importer()
    ranges = {importer: date_range.DateRange(FIRST, LAST)}
    ((_, entries, _, _),) = date_range.book(ranges, [("a.csv", [entry], ACCOUNT, importer)], [])
    return entries == [entry]


@pytest.mark.parametrize(("day", "kept"), [(9, False), (10, True), (20, True), (21, False)])
def test_both_days_of_the_range_are_included(day, kept):
    assert _kept(_transaction(datetime.date(2020, 1, day))) is kept


@pytest.mark.parametrize(("day", "kept"), [(10, False), (11, True), (21, True), (22, False)])
def test_a_balance_belongs_to_the_day_it_closes(day, kept):
    assert _kept(_balance(datetime.date(2020, 1, day))) is kept


def test_an_importer_without_a_range_keeps_its_entries():
    group = ("a.csv", [_transaction(datetime.date(1999, 1, 1))], ACCOUNT, _importer())

    assert date_range.book({}, [group], []) == [group]


def test_the_dropped_rows_are_counted(caplog):
    importer = _importer()
    ranges = {importer: date_range.DateRange(last=LAST)}
    entries = [_transaction(LAST), _transaction(datetime.date(2020, 2, 1))]

    with caplog.at_level(logging.INFO):
        date_range.book(ranges, [("/some/a.csv", entries, ACCOUNT, importer)], [])

    assert "Dropped 1 of 2 entries outside the date range in a.csv" in caplog.text

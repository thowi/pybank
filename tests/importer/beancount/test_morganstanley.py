import datetime
import decimal
import logging

import pytest
from beancount import loader
from beancount.core import data, flags
from beancount.parser import printer
from beangulp import exceptions, extract

from pybank import stock_history
from pybank.importer.beancount import (
    CATEGORY_SOURCE_STATEMENT,
    META_BANK_TYPE,
    UNCATEGORIZED,
    identity,
    morganstanley,
    qif,
)

D = decimal.Decimal
CASH = "Assets:Plan:Cash"
SHARES = "Assets:Plan:Shares"
ACCOUNTS = morganstanley.Accounts(
    cash=CASH, securities=SHARES, vest="Income:Vest", fees="Expenses:Fees", pnl="Income:PnL"
)
PLANS = {"Plan A": "ABCD", "Plan B": "EFGH"}

RELEASES = (
    "Vest Date,Order Number,Plan,Type,Status,Price,Quantity,Net Cash Proceeds,"
    "Net Share Proceeds,Tax Payment Method\n"
    '25-Mar-2020,R3,Plan B,Release,Complete,"$1,000.00",2.000,$0.00,1.500,Cash Refund\n'
    "25-Feb-2020,R2,Plan A,Release,Complete,$20.00,10.000,$0.00,6.000,Fractional Shares\n"
    "25-Jan-2020,R1,Plan A,Release,Complete,$10.00,10.000,$0.00,5.125,Fractional Shares\n"
)
WITHDRAWALS = (
    "Date,Order Number,Plan,Type,Order Status,Price,Quantity,Net Amount,"
    "Net Share Proceeds,Tax Payment Method\n"
    "10-Jun-2020,W3,Plan B,Transfer,Complete,$900.00,-1.500,,0,N/A\n"
    "10-May-2020,W2,Plan A,Dividend,Complete,$31.00,-0.020,$0.62,0,N/A\n"
    "10-Apr-2020,W1,Plan A,Sale,Complete,$30.00,-7.125,$208.70,0,N/A\n"
)
# A newer report names the date in another way. It ends with a note.
NEWER_WITHDRAWALS = (
    WITHDRAWALS.replace("Date,", "Execution Date,", 1)
    + "Please note that sales, transfers, or deposits are shown as traded.\n"
)
WIRES = (
    "Date,Order Number,Symbol,Type,Order Status,Price,Quantity,Net Cash Proceeds,"
    "Net Share Proceeds,Tax Payment Method\n"
    "12-Jun-2020,W3,Plan B,Wire,Complete,,0.000,,0,N/A\n"
    "13-Apr-2020,W1,Plan A,Wire,Complete,,0.000,$208.70,0,N/A\n"
)
# These two files of the report are not read.
NET_SHARES = (
    "Date,Order Number,Plan,Type,Order Status,Price,Quantity,Net Share Proceeds,"
    "Net Share Proceeds,Tax Payment Method\n"
)
EXERCISES = (
    "Date,Order Number,Plan,Type,Order Status,Price,Quantity,Net Cash Proceeds,"
    "Net Share Proceeds,Tax Payment Method\n"
)


def _history(closes, splits=()):
    return stock_history.History(
        closes={datetime.date.fromisoformat(day): D(close) for day, close in closes.items()},
        currency="USD",
        splits=[stock_history.Split(datetime.date.fromisoformat(d), n, m) for d, n, m in splits],
        ticker="TICKER",
    )


CLOSES = {"2020-01-24": 10, "2020-02-25": 20}
HISTORIES = {"ABCD": _history(CLOSES), "EFGH": _history({"2020-03-25": 1000})}

OPENS = f"""\
2020-01-01 open {CASH} USD
2020-01-01 open {SHARES} "FIFO"
2020-01-01 open Expenses:Fees
2020-01-01 open {UNCATEGORIZED}
2020-01-01 open Income:MorganStanley:Dividends
2020-01-01 open Income:PnL
2020-01-01 open Income:Vest
"""


@pytest.fixture
def importer():
    return morganstanley.Importer(ACCOUNTS, HISTORIES, PLANS)


def _write(tmp_path, content, name="report.csv"):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


def _extract(importer, tmp_path, content):
    return importer.extract(_write(tmp_path, content), [])


def _legs(entry):
    return [(p.account, p.units and str(p.units)) for p in entry.postings]


@pytest.mark.parametrize("content", [NEWER_WITHDRAWALS, RELEASES, WITHDRAWALS, WIRES])
def test_identify_a_report(importer, tmp_path, content):
    path = _write(tmp_path, content)

    assert importer.identify(path)
    assert importer.account(path) == CASH


@pytest.mark.parametrize(
    ("content", "name"),
    [
        (EXERCISES, "report.csv"),
        (NET_SHARES, "report.csv"),
        (RELEASES, "report.txt"),
        ("", "report.csv"),
    ],
)
def test_identify_rejects_other_files(importer, tmp_path, content, name):
    assert not importer.identify(_write(tmp_path, content, name))


def test_a_release_books_the_net_shares_at_the_vest_price(importer, tmp_path):
    entries = _extract(importer, tmp_path, RELEASES)

    assert [entry.date for entry in entries] == sorted(entry.date for entry in entries)
    first, _, last = entries
    assert _legs(first) == [(SHARES, "5.125 ABCD"), ("Income:Vest", "-51.25 USD")]
    assert first.postings[0].cost.number == D("10")
    assert first.postings[0].cost.date == datetime.date(2020, 1, 25)
    assert first.flag == flags.FLAG_OKAY
    assert first.meta[META_BANK_TYPE] == "Release"
    assert first.meta[qif.META_CATEGORY_SOURCE] == CATEGORY_SOURCE_STATEMENT
    assert _legs(last) == [(SHARES, "1.500 EFGH"), ("Income:Vest", "-1500.00 USD")]


@pytest.mark.parametrize(
    "splits",
    [
        [("2021-06-01", 10, 1)],
        # The report restates for the newest split alone.
        [("2020-06-01", 2, 1), ("2021-06-01", 10, 1)],
    ],
)
def test_a_restated_release_books_as_the_original_one(tmp_path, splits):
    histories = {**HISTORIES, "ABCD": _history(CLOSES, splits)}
    importer = morganstanley.Importer(ACCOUNTS, histories, PLANS)
    restated = RELEASES.replace("$20.00,10.000,$0.00,6.000", "$2.00,100.000,$0.00,60.000").replace(
        "$10.00,10.000,$0.00,5.125", "$1.00,100.000,$0.00,51.250"
    )

    original = _extract(importer, tmp_path, RELEASES)
    entries = _extract(importer, tmp_path, restated)

    assert entries[0].postings[0].units.number == D("5.125")
    assert [entry.postings for entry in entries] == [entry.postings for entry in original]
    assert [entry.meta[identity.META_KEY] for entry in entries] == [
        entry.meta[identity.META_KEY] for entry in original
    ]


def test_a_restated_release_rounds_its_shares_as_the_report_does(tmp_path):
    histories = {**HISTORIES, "ABCD": _history(CLOSES, [("2021-06-01", 3, 2)])}
    importer = morganstanley.Importer(ACCOUNTS, histories, PLANS)
    restated = RELEASES.replace("$20.00,10.000,$0.00,6.000", "$13.3333,15.000,$0.00,9.001")

    _, entry, _ = _extract(importer, tmp_path, restated)

    assert str(entry.postings[0].units) == "6.001 ABCD"


@pytest.mark.parametrize(
    ("histories", "message"),
    [
        ({}, "ABCD: No stock history cached"),
        (
            {"ABCD": _history({"2020-01-24": 300})},
            "Release R1: The price fits no split scale of ABCD",
        ),
    ],
)
def test_a_release_at_an_unknown_scale_books_as_reported(tmp_path, caplog, histories, message):
    importer = morganstanley.Importer(ACCOUNTS, histories, PLANS)

    first, *_ = _extract(importer, tmp_path, RELEASES)

    assert str(first.postings[0].units) == "5.125 ABCD"
    assert caplog.text.count(message) == 1


def test_a_newer_withdrawals_file_books_as_the_older_one(importer, tmp_path):
    entries = _extract(importer, tmp_path, NEWER_WITHDRAWALS)

    older = _extract(importer, tmp_path, WITHDRAWALS)
    assert [entry.postings for entry in entries] == [entry.postings for entry in older]
    assert [entry.meta[identity.META_KEY] for entry in entries] == [
        entry.meta[identity.META_KEY] for entry in older
    ]


def test_a_sale_books_the_missing_cash_as_the_fee(importer, tmp_path):
    sale, _, _ = _extract(importer, tmp_path, WITHDRAWALS)

    assert _legs(sale) == [
        (SHARES, "-7.125 ABCD"),
        (CASH, "208.70 USD"),
        ("Expenses:Fees", "5.05 USD"),
        ("Income:PnL", None),
    ]
    assert str(sale.postings[0].price) == "30.00 USD"


def test_a_sale_without_a_fee_has_no_fee_leg(importer, tmp_path):
    sale, _, _ = _extract(importer, tmp_path, WITHDRAWALS.replace("$208.70", "$213.75"))

    assert "Expenses:Fees" not in [posting.account for posting in sale.postings]


def test_a_dividend_moves_only_cash(importer, tmp_path):
    _, dividend, _ = _extract(importer, tmp_path, WITHDRAWALS)

    assert _legs(dividend) == [
        (CASH, "0.62 USD"),
        ("Income:MorganStanley:Dividends", "-0.62 USD"),
    ]


def test_a_share_transfer_leaves_the_other_side_open(importer, tmp_path):
    _, _, transfer = _extract(importer, tmp_path, WITHDRAWALS)

    assert _legs(transfer) == [(SHARES, "-1.500 EFGH"), (UNCATEGORIZED, None)]
    assert transfer.flag == flags.FLAG_WARNING
    assert qif.META_CATEGORY_SOURCE not in transfer.meta


def test_a_wire_leaves_the_other_side_open(importer, tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        (wire,) = _extract(importer, tmp_path, WIRES)

    assert _legs(wire) == [(CASH, "-208.70 USD"), (UNCATEGORIZED, None)]
    assert "Skipped wire W3, which moves no cash" in caplog.text


def test_a_sale_and_its_wire_have_their_own_import_ids(importer, tmp_path):
    wires = WIRES.replace("13-Apr-2020", "10-Apr-2020")
    (wire,) = _extract(importer, tmp_path, wires)
    sale, *_ = _extract(importer, tmp_path, WITHDRAWALS)

    assert wire.meta[identity.META_KEY] != sale.meta[identity.META_KEY]


def test_a_row_that_is_not_complete_is_skipped(importer, tmp_path, caplog):
    content = RELEASES.replace("R1,Plan A,Release,Complete", "R1,Plan A,Release,Pending")

    with caplog.at_level(logging.INFO):
        entries = _extract(importer, tmp_path, content)

    assert len(entries) == 2
    assert "Skipped Release R1 with status Pending" in caplog.text


@pytest.mark.parametrize(
    ("content", "match"),
    [
        (WITHDRAWALS.replace("Plan A", "Plan C"), "Plan C"),
        (WITHDRAWALS.replace("$208.70", ""), "W1 has no Net Amount"),
        (WITHDRAWALS.replace("$30.00", ""), "W1 has no Price"),
        (WITHDRAWALS.replace("-1.500", ""), "W3 has no Quantity"),
        (RELEASES.replace("$10.00", ""), "R1 has no Price"),
        (RELEASES.replace("5.125", ""), "R1 has no Net Share Proceeds"),
        (RELEASES.replace("$0.00,5.125", "$4.00,5.125"), "R1 pays cash"),
        (WITHDRAWALS.replace("Dividend", "Gift"), "Gift"),
    ],
)
def test_a_row_that_cannot_be_booked_is_reported(importer, tmp_path, content, match):
    with pytest.raises(exceptions.Error, match=match):
        _extract(importer, tmp_path, content)


def test_a_second_import_is_marked_as_duplicate(importer, tmp_path):
    existing = _extract(importer, tmp_path, WITHDRAWALS)
    entries = _extract(importer, tmp_path, WITHDRAWALS)

    importer.deduplicate(entries, existing)

    assert all(entry.meta[extract.DUPLICATE] for entry in entries)


def test_the_whole_report_books_without_errors(importer, tmp_path):
    entries = [
        entry
        for content in (RELEASES, WITHDRAWALS, WIRES)
        for entry in _extract(importer, tmp_path, content)
    ]
    text = OPENS + "".join(printer.format_entry(entry) for entry in entries)

    loaded, errors, _ = loader.load_string(text)

    assert errors == []
    left = {}
    for entry in data.filter_txns(loaded):
        for posting in entry.postings:
            key = posting.account, posting.units.currency
            left[key] = left.get(key, D(0)) + posting.units.number
    assert left[SHARES, "ABCD"] == D("4.000")
    assert left[SHARES, "EFGH"] == 0
    assert left[CASH, "USD"] == D("0.62")
    # 5.125 shares at 10 and 2 at 20 sold at 30.
    assert left["Income:PnL", "USD"] == -(D("213.75") - D("91.25"))

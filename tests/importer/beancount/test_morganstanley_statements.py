import datetime
import decimal

import pypdf
import pytest
from beancount import loader
from beancount.core import amount, data, flags
from beancount.parser import printer
from beangulp import exceptions, extract
from pypdf import generic

from pybank.importer.beancount import (
    CATEGORY_SOURCE_STATEMENT,
    META_BANK_TYPE,
    identity,
    morganstanley_statements,
    qif,
)

D = decimal.Decimal
CASH = "Assets:Plan:Cash"
DIVIDENDS = "Income:Dividends"
TAX = "Expenses:Tax"
ACCOUNTS = morganstanley_statements.Accounts(cash=CASH, withholding_tax=TAX, dividends=DIVIDENDS)

SUMMARY = """\
STATEMENT For the Period April 1 - June 30, 2020
Morgan Stanley Smith Barney LLC. Member SIPC.
Issuer Description: EXAMPLE CORP CL B
Account Number: XX00000000
Share Purchase and Holdings Summary
Number of Shares 100.000 100.000
Cash Value $1,000.00 $1,070.00
Net Unsettled Cash $0.00 $0.00
"""
ACTIVITY = """\
STATEMENT For the Period April 1 - June 30, 2020 Page 2 of 2
Account Number: XX00000000
SHARE PURCHASE AND HOLDINGS
Transaction Date Activity Type Quantity Price
6/15/20 Dividend Credit $100.00 $100.00
6/15/20 Withholding Tax (30.00)
Sell Transactions are provided as of trade date.
"""

OPENS = f"""\
2020-01-01 open {CASH} USD
2020-01-01 open {DIVIDENDS}
2020-01-01 open {TAX}
2020-01-01 open Equity:Opening-Balances
2020-01-01 * "Opening balance"
  {CASH}  1000.00 USD
  Equity:Opening-Balances
"""


@pytest.fixture
def importer():
    return morganstanley_statements.Importer(ACCOUNTS)


def _write(tmp_path, *pages, name="statement.pdf"):
    writer = pypdf.PdfWriter()
    font = generic.DictionaryObject(
        {
            generic.NameObject("/Type"): generic.NameObject("/Font"),
            generic.NameObject("/Subtype"): generic.NameObject("/Type1"),
            generic.NameObject("/BaseFont"): generic.NameObject("/Helvetica"),
        }
    )
    for text in pages:
        page = writer.add_blank_page(width=600, height=800)
        fonts = generic.DictionaryObject({generic.NameObject("/F1"): font})
        page[generic.NameObject("/Resources")] = generic.DictionaryObject(
            {generic.NameObject("/Font"): fonts}
        )
        lines = [line.replace("(", r"\(").replace(")", r"\)") for line in text.splitlines()]
        content = generic.DecodedStreamObject()
        shown = "".join(f"({line}) Tj T*\n" for line in lines)
        content.set_data(f"BT /F1 9 Tf 12 TL 40 760 Td\n{shown}ET".encode())
        page[generic.NameObject("/Contents")] = writer._add_object(content)
    path = tmp_path / name
    writer.write(path)
    return str(path)


def _transactions(entries):
    return [entry for entry in entries if isinstance(entry, data.Transaction)]


def test_identify_a_statement(importer, tmp_path):
    path = _write(tmp_path, SUMMARY, ACTIVITY)

    assert importer.identify(path)
    assert importer.account(path) == CASH


@pytest.mark.parametrize(
    ("page", "name"),
    [
        (SUMMARY, "statement.txt"),
        (SUMMARY.replace("Morgan Stanley", "Another Broker"), "statement.pdf"),
        (SUMMARY.replace("STATEMENT For", "For"), "statement.pdf"),
    ],
)
def test_identify_rejects_other_files(importer, tmp_path, page, name):
    assert not importer.identify(_write(tmp_path, page, name=name))


def test_identify_rejects_a_broken_pdf(importer, tmp_path, caplog):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.7 broken")

    assert not importer.identify(str(path))
    assert "can't be read" in caplog.text


def test_a_dividend_and_its_tax_are_booked(importer, tmp_path):
    entries = importer.extract(_write(tmp_path, SUMMARY, ACTIVITY), [])

    dividend, tax = _transactions(entries)
    assert dividend.date == tax.date == datetime.date(2020, 6, 15)
    assert dividend.flag == tax.flag == flags.FLAG_OKAY
    assert dividend.narration == "Dividend Credit EXAMPLE CORP CL B"
    assert [(p.account, str(p.units)) for p in dividend.postings] == [
        (CASH, "100.00 USD"),
        (DIVIDENDS, "-100.00 USD"),
    ]
    assert [(p.account, str(p.units)) for p in tax.postings] == [
        (CASH, "-30.00 USD"),
        (TAX, "30.00 USD"),
    ]
    assert tax.meta[META_BANK_TYPE] == "Withholding Tax"
    assert tax.meta[qif.META_CATEGORY_SOURCE] == CATEGORY_SOURCE_STATEMENT


def test_the_net_amount_of_a_dividend_is_booked(importer, tmp_path):
    activity = ACTIVITY.replace("$100.00 $100.00", "$100.00 $5.00 $95.00")

    dividend, _ = _transactions(importer.extract(_write(tmp_path, SUMMARY, activity), []))

    assert dividend.postings[0].units.number == D("95.00")


@pytest.mark.parametrize("cash", ["$1,000.00 $1,070.00", "$1,070.00"])
def test_the_closing_cash_becomes_a_balance(importer, tmp_path, cash):
    summary = SUMMARY.replace("$1,000.00 $1,070.00", cash)

    *_, balance = importer.extract(_write(tmp_path, summary, ACTIVITY), [])

    assert isinstance(balance, data.Balance)
    assert balance.date == datetime.date(2020, 7, 1)
    assert balance.account == CASH
    assert balance.amount == amount.Amount(D("1070.00"), "USD")


def test_other_activities_are_skipped(importer, tmp_path, caplog):
    activity = "6/15/20 Share Adjustment 50.000\n6/15/20 Stock Split EXMP, 3 for 1 Stock Split\n"

    entries = importer.extract(_write(tmp_path, SUMMARY, activity), [])

    assert _transactions(entries) == []
    assert caplog.records == []


def test_a_tax_without_a_readable_amount_warns(importer, tmp_path, caplog):
    activity = ACTIVITY.replace("(30.00)", "Something Else $30.00")

    (dividend,) = _transactions(importer.extract(_write(tmp_path, SUMMARY, activity), []))

    assert dividend.narration.startswith("Dividend Credit")
    assert "can't be read" in caplog.text


@pytest.mark.parametrize("line", ["Account Number", "Cash Value", "Issuer Description"])
def test_a_missing_line_raises(importer, tmp_path, line):
    path = _write(tmp_path, SUMMARY.replace(line, "Other"))

    with pytest.raises(exceptions.Error, match="has no"):
        importer.extract(path, [])


def test_a_second_import_is_a_duplicate(importer, tmp_path):
    path = _write(tmp_path, SUMMARY, ACTIVITY)
    existing = importer.extract(path, [])
    again = importer.extract(path, existing)

    importer.deduplicate(again, existing)

    assert all(entry.meta.get(extract.DUPLICATE) for entry in again)


def test_import_ids_differ_between_accounts(importer, tmp_path):
    path = _write(tmp_path, SUMMARY, ACTIVITY)
    other = [page.replace("XX00000000", "XX00000001") for page in (SUMMARY, ACTIVITY)]
    other_path = _write(tmp_path, *other, name="other.pdf")

    ids = [
        entry.meta[identity.META_KEY]
        for filepath in (path, other_path)
        for entry in _transactions(importer.extract(filepath, []))
    ]

    assert len(set(ids)) == 4


def test_the_entries_load_without_errors(importer, tmp_path):
    entries = importer.extract(_write(tmp_path, SUMMARY, ACTIVITY), [])

    text = OPENS + "".join(printer.format_entry(entry) for entry in entries)
    _, errors, _ = loader.load_string(text)

    assert errors == []

import datetime
import decimal

import pytest
from beancount import loader
from beancount.core import amount, data, flags, position
from beancount.parser import printer
from beangulp import exceptions, extract

from pybank import stock_history
from pybank.importer.beancount import (
    CATEGORY_SOURCE_STATEMENT,
    META_BANK_TYPE,
    UNCATEGORIZED,
    identity,
    qif,
    schwab,
)

BROKERAGE = schwab.BrokerageAccounts(cash="Assets:Broker:Cash", withholding_tax="Expenses:Tax")
EAC = schwab.EacAccounts(
    cash="Assets:Awards:Cash",
    securities="Assets:Awards:Shares",
    vest="Income:Vest",
    withholding_tax="Expenses:Tax",
)

_BROKERAGE_HEADER = (
    '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"'
)

# The older layout: Preamble, trailing commas, totals footer. Newest first.
BROKERAGE_OLD_CSV = (
    '"Transactions  for account Example as of 01/31/2024"\n' + _BROKERAGE_HEADER + ",\n"
    '"01/30/2024","Wire Funds","","WIRE OUT","","","","-$1,500.00",\n'
    '"01/20/2024","Service Fee","","WIRE OUT FEE","","","","-$25.00",\n'
    '"01/15/2024","Journal","","JOURNAL FROM AWARDS","","","","$2000.00",\n'
    '"01/02/2024","Credit Interest","","CREDIT INTEREST","","","","$0.42",\n'
    '"Transactions Total","","","","","","","$475.42",\n'
)

BROKERAGE_NEW_CSV = (
    _BROKERAGE_HEADER + "\n"
    '"03/10/2024","Qualified Dividend","ABCD","ABCD INC","","","","$12.00"\n'
    '"03/10/2024","NRA Tax Adj","ABCD","ABCD INC","","","","-$3.60"\n'
    '"03/01/2024","Misc Cash Entry","","REFUND","","","","$5.00"\n'
)

EAC_OLD_CSV = (
    '"Transaction Details for Equity Awards Example"\n'
    "Date,Action,Symbol,Description,Quantity,Fees & Commissions,Disbursement Election,Amount\n"
    '2024/02/20,Journal,ABCD,"Journal To Account Example",,,,"-$2,000.00"\n'
    '2024/02/15,Sale,ABCD,Share Sale,3,$0.50,Journal,"$2,099.50"\n'
    ",Type,Shares,Sale Price,Subscription Date,Subscription FMV,Purchase Date,"
    "Purchase Price,Purchase FMV,Disposition Type,Grant Id,Vest Date,Vest FMV,Gross Proceeds\n"
    ',RS,2,$700.00,,,,,,,G1,01/25/2024,$600.00,"$1,400.00"\n'
    ",RS,0,$700.00,,,,,,,G1,01/25/2024,$600.00,\n"
    ",RS,1,$700.00,,,,,,,G2,12/25/2023,$500.00,$700.00\n"
    "2024/01/25,Deposit,ABCD,RS,2.5,,,\n"
    ",Award Date,Award ID,Vest Date,Vest FMV\n"
    ",01/01/2022,G1,01/25/2024,$600.00\n"
    "2023/12/25,Deposit,ABCD,RS,1,,,\n"
    ",Award Date,Award ID,Vest Date,Vest FMV\n"
    ",01/01/2022,G2,12/25/2023,$500.00\n"
)

_EAC_NEW_HEADER = (
    "Date,Action,Symbol,Description,Quantity,FeesAndCommissions,DisbursementElection,Amount,"
    "Type,Shares,VestDate,VestFairMarketValue,GrantId,AwardDate,AwardId\n"
)
_PAD = ",,,,,,,"

# The newer layout. Detail columns may come in any order, so they are named.
EAC_NEW_CSV = _EAC_NEW_HEADER + (
    "04/10/2024,Journal,ABCD,Share Transfer,1.5,,,,,,,,,,\n"
    f"{_PAD},RS,1.5,03/25/2024,$40.00,G3,,\n"
    '04/05/2024,Tax Withholding,ABCD,Debit,,,,"-$0.30",,,,,,,\n'
    '04/05/2024,Dividend,ABCD,Credit,,,,"$1.00",,,,,,,\n'
    "03/25/2024,Deposit,ABCD,RS,1.5,,,,,,,,,,\n"
    f"{_PAD},,,03/25/2024,$40.00,,01/01/2023,G3\n"
)


def _write(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


def _txns(entries):
    return [e for e in entries if isinstance(e, data.Transaction)]


def _by_type(entries, bank_type):
    return [t for t in _txns(entries) if t.meta[META_BANK_TYPE] == bank_type]


def _postings(txn, account):
    return [p for p in txn.postings if p.account == account]


def _usd(number):
    return amount.Amount(decimal.Decimal(number), "USD")


@pytest.fixture
def brokerage():
    return schwab.BrokerageImporter(BROKERAGE)


@pytest.fixture
def eac():
    return schwab.EacImporter(EAC, {})


@pytest.fixture
def old_eac(tmp_path, eac):
    return eac.extract(_write(tmp_path, "eac_old.csv", EAC_OLD_CSV), [])


@pytest.fixture
def new_eac(tmp_path, eac):
    return eac.extract(_write(tmp_path, "eac_new.csv", EAC_NEW_CSV), [])


@pytest.mark.parametrize("content", [BROKERAGE_OLD_CSV, BROKERAGE_NEW_CSV, _BROKERAGE_HEADER])
def test_each_brokerage_layout_is_identified_by_the_brokerage_importer_only(
    tmp_path, brokerage, eac, content
):
    path = _write(tmp_path, "history.CSV", content)

    assert brokerage.identify(path)
    assert not eac.identify(path)


@pytest.mark.parametrize("content", [EAC_OLD_CSV, EAC_NEW_CSV])
def test_each_eac_layout_is_identified_by_the_eac_importer_only(tmp_path, brokerage, eac, content):
    path = _write(tmp_path, "awards.csv", content)

    assert eac.identify(path)
    assert not brokerage.identify(path)


def test_an_export_without_rows_extracts_nothing(tmp_path, brokerage):
    assert brokerage.extract(_write(tmp_path, "empty.csv", _BROKERAGE_HEADER + "\n"), []) == []


def test_the_older_brokerage_layout_skips_preamble_and_footer(tmp_path, brokerage):
    entries = brokerage.extract(_write(tmp_path, "old.csv", BROKERAGE_OLD_CSV), [])

    assert [t.date for t in entries] == [
        datetime.date(2024, 1, 30),
        datetime.date(2024, 1, 20),
        datetime.date(2024, 1, 15),
        datetime.date(2024, 1, 2),
    ]
    assert entries[0].postings[0].units == _usd("-1500.00")


def test_a_brokerage_transfer_stays_uncategorized(tmp_path, brokerage):
    entries = brokerage.extract(_write(tmp_path, "old.csv", BROKERAGE_OLD_CSV), [])

    (wire,) = _by_type(entries, "Wire Funds")
    assert wire.flag == flags.FLAG_WARNING
    assert wire.postings[1] == data.Posting(UNCATEGORIZED, None, None, None, None, None)
    assert qif.META_CATEGORY_SOURCE not in wire.meta


def test_a_late_row_books_on_its_posted_day_and_a_row_of_shares_only_is_skipped(
    tmp_path, brokerage, caplog
):
    content = (
        _BROKERAGE_HEADER + "\n"
        '"04/03/2024 as of 03/29/2024","Journaled Shares","ABCD","ABCD INC","7","","",""\n'
        '"04/02/2024 as of 03/28/2024","Journal","","JOURNAL FROM AWARDS","","","","$50.00"\n'
        '"04/01/2024","Security Transfer","ABCD","ABCD INC","-7","","",""\n'
    )
    with caplog.at_level("INFO"):
        entries = brokerage.extract(_write(tmp_path, "late.csv", content), [])

    assert [t.date for t in entries] == [datetime.date(2024, 4, 2)]
    assert "Journaled Shares 7 ABCD" in caplog.text
    assert "Security Transfer -7 ABCD" in caplog.text


@pytest.mark.parametrize(
    ("bank_type", "account", "number"),
    [
        ("Qualified Dividend", BROKERAGE.dividends, "-12.00"),
        ("NRA Tax Adj", BROKERAGE.withholding_tax, "3.60"),
    ],
)
def test_brokerage_income_and_tax_book_where_the_statement_says(
    tmp_path, brokerage, bank_type, account, number
):
    entries = brokerage.extract(_write(tmp_path, "new.csv", BROKERAGE_NEW_CSV), [])

    (txn,) = _by_type(entries, bank_type)
    assert _postings(txn, account)[0].units == _usd(number)
    assert txn.meta[qif.META_CATEGORY_SOURCE] == CATEGORY_SOURCE_STATEMENT
    assert txn.meta[schwab.META_SYMBOL] == "ABCD"


def test_both_eac_date_formats_parse(old_eac, new_eac):
    assert old_eac[0].date == datetime.date(2023, 12, 25)
    assert new_eac[0].date == datetime.date(2024, 3, 25)


@pytest.mark.parametrize("fixture", ["old_eac", "new_eac"])
def test_a_vest_deposits_shares_at_the_vest_fmv_as_income(request, fixture):
    (vest, *_rest) = _by_type(request.getfixturevalue(fixture), "Deposit")

    (shares,) = _postings(vest, EAC.securities)
    (income,) = _postings(vest, EAC.vest)
    assert shares.cost.date == vest.date
    assert income.units == -amount.mul(shares.units, shares.cost.number)._replace(currency="USD")
    assert vest.meta[qif.META_CATEGORY_SOURCE] == CATEGORY_SOURCE_STATEMENT


def test_a_sale_closes_each_named_lot_by_vest_date(old_eac):
    (sale,) = _by_type(old_eac, "Sale")

    lots = _postings(sale, EAC.securities)
    assert [(p.units.number, p.cost.date) for p in lots] == [
        (decimal.Decimal(-2), datetime.date(2024, 1, 25)),
        (decimal.Decimal(-1), datetime.date(2023, 12, 25)),
    ]
    assert all(isinstance(p.cost, position.CostSpec) for p in lots)
    assert lots[0].price == _usd("700.00")


def test_a_sale_books_fees_net_proceeds_and_leaves_the_gain_open(old_eac):
    (sale,) = _by_type(old_eac, "Sale")

    assert _postings(sale, EAC.fees)[0].units == _usd("0.50")
    assert _postings(sale, EAC.cash)[0].units == _usd("2099.50")
    assert _postings(sale, EAC.pnl)[0].units is None


def test_a_cash_journal_stays_uncategorized(old_eac):
    (journal,) = _by_type(old_eac, "Journal")

    assert _postings(journal, EAC.cash)[0].units == _usd("-2000.00")
    assert _postings(journal, UNCATEGORIZED)[0].units is None


def test_a_share_transfer_moves_its_lots_out_against_uncategorized(new_eac):
    (transfer,) = _by_type(new_eac, "Journal")

    (lot,) = _postings(transfer, EAC.securities)
    assert lot.units == amount.Amount(decimal.Decimal("-1.5"), "ABCD")
    assert lot.cost.date == datetime.date(2024, 3, 25)
    assert _postings(transfer, UNCATEGORIZED)[0].units is None
    assert transfer.flag == flags.FLAG_WARNING


@pytest.mark.parametrize(
    ("bank_type", "account", "number"),
    [("Dividend", EAC.dividends, "-1.00"), ("Tax Withholding", EAC.withholding_tax, "0.30")],
)
def test_eac_dividend_and_tax_book_where_the_statement_says(new_eac, bank_type, account, number):
    (txn,) = _by_type(new_eac, bank_type)

    assert _postings(txn, account)[0].units == _usd(number)


def test_a_deposit_without_a_vest_fmv_is_refused(tmp_path, eac):
    broken = _EAC_NEW_HEADER + "03/25/2024,Deposit,ABCD,RS,1.5,,,,,,,,,,\n"

    with pytest.raises(exceptions.Error, match="vest FMV"):
        eac.extract(_write(tmp_path, "broken.csv", broken), [])


def test_a_re_download_is_marked_duplicate(tmp_path, eac):
    path = _write(tmp_path, "awards.csv", EAC_OLD_CSV)
    first = eac.extract(path, [])
    again = eac.extract(path, [])

    eac.deduplicate(again, first)

    assert all(entry.meta.get(extract.DUPLICATE) for entry in again)
    assert len({entry.meta[identity.META_KEY] for entry in first}) == len(first)


# The 4-for-1 split on 2024-03-01 lies between the 2024-01-25 vest and the
# export, so this export shows that vest at 4 times the shares and a quarter
# of the FMV. The share transfer has no price, so the export date scales it.
HISTORY = stock_history.History(
    closes={datetime.date(2024, 1, 25): decimal.Decimal(600)},
    currency="USD",
    splits=[stock_history.Split(datetime.date(2024, 3, 1), 4, 1)],
    ticker="ABCD",
)

EAC_RESTATED_CSV = (
    '"Transaction Details for Equity Awards Center account as of 10:00 PM ET - 05/01/2024"\n'
    "Date,Action,Symbol,Description,Quantity,Fees & Commissions,Disbursement Election,Amount\n"
    "2024/02/10,Journal,ABCD,Share Transfer,4,,,\n"
    ",Type,Shares,Vest Date\n"
    ",RS,4,01/25/2024\n"
    "2024/01/25,Deposit,ABCD,RS,10,,,\n"
    ",Award Date,Award ID,Vest Date,Vest FMV\n"
    ",01/01/2022,G1,01/25/2024,$150.00\n"
)


def test_a_restated_row_books_at_the_scale_of_its_own_day(tmp_path):
    importer = schwab.EacImporter(EAC, {"ABCD": HISTORY})

    entries = importer.extract(_write(tmp_path, "awards.csv", EAC_RESTATED_CSV), [])

    (vest,) = _by_type(entries, "Deposit")
    (shares,) = _postings(vest, EAC.securities)
    assert shares.units.number == decimal.Decimal("2.5")
    assert shares.cost.number == decimal.Decimal(600)
    (moved,) = _postings(_by_type(entries, "Journal")[0], EAC.securities)
    assert moved.units.number == -1
    # The same row from an export made before the split gets the same id.
    as_traded = schwab.EacImporter(EAC, {}).extract(_write(tmp_path, "before.csv", EAC_OLD_CSV), [])
    assert vest.meta[identity.META_KEY] in {e.meta[identity.META_KEY] for e in as_traded}


def test_a_price_that_contradicts_the_export_date_is_logged(tmp_path, caplog):
    importer = schwab.EacImporter(EAC, {"ABCD": HISTORY})
    content = EAC_RESTATED_CSV.replace("05/01/2024", "02/20/2024")

    entries = importer.extract(_write(tmp_path, "awards.csv", content), [])

    (vest,) = _by_type(entries, "Deposit")
    assert _postings(vest, EAC.securities)[0].units.number == decimal.Decimal("2.5")
    assert "the export date x1" in caplog.text


def test_the_newer_layout_takes_the_export_scale_from_a_restated_price(tmp_path):
    content = _EAC_NEW_HEADER + (
        "02/10/2024,Journal,ABCD,Share Transfer,4,,,,,,,,,,\n"
        f"{_PAD},RS,4,01/25/2024,,G1,,\n"
        "01/25/2024,Deposit,ABCD,RS,10,,,,,,,,,,\n"
        f"{_PAD},,,01/25/2024,$150.00,G1,,\n"
    )
    importer = schwab.EacImporter(EAC, {"ABCD": HISTORY})

    entries = importer.extract(_write(tmp_path, "awards.csv", content), [])

    (moved,) = _postings(_by_type(entries, "Journal")[0], EAC.securities)
    assert moved.units.number == -1


def test_a_price_that_fits_no_scale_is_logged(tmp_path, caplog):
    importer = schwab.EacImporter(EAC, {"ABCD": HISTORY})
    content = EAC_RESTATED_CSV.replace("$150.00", "$300.00")

    importer.extract(_write(tmp_path, "awards.csv", content), [])

    assert "fits no split scale" in caplog.text


def test_a_symbol_without_history_is_logged(tmp_path, eac, caplog):
    eac.extract(_write(tmp_path, "awards.csv", EAC_OLD_CSV), [])

    assert "ABCD: No stock history cached" in caplog.text


def test_extracted_directives_load(tmp_path, brokerage, eac):
    """The real acceptance test: The output has to parse, balance and book."""
    entries = (
        brokerage.extract(_write(tmp_path, "b_old.csv", BROKERAGE_OLD_CSV), [])
        + brokerage.extract(_write(tmp_path, "b_new.csv", BROKERAGE_NEW_CSV), [])
        + eac.extract(_write(tmp_path, "e_old.csv", EAC_OLD_CSV), [])
        + eac.extract(_write(tmp_path, "e_new.csv", EAC_NEW_CSV), [])
    )
    accounts = {*BROKERAGE, *EAC, UNCATEGORIZED} - {EAC.securities}

    ledger = tmp_path / "ledger.beancount"
    with ledger.open("w") as out:
        out.write(f'2020-01-01 open {EAC.securities} "FIFO"\n')
        for account in sorted(accounts):
            out.write(f"2020-01-01 open {account}\n")
        printer.print_entries(data.sorted(entries), file=out)

    _loaded, errors, _options = loader.load_file(str(ledger))
    assert errors == []

import datetime
import decimal
import io

from beancount import loader
from beancount.core import data
from beancount.parser import parser, printer

from pybank import stock_history
from pybank.importer.beancount import splits

D = decimal.Decimal
SHARES = "Assets:Awards:Shares"

HISTORY = stock_history.History(
    closes={},
    currency="USD",
    splits=[stock_history.Split(datetime.date(2024, 3, 1), 4, 1)],
    ticker="ABCD",
)

LEDGER = f"""\
2020-01-01 open {SHARES} "FIFO"
2020-01-01 open Income:Vest
2020-01-01 open Assets:Awards:Cash
2020-01-01 open Income:PnL
2020-01-01 commodity ABCD

2024-01-25 * "Vest"
  {SHARES}  2.5 ABCD {{600 USD, 2024-01-25}}
  Income:Vest  -1500 USD

2024-02-15 * "Vest"
  {SHARES}  1 ABCD {{700 USD, 2024-02-15}}
  Income:Vest  -700 USD
"""

# A new row after the split, at the new scale, as an importer leaves it.
SALE = f"""\
2024-04-02 * "Sale"
  {SHARES}  -10 ABCD {{2024-01-25}}
  Assets:Awards:Cash  1700 USD
  Income:PnL
"""


def _existing():
    entries, errors, _ = loader.load_string(LEDGER)
    assert errors == []
    return entries


def _group(text):
    entries, errors, _ = parser.parse_string(text)
    assert errors == []
    return ("sale.csv", entries, SHARES, None)


def _added(groups):
    return [e for _, entries, _, _ in groups for e in entries if e.narration.endswith("for 1")]


def test_a_split_swaps_each_lot_held_for_more_shares_at_a_lower_cost():
    groups = splits.book({"ABCD": HISTORY}, {SHARES}, [_group(SALE)], _existing())

    (split,) = _added(groups)
    assert split.date == datetime.date(2024, 3, 1)
    swapped = {(p.units.number, p.cost.number, p.cost.date) for p in split.postings}
    assert swapped == {
        (D("-2.5"), D("600"), datetime.date(2024, 1, 25)),
        (D("10"), D("150"), datetime.date(2024, 1, 25)),
        (D("-1"), D("700"), datetime.date(2024, 2, 15)),
        (D("4"), D("175"), datetime.date(2024, 2, 15)),
    }
    # The ledger with the split and the sale books and balances.
    out = io.StringIO()
    printer.print_entries(data.sorted(groups[0][1]), file=out)
    _entries, errors, _ = loader.load_string(LEDGER + out.getvalue())
    assert errors == []


def test_a_lot_sold_before_the_split_is_left_out():
    sold = f"""\
2024-02-20 * "Sale"
  {SHARES}  -1 ABCD {{2024-02-15}}
  Assets:Awards:Cash  800 USD
  Income:PnL
"""
    groups = splits.book({"ABCD": HISTORY}, {SHARES}, [_group(sold + "\n" + SALE)], _existing())

    (split,) = _added(groups)
    assert {p.cost.date for p in split.postings} == {datetime.date(2024, 1, 25)}


def test_no_split_is_booked_without_a_new_row_after_it():
    groups = splits.book({"ABCD": HISTORY}, {SHARES}, [_group(SALE.replace("04-02", "02-20"))], [])

    assert _added(groups) == []


def test_a_split_already_in_the_ledger_is_not_booked_again():
    first = splits.book({"ABCD": HISTORY}, {SHARES}, [_group(SALE)], _existing())

    again = splits.book({"ABCD": HISTORY}, {SHARES}, [_group(SALE)], _existing() + _added(first))

    assert _added(again) == []


def test_a_vest_in_the_same_import_counts_as_held():
    vest = f"""\
2024-02-20 * "Vest"
  {SHARES}  1 ABCD {{800 USD, 2024-02-20}}
  Income:Vest  -800 USD

"""
    groups = splits.book({"ABCD": HISTORY}, {SHARES}, [_group(vest + SALE)], _existing())

    (split,) = _added(groups)
    assert (D("4"), D("200")) in {(p.units.number, p.cost.number) for p in split.postings}


def test_the_new_rows_beangulp_adds_to_the_ledger_count_once():
    vest = f"""\
2024-02-20 * "Vest"
  {SHARES}  1 ABCD {{800 USD, 2024-02-20}}
  Income:Vest  -800 USD

"""
    name, entries, account, importer = _group(vest + SALE)
    entries = [e._replace(meta={**e.meta, "filename": name}) for e in entries]

    groups = splits.book(
        {"ABCD": HISTORY}, {SHARES}, [(name, entries, account, importer)], _existing() + entries
    )

    (split,) = _added(groups)
    assert (D("-1"), D("800")) in {(p.units.number, p.cost.number) for p in split.postings}

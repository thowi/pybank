import datetime

from beancount.parser import parser
from beangulp import extract

from pybank.importer.beancount import unbooked

# The move takes out a lot that this ledger never opened. No posting names the
# cost currency. This makes the entry fail to book.
LEDGER = """\
2020-01-01 open Assets:Broker:Shares "FIFO"
2020-01-01 open Assets:Transfers:InTransit
2020-01-01 commodity ABCD

2021-03-08 * "Shares out"
  import-id: "v1:2021-03-08:-1:aaaa:0"
  Assets:Broker:Shares  -1 ABCD {2020-07-01}
  Assets:Transfers:InTransit
"""

ROWS = """\
2021-03-08 * "Shares out"
  import-id: "v1:2021-03-08:-1:aaaa:0"
  Assets:Broker:Shares  -1 ABCD {2020-07-01}
  Expenses:Uncategorized

2021-03-09 * "Other row"
  import-id: "v1:2021-03-09:5:bbbb:0"
  Assets:Broker:Cash  5 USD
  Expenses:Uncategorized
"""


def test_a_row_held_on_an_entry_that_fails_to_book_is_a_duplicate(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(LEDGER, encoding="utf-8")
    entries, errors, _ = parser.parse_string(ROWS)
    assert errors == []

    unbooked.mark(str(ledger), [("rows.csv", entries, "Assets:Broker", None)], [])

    marked = {e.date: bool(e.meta.get(extract.DUPLICATE)) for e in entries}
    assert marked == {datetime.date(2021, 3, 8): True, datetime.date(2021, 3, 9): False}

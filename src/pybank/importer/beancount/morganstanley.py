"""Morgan Stanley stock plan CSV importer for beangulp.

The activity report of a stock plan account is a folder of CSV files.
`Importer` reads three of them:

- `Releases Report.csv`: The vests, where shares arrive.
- `Withdrawals Report.csv`: Sales, dividends and share transfers.
- `Withdrawal Wire Report.csv`: The payouts of the cash.

`Releases Net Shares Report.csv` repeats the releases and is not read.
`Exercises Report.csv` holds option exercises. They are not supported.

A report restates its vests at a later share scale after a stock split. It
keeps the sales as traded. `Importer` books both at the scale of their day.
"""

import csv
import datetime
import decimal
import io
import logging
from collections.abc import Mapping
from typing import NamedTuple

import beangulp
from beancount.core import amount, data, flags, number, position
from beangulp import exceptions

from ... import csvfile, stock_history
from . import CATEGORY_SOURCE_STATEMENT, META_BANK_TYPE, UNCATEGORIZED, identity, qif

_CURRENCY = "USD"
_CENT = decimal.Decimal("0.01")
_COMPLETE = "Complete"
_DATE_FORMAT = "%d-%b-%Y"
# The report gives shares to 3 decimals.
_SHARE_PLACES = decimal.Decimal("0.001")

_AMOUNT = "Net Amount"
_CASH = "Net Cash Proceeds"
_DATE = "Date"
_EXECUTION_DATE = "Execution Date"
_ORDER = "Order Number"
_ORDER_STATUS = "Order Status"
_PLAN = "Plan"
_PRICE = "Price"
_QUANTITY = "Quantity"
_SHARES = "Net Share Proceeds"
_STATUS = "Status"
_SYMBOL = "Symbol"
_TYPE = "Type"
_VEST_DATE = "Vest Date"

_RELEASE_COLS = {
    _VEST_DATE,
    _ORDER,
    _PLAN,
    _TYPE,
    _STATUS,
    _PRICE,
    _QUANTITY,
    _CASH,
    _SHARES,
}
_WIRE_COLS = {_DATE, _ORDER, _SYMBOL, _TYPE, _ORDER_STATUS, _CASH}
_WITHDRAWAL_COLS = {_DATE, _ORDER, _PLAN, _TYPE, _ORDER_STATUS, _PRICE, _QUANTITY, _AMOUNT}
_NEWER_WITHDRAWAL_COLS = _WITHDRAWAL_COLS - {_DATE} | {_EXECUTION_DATE}

logger = logging.getLogger(__name__)


class Accounts(NamedTuple):
    cash: str
    securities: str
    # The other side of a vest: The income that the shares arrived as.
    vest: str
    dividends: str = "Income:MorganStanley:Dividends"
    fees: str = "Expenses:MorganStanley:Fees"
    pnl: str = "Income:MorganStanley:PnL"


def _rows(filepath: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(csvfile.read_text(filepath))))


def _header(filepath: str) -> set[str]:
    if not filepath.lower().endswith(".csv"):
        return set()
    try:
        return set(next(csv.reader(io.StringIO(csvfile.read_text(filepath))), []))
    except (OSError, UnicodeDecodeError, csv.Error):
        return set()


def _date(row: dict[str, str]) -> datetime.date:
    value = row.get(_VEST_DATE) or row.get(_EXECUTION_DATE) or row[_DATE]
    return datetime.datetime.strptime(value, _DATE_FORMAT).date()


def _number(value: str) -> decimal.Decimal:
    """Returns `$1,234.56` as a number, 0 for an empty cell."""
    return number.D(value.replace("$", ""))


def _usd(value: decimal.Decimal) -> amount.Amount:
    return amount.Amount(value, _CURRENCY)


def _posting(
    account: str,
    units: amount.Amount | None,
    cost: position.Cost | position.CostSpec | None = None,
    price: amount.Amount | None = None,
) -> data.Posting:
    return data.Posting(account, units, cost, price, None, None)


def _required(row: dict[str, str], column: str) -> decimal.Decimal:
    value = _number(row[column])
    if not value:
        raise exceptions.Error(f"Morgan Stanley {row[_TYPE]} {row[_ORDER]} has no {column}")
    return value


def _id_fields(row: dict[str, str]) -> identity.IdFields:
    cash = _number(row.get(_AMOUNT) or row.get(_CASH) or "")
    value = cash or _number(row.get(_QUANTITY) or row[_SHARES])
    # A sale and its wire share one order number.
    return identity.IdFields(
        str(_date(row)),
        identity.canonical_amount(value),
        ("morganstanley", row[_TYPE], row[_ORDER]),
    )


def _scale(
    history: stock_history.History, day: datetime.date, price: decimal.Decimal
) -> decimal.Decimal | None:
    """Returns the factor that the report divided a vest price by."""
    # A report can restate for the newest splits alone. It books a class split
    # as new shares of another plan.
    found = (
        stock_history.scale(history._replace(splits=history.splits[i:]), day, price)
        for i in range(len(history.splits) + 1)
    )
    return next((factor for factor in found if factor is not None), None)


class Importer(beangulp.Importer):
    """Importer for the CSV files of a Morgan Stanley activity report.

    A release books the net shares at the vest price, against `vest`.
    A sale closes the oldest lots and leaves the gain to `pnl`. The report has
    no fee column. The fee is the gross proceeds less the net amount.
    A share transfer and a wire stay uncategorized for the transfer matcher.

    A release books at the share scale of its own day. The check of its price
    against the close of that day, from `histories`, finds the scale. Without
    a history, a close or a fitting scale it books as reported. A warning is
    logged.

    The report shows no stock splits. Book them by hand.
    A sale names no lots. Open the securities account `"FIFO"`.
    """

    def __init__(
        self,
        accounts: Accounts,
        histories: Mapping[str, stock_history.History],
        plans: Mapping[str, data.Currency],
    ):
        """Takes `histories` from `stock_history.load`, and each plan's stock.

        The report does not name the stock.
        """
        self._accounts = accounts
        self._histories = histories
        self._plans = plans

    def identify(self, filepath: str) -> bool:
        header = _header(filepath)
        reports = (_NEWER_WITHDRAWAL_COLS, _RELEASE_COLS, _WIRE_COLS, _WITHDRAWAL_COLS)
        return any(cols <= header for cols in reports)

    def account(self, filepath: str) -> data.Account:
        return self._accounts.cash

    def extract(self, filepath: str, existing: data.Entries) -> data.Entries:
        rows = []
        for row in _rows(filepath):
            status = row.get(_STATUS) or row.get(_ORDER_STATUS)
            if status != _COMPLETE:
                logger.info("Skipped %s %s with status %s.", row[_TYPE], row[_ORDER], status)
            elif row[_TYPE] == "Wire" and not _number(row[_CASH]):
                # A share transfer has a wire row too.
                logger.info("Skipped wire %s, which moves no cash.", row[_ORDER])
            else:
                rows.append(self._own_scale(row) if row[_TYPE] == "Release" else row)
        stocks = {self._stock(row) for row in rows if row[_TYPE] == "Release"}
        for symbol in sorted(stocks - set(self._histories)):
            logger.warning(
                "Morgan Stanley %s: No stock history cached. Releases are booked as reported, "
                "across any split. Run fetch-stocks, then replace them with a new import.",
                symbol,
            )
        ids = identity.import_ids([_id_fields(row) for row in rows])
        entries = [
            self._transaction({**data.new_metadata(filepath, 0), identity.META_KEY: import_id}, row)
            for row, import_id in zip(rows, ids)
        ]
        return sorted(entries, key=lambda entry: entry.date)

    def deduplicate(self, entries: data.Entries, existing: data.Entries) -> None:
        identity.mark_duplicates(entries, existing)

    def _own_scale(self, row: dict[str, str]) -> dict[str, str]:
        """Returns a release at the share scale of its vest date."""
        symbol = self._stock(row)
        price = _required(row, _PRICE)
        history = self._histories.get(symbol)
        if history is None:
            return row
        factor = _scale(history, _date(row), price)
        if factor is None:
            logger.warning(
                "Morgan Stanley Release %s: The price fits no split scale of %s, or no close is "
                "cached near that day. Booking it as reported.",
                row[_ORDER],
                symbol,
            )
            return row
        shares = {
            key: str((_number(row[key]) / factor).quantize(_SHARE_PLACES))
            for key in (_QUANTITY, _SHARES)
        }
        return {**row, _PRICE: str(price * factor), **shares}

    def _transaction(self, meta: data.Meta, row: dict[str, str]) -> data.Transaction:
        kind = row[_TYPE]
        book = {
            "Dividend": self._dividend,
            "Release": self._release,
            "Sale": self._sale,
            "Transfer": self._transfer,
            "Wire": self._wire,
        }.get(kind)
        if book is None:
            raise exceptions.Error(f"Unknown Morgan Stanley row type: {kind!r}")
        postings = book(row)
        is_open = postings[-1].account == UNCATEGORIZED
        meta = {**meta, META_BANK_TYPE: kind}
        if not is_open:
            meta[qif.META_CATEGORY_SOURCE] = CATEGORY_SOURCE_STATEMENT
        return data.Transaction(
            meta,
            _date(row),
            flags.FLAG_WARNING if is_open else flags.FLAG_OKAY,
            None,
            f"{kind} {row.get(_PLAN) or row[_SYMBOL]}",
            data.EMPTY_SET,
            data.EMPTY_SET,
            postings,
        )

    def _release(self, row: dict[str, str]) -> list[data.Posting]:
        if _number(row[_CASH]):
            raise exceptions.Error(f"Morgan Stanley Release {row[_ORDER]} pays cash")
        shares = self._shares(row, _SHARES)
        price = _required(row, _PRICE)
        income = (shares.number * price).quantize(_CENT)
        cost = position.Cost(price, _CURRENCY, _date(row), None)
        return [
            _posting(self._accounts.securities, shares, cost),
            _posting(self._accounts.vest, _usd(-income)),
        ]

    def _sale(self, row: dict[str, str]) -> list[data.Posting]:
        shares = self._shares(row, _QUANTITY)
        price = _required(row, _PRICE)
        net = _required(row, _AMOUNT)
        fee = (-shares.number * price).quantize(_CENT) - net
        postings = [self._shares_out(shares, _usd(price)), _posting(self._accounts.cash, _usd(net))]
        if fee:
            postings.append(_posting(self._accounts.fees, _usd(fee)))
        return [*postings, _posting(self._accounts.pnl, None)]

    def _transfer(self, row: dict[str, str]) -> list[data.Posting]:
        # No cash moves. The open side takes the cost of the shares.
        return [self._shares_out(self._shares(row, _QUANTITY)), _posting(UNCATEGORIZED, None)]

    def _dividend(self, row: dict[str, str]) -> list[data.Posting]:
        # The row names a share quantity too, but only cash arrives.
        cash = _required(row, _AMOUNT)
        return [
            _posting(self._accounts.cash, _usd(cash)),
            _posting(self._accounts.dividends, _usd(-cash)),
        ]

    def _wire(self, row: dict[str, str]) -> list[data.Posting]:
        return [
            _posting(self._accounts.cash, _usd(-_required(row, _CASH))),
            _posting(UNCATEGORIZED, None),
        ]

    def _stock(self, row: dict[str, str]) -> data.Currency:
        plan = row[_PLAN]
        if plan not in self._plans:
            raise exceptions.Error(f"[morganstanley.plans] names no stock for plan {plan!r}")
        return self._plans[plan]

    def _shares(self, row: dict[str, str], column: str) -> amount.Amount:
        return amount.Amount(_required(row, column), self._stock(row))

    def _shares_out(
        self, shares: amount.Amount, price: amount.Amount | None = None
    ) -> data.Posting:
        any_lot = position.CostSpec(None, None, _CURRENCY, None, None, False)
        return _posting(self._accounts.securities, shares, any_lot, price)

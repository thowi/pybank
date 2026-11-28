"""Charles Schwab CSV importers for beangulp.

Schwab exports one transaction history per account, in one of two shapes:

- `BrokerageImporter` reads a brokerage account's history, one row per
  line.
- `EacImporter` reads an Equity Award Center history, where vested shares
  arrive and are sold or moved on. A row can carry detail rows below it.

Both identify a file by its header and book everything in USD. Neither file
carries a balance. The caller names every account, see `BrokerageAccounts`
and `EacAccounts`.

An EAC export restates its older rows at the share scale of its export
date, after any split since. `EacImporter` books each row at the scale of
its own day instead, and the `splits` hook books the splits in between.
"""

import csv
import datetime
import decimal
import io
import logging
import re
from collections.abc import Mapping
from typing import NamedTuple

import beangulp
from beancount.core import amount, data, flags, position
from beangulp import exceptions

from ... import csvfile, stock_history, text
from . import CATEGORY_SOURCE_STATEMENT, META_BANK_TYPE, UNCATEGORIZED, identity, qif

# The security that a cash row is about, such as the one paying a dividend.
META_SYMBOL = "symbol"

_CURRENCY = "USD"
_CENT = decimal.Decimal("0.01")
_DATE_FORMATS = ("%m/%d/%Y", "%Y/%m/%d")

# Column keys after `_key`, which makes both EAC spellings of a name equal.
_ACTION = "action"
_AMOUNT = "amount"
_DATE = "date"
_DESCRIPTION = "description"
_FEES = "feesandcommissions"
_FEES_AND_COMM = "feesandcomm"
_PRICE = "price"
_QUANTITY = "quantity"
_SALE_PRICE = "saleprice"
_SHARES = "shares"
_SYMBOL = "symbol"
_VEST_DATE = "vestdate"
_VEST_FMV = "vestfairmarketvalue"

_BROKERAGE_COLS = {
    _ACTION,
    _AMOUNT,
    _DATE,
    _DESCRIPTION,
    _FEES_AND_COMM,
    _PRICE,
    _QUANTITY,
    _SYMBOL,
}
_EAC_COLS = {_ACTION, _AMOUNT, _DATE, _DESCRIPTION, _FEES, _QUANTITY, _SYMBOL}

# The first column of a detail header in the older EAC layout, which repeats
# that header above each row's details.
_DETAIL_HEADS = {"awarddate", "type"}

# The first line of the older EAC layout names the time of the export.
_AS_OF = re.compile(r"as of\b.*?(\d{2}/\d{2}/\d{4})")

# The cells that a split multiplies, and the ones it divides.
_SHARE_KEYS = (_QUANTITY, _SHARES)
_PRICE_KEYS = (_SALE_PRICE, _VEST_FMV)

# The footer of the older brokerage layout.
_TOTAL_ROW = "Transactions Total"

_DEPOSIT = "Deposit"
_JOURNAL = "Journal"
_SALE = "Sale"

# Cash actions that book to a known account. The rest are the one side of a
# transfer, so they stay uncategorized for the transfer matcher.
_BROKERAGE_CONTRA = {
    "Credit Interest": "interest",
    "NRA Tax Adj": "withholding_tax",
    "Qualified Dividend": "dividends",
    "Service Fee": "fees",
}
_EAC_CONTRA = {
    "Dividend": "dividends",
    "Tax Withholding": "withholding_tax",
}

logger = logging.getLogger(__name__)


class BrokerageAccounts(NamedTuple):
    """Where a brokerage account's rows book."""

    cash: str
    withholding_tax: str
    dividends: str = "Income:Schwab:Dividends"
    fees: str = "Expenses:Schwab:Fees"
    interest: str = "Income:Schwab:Interest"


class EacAccounts(NamedTuple):
    """Where an Equity Award Center account's rows book."""

    cash: str
    securities: str
    # The other side of a vest: The income that the shares arrived as.
    vest: str
    withholding_tax: str
    dividends: str = "Income:Schwab:Dividends"
    fees: str = "Expenses:Schwab:Fees"
    pnl: str = "Income:Schwab:PnL"


class _Group(NamedTuple):
    """One EAC row and the detail rows below it."""

    row: dict[str, str]
    details: list[dict[str, str]]


def _key(name: str) -> str:
    """Returns a column key: `Vest FMV` and `VestFairMarketValue` match."""
    key = re.sub(r"[^a-z0-9]", "", name.lower().replace("&", "and"))
    return key.replace("fmv", "fairmarketvalue")


def _table(filepath: str) -> tuple[list[str], list[list[str]]]:
    """Returns the header as keys, and the rows below it. Drops a preamble."""
    rows = list(csv.reader(io.StringIO(csvfile.read_text(filepath))))
    for index, row in enumerate(rows):
        if row and row[0] == "Date":
            return [_key(col) for col in row], rows[index + 1 :]
    return [], []


def _identify(filepath: str, required: set[str]) -> bool:
    if not filepath.lower().endswith(".csv"):
        return False
    try:
        header, _rows = _table(filepath)
    except (OSError, UnicodeDecodeError, csv.Error):
        return False
    return required <= set(header)


def _date(value: str) -> datetime.date:
    # A late row reads "<posted> as of <effective>". The other account of a
    # transfer books it on the posted day.
    value = value.split(" as of ")[0]
    for date_format in _DATE_FORMATS:
        try:
            return datetime.datetime.strptime(value, date_format).date()
        except ValueError:
            pass
    raise exceptions.Error(f"Unknown Schwab date format: {value!r}")


def _number(value: str | None) -> decimal.Decimal | None:
    """Returns `$1,234.56` or `-$1.00` as a number, None for an empty cell."""
    cleaned = (value or "").replace("$", "").replace(",", "").strip()
    return decimal.Decimal(cleaned) if cleaned else None


def _commodity(symbol: str) -> str:
    if not re.fullmatch(f"(?:{amount.CURRENCY_RE})", symbol):
        raise exceptions.Error(f"Schwab symbol {symbol!r} is no legal commodity name")
    return symbol


def _posting(
    account: str,
    units: amount.Amount | None,
    cost: position.Cost | position.CostSpec | None = None,
    price: amount.Amount | None = None,
) -> data.Posting:
    return data.Posting(account, units, cost, price, None, None)


def _usd(number: decimal.Decimal) -> amount.Amount:
    return amount.Amount(number, _CURRENCY)


def _narration(row: dict[str, str]) -> str:
    return text.normalize_text(row.get(_DESCRIPTION)) or row[_ACTION]


def _cash_meta(meta: data.Meta, row: dict[str, str]) -> data.Meta:
    meta = {**meta, META_BANK_TYPE: row[_ACTION]}
    if row.get(_SYMBOL):
        meta[META_SYMBOL] = row[_SYMBOL]
    return meta


def _cash_transaction(
    meta: data.Meta,
    date: datetime.date,
    row: dict[str, str],
    cash: str,
    contra: str | None,
) -> data.Transaction:
    """Returns a cash row against `contra`, `UNCATEGORIZED` if None."""
    number = _number(row.get(_AMOUNT))
    if number is None:
        raise exceptions.Error(f"Schwab {row[_ACTION]} on {date} has no amount")
    meta = _cash_meta(meta, row)
    if contra:
        meta[qif.META_CATEGORY_SOURCE] = CATEGORY_SOURCE_STATEMENT
    postings = [
        _posting(cash, _usd(number)),
        _posting(contra or UNCATEGORIZED, _usd(-number) if contra else None),
    ]
    return data.Transaction(
        meta,
        date,
        flags.FLAG_OKAY if contra else flags.FLAG_WARNING,
        None,
        _narration(row),
        data.EMPTY_SET,
        data.EMPTY_SET,
        postings,
    )


def _id_fields(kind: str, date: datetime.date, row: dict[str, str]) -> identity.IdFields:
    # An EAC share row has no amount, so its quantity takes the clear field.
    number = _number(row.get(_AMOUNT))
    if number is None:
        number = _number(row.get(_QUANTITY)) or decimal.Decimal(0)
    return identity.IdFields(
        str(date),
        identity.canonical_amount(number),
        (kind, row[_ACTION], row.get(_SYMBOL, ""), row.get(_DESCRIPTION, "")),
    )


class BrokerageImporter(beangulp.Importer):
    """A Schwab brokerage account's transaction history CSV.

    Reads both layouts: The older one with a preamble line, a trailing comma
    and a totals footer, and the newer plain one. A row books against the
    account its action names, or stays uncategorized as one side of a
    transfer. A trade books its cash only, so the shares of a security
    bought there are not tracked. A row of shares with no amount, such as a
    transfer of shares in or out, is skipped and logged.
    """

    def __init__(self, accounts: BrokerageAccounts):
        self._accounts = accounts

    def identify(self, filepath: str) -> bool:
        return _identify(filepath, _BROKERAGE_COLS)

    def account(self, filepath: str) -> data.Account:
        return self._accounts.cash

    def extract(self, filepath: str, existing: data.Entries) -> data.Entries:
        header, raw = _table(filepath)
        rows = [
            dict(zip(header, row))
            for row in raw
            if row and row[0] and not row[0].startswith(_TOTAL_ROW)
        ]
        for row in rows:
            if row[_QUANTITY] and not row[_AMOUNT]:
                logger.info(
                    "Skipped %s %s %s on %s, which moves no cash.",
                    *(row[key] for key in (_ACTION, _QUANTITY, _SYMBOL, _DATE)),
                )
        rows = [row for row in rows if not row[_QUANTITY] or row[_AMOUNT]]
        dates = [_date(row[_DATE]) for row in rows]
        ids = identity.import_ids(
            [_id_fields("brokerage", date, row) for date, row in zip(dates, rows)]
        )
        meta = data.new_metadata(filepath, 0)
        entries: data.Entries = []
        for date, row, import_id in zip(dates, rows, ids):
            attr = _BROKERAGE_CONTRA.get(row[_ACTION])
            contra = getattr(self._accounts, attr) if attr else None
            entry_meta = {**meta, identity.META_KEY: import_id}
            entries.append(_cash_transaction(entry_meta, date, row, self._accounts.cash, contra))
        return entries

    def deduplicate(self, entries: data.Entries, existing: data.Entries) -> None:
        identity.mark_duplicates(entries, existing)


def _groups(header: list[str], raw: list[list[str]]) -> list[_Group]:
    """Returns each EAC row with its details, in either layout."""
    # A detail row leaves the first column empty. The older layout gives each
    # group of details a header of its own. The newer one pads the details to
    # the main header's width, so the main header names their columns too.
    detail_header = header
    groups: list[_Group] = []
    for row in raw:
        if not any(row):
            continue
        if row[0]:
            groups.append(_Group(dict(zip(header, row)), []))
        elif len(row) > 1 and _key(row[1]) in _DETAIL_HEADS:
            detail_header = [_key(col) for col in row]
        elif groups:
            groups[-1].details.append(dict(zip(detail_header, row)))
    return groups


def _as_of(filepath: str) -> datetime.date | None:
    """Returns the export date that the older layout names in its first line."""
    first = csvfile.read_text(filepath).partition("\n")[0]
    match = _AS_OF.search(first)
    return _date(match.group(1)) if match else None


def _priced(group: _Group) -> tuple[datetime.date, decimal.Decimal] | None:
    """Returns a price of the row's shares and its day, if the row has one."""
    row = group.row
    for detail in group.details:
        if row[_ACTION] == _DEPOSIT and _number(detail.get(_VEST_FMV)):
            day = _date(detail[_VEST_DATE]) if detail.get(_VEST_DATE) else _date(row[_DATE])
            return day, _number(detail[_VEST_FMV])
        if row[_ACTION] == _SALE and _number(detail.get(_SALE_PRICE)):
            return _date(row[_DATE]), _number(detail[_SALE_PRICE])
    return None


def _rescaled(values: dict[str, str], factor: decimal.Decimal) -> dict[str, str]:
    """Returns a row with its shares divided and its prices multiplied."""
    result = dict(values)
    for keys, op in (
        (_SHARE_KEYS, decimal.Decimal.__truediv__),
        (_PRICE_KEYS, decimal.Decimal.__mul__),
    ):
        for key in keys:
            number = _number(values.get(key))
            if number is not None:
                result[key] = str(op(number, factor))
    return result


def _lot_spec(detail: dict[str, str]) -> position.CostSpec:
    """Returns the spec that picks a detail row's lot by its vest date."""
    # The vest date rather than the FMV, since Schwab restates the FMV of a
    # past vest after a split, while the date stays put. Lots of one date
    # share a cost, so whichever one booking picks gives the same gain.
    vest_date = detail.get(_VEST_DATE)
    date = _date(vest_date) if vest_date else None
    return position.CostSpec(None, None, _CURRENCY, date, None, False)


def _price(detail: dict[str, str]) -> amount.Amount | None:
    price = _number(detail.get(_SALE_PRICE))
    return _usd(price) if price is not None else None


class EacImporter(beangulp.Importer):
    """A Schwab Equity Award Center transaction history CSV.

    Reads both layouts: The older one, where each row's details follow under
    a header of their own, and the newer one with a single wide header.

    Each row books at the share scale of its own day. A price check finds
    the factor that the export restated a row by: The row's vest FMV or sale
    price against the close as traded that day, from `histories`. A row
    with no price takes the factor of the splits up to the export date, which
    the older layout names. The newer one does not, so its newest row stands
    in. A row whose price fits no factor is booked at that export scale too, and
    logged. A price that contradicts a named export date is logged too.

    A vest deposits shares at cost, the vest FMV, against `vest`. A sale
    closes the lots its details name, by vest date, and leaves the gain to
    `pnl`. A journal moves cash or shares out of the account, and stays
    uncategorized for the transfer matcher.

    Open the securities account `"FIFO"`: Lots of one vest date are told
    apart by nothing else.
    """

    def __init__(self, accounts: EacAccounts, histories: Mapping[str, stock_history.History]):
        """`histories` is what `stock_history.load` returns."""
        self._accounts = accounts
        self._histories = histories

    def identify(self, filepath: str) -> bool:
        return _identify(filepath, _EAC_COLS)

    def account(self, filepath: str) -> data.Account:
        return self._accounts.cash

    def extract(self, filepath: str, existing: data.Entries) -> data.Entries:
        groups = _groups(*_table(filepath))
        dates = [_date(group.row[_DATE]) for group in groups]
        symbols = {group.row.get(_SYMBOL, "") for group in groups} - {""}
        for symbol in sorted(symbols - set(self._histories)):
            logger.warning(
                "Schwab %s: No stock history cached. Rows are booked as exported, "
                "across any split. Run fetch-stocks first.",
                symbol,
            )
        named = _as_of(filepath)
        as_of = named or self._export_day(groups, dates)
        groups = [self._own_scale(group, date, as_of, named) for date, group in zip(dates, groups)]
        ids = identity.import_ids(
            [_id_fields("eac", date, group.row) for date, group in zip(dates, groups)]
        )
        meta = data.new_metadata(filepath, 0)
        entries: data.Entries = []
        for date, group, import_id in zip(dates, groups, ids):
            entry_meta = {**meta, identity.META_KEY: import_id}
            entries.append(self._transaction(entry_meta, date, group))
        # Shares have to arrive before they can leave on the same day, and the
        # export lists the newest row first.
        entries.sort(key=lambda entry: (entry.date, entry.meta[META_BANK_TYPE] != _DEPOSIT))
        return entries

    def deduplicate(self, entries: data.Entries, existing: data.Entries) -> None:
        identity.mark_duplicates(entries, existing)

    def _export_day(self, groups: list[_Group], dates: list[datetime.date]) -> datetime.date:
        """Returns the newest row date, or a later split that a price shows."""
        result = max(dates, default=datetime.date.min)
        # A priced row restated through a split proves the export came after it.
        for group in groups:
            history = self._histories.get(group.row.get(_SYMBOL, ""))
            priced = _priced(group)
            if history is None or priced is None:
                continue
            found = stock_history.scale(history, *priced)
            for split in stock_history.visible_splits(history):
                if (
                    split.date > priced[0]
                    and stock_history.factor(history, priced[0], split.date) == found
                ):
                    result = max(result, split.date)
        return result

    def _own_scale(
        self,
        group: _Group,
        date: datetime.date,
        as_of: datetime.date,
        named: datetime.date | None,
    ) -> _Group:
        """Returns the row and its details at the share scale of `date`."""
        symbol = group.row.get(_SYMBOL, "")
        history = self._histories.get(symbol)
        if history is None:
            return group
        expected = stock_history.factor(history, date, as_of)
        priced = _priced(group)
        found = stock_history.scale(history, *priced) if priced else expected
        if found is None:
            logger.warning(
                "Schwab %s %s on %s: The price fits no split scale, or no close is cached "
                "near that day. Booking it at x%s.",
                group.row[_ACTION],
                symbol,
                date,
                expected,
            )
            found = expected
        elif named is not None and found != expected:
            logger.warning(
                "Schwab %s %s on %s: The price says x%s, the export date x%s. Taking the price.",
                group.row[_ACTION],
                symbol,
                date,
                found,
                expected,
            )
        if found == 1:
            return group
        return _Group(
            _rescaled(group.row, found), [_rescaled(detail, found) for detail in group.details]
        )

    def _transaction(self, meta: data.Meta, date: datetime.date, group: _Group) -> data.Transaction:
        row = group.row
        action = row[_ACTION]
        if action == _DEPOSIT:
            return self._vest(meta, date, group)
        if action == _SALE:
            return self._sale(meta, date, group)
        if action == _JOURNAL and _number(row.get(_AMOUNT)) is None:
            return self._share_transfer(meta, date, group)
        attr = _EAC_CONTRA.get(action)
        contra = getattr(self._accounts, attr) if attr else None
        return _cash_transaction(meta, date, row, self._accounts.cash, contra)

    def _vest(self, meta: data.Meta, date: datetime.date, group: _Group) -> data.Transaction:
        """Shares arrive at their vest FMV, as income."""
        # The deposit row states the share count, its one detail row the vest
        # date and FMV. The details carry no share count, so a deposit of
        # several vests could not be split between them.
        row = group.row
        vests = [detail for detail in group.details if detail.get(_VEST_FMV)]
        quantity = _number(row.get(_QUANTITY))
        if len(vests) != 1 or quantity is None:
            raise exceptions.Error(
                f"Schwab deposit on {date} needs a quantity and one detail row with "
                f"a vest FMV, it has {len(vests)}"
            )
        (vest,) = vests
        fmv = _number(vest[_VEST_FMV])
        vest_date = _date(vest[_VEST_DATE]) if vest.get(_VEST_DATE) else date
        commodity = _commodity(row[_SYMBOL])
        postings = [
            _posting(
                self._accounts.securities,
                amount.Amount(quantity, commodity),
                cost=position.Cost(fmv, _CURRENCY, vest_date, None),
            ),
            _posting(self._accounts.vest, _usd(-(quantity * fmv).quantize(_CENT))),
        ]
        meta = {
            **meta,
            META_BANK_TYPE: _DEPOSIT,
            qif.META_CATEGORY_SOURCE: CATEGORY_SOURCE_STATEMENT,
        }
        return data.Transaction(
            meta,
            date,
            flags.FLAG_OKAY,
            None,
            _narration(row),
            data.EMPTY_SET,
            data.EMPTY_SET,
            postings,
        )

    def _sale(self, meta: data.Meta, date: datetime.date, group: _Group) -> data.Transaction:
        """Shares leave at cost, net proceeds arrive, the gain goes to `pnl`."""
        # The amount is the gross proceeds less the fees.
        row = group.row
        accounts = self._accounts
        proceeds = _number(row.get(_AMOUNT))
        if proceeds is None:
            raise exceptions.Error(f"Schwab sale on {date} has no amount")
        postings = self._lots_out(date, group)
        fees = _number(row.get(_FEES))
        if fees:
            postings.append(_posting(accounts.fees, _usd(fees)))
        postings.append(_posting(accounts.cash, _usd(proceeds)))
        postings.append(_posting(accounts.pnl, None))
        meta = {
            **meta,
            META_BANK_TYPE: _SALE,
            qif.META_CATEGORY_SOURCE: CATEGORY_SOURCE_STATEMENT,
        }
        return data.Transaction(
            meta,
            date,
            flags.FLAG_OKAY,
            None,
            _narration(row),
            data.EMPTY_SET,
            data.EMPTY_SET,
            postings,
        )

    def _share_transfer(
        self, meta: data.Meta, date: datetime.date, group: _Group
    ) -> data.Transaction:
        """Shares leave for another account, at the cost they were held at."""
        # No cash moves, so the uncategorized side takes the shares' cost in
        # USD. The transfer matcher or a person books it on to the receiving
        # account, where the lots open again.
        postings = self._lots_out(date, group)
        postings.append(_posting(UNCATEGORIZED, None))
        return data.Transaction(
            {**meta, META_BANK_TYPE: _JOURNAL},
            date,
            flags.FLAG_WARNING,
            None,
            _narration(group.row),
            data.EMPTY_SET,
            data.EMPTY_SET,
            postings,
        )

    def _lots_out(self, date: datetime.date, group: _Group) -> list[data.Posting]:
        """Returns one reducing posting per lot the details name."""
        # EAC quantities are unsigned. A sale or a journal only ever takes
        # shares out. A detail row of zero shares names a lot the row left
        # alone.
        row = group.row
        commodity = _commodity(row[_SYMBOL])
        quantity = _number(row.get(_QUANTITY))
        if quantity is None:
            raise exceptions.Error(f"Schwab {row[_ACTION]} on {date} has no quantity")
        lots = [detail for detail in group.details if _number(detail.get(_SHARES))]
        if sum((_number(lot[_SHARES]) for lot in lots), decimal.Decimal(0)) != quantity:
            if lots:
                logger.warning(
                    "Schwab %s on %s: The lots do not add up to %s shares. Letting booking choose.",
                    row[_ACTION],
                    date,
                    quantity,
                )
            spec = position.CostSpec(None, None, _CURRENCY, None, None, False)
            return [_posting(self._accounts.securities, amount.Amount(-quantity, commodity), spec)]
        return [
            _posting(
                self._accounts.securities,
                amount.Amount(-_number(lot[_SHARES]), commodity),
                _lot_spec(lot),
                _price(lot),
            )
            for lot in lots
        ]

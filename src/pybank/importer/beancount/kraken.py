"""Kraken ledger CSV importer for beangulp.

Kraken's ledger export has one row per balance change. It covers all coins
and currencies of an account. Kraken's trades export repeats part of it and
is not read. Call `Importer` with the accounts.

Kraken has several codes for one coin. Examples are a legacy code such as
`XETH` and a code per staking product such as `DOT28.S`. All book as one coin.
"""

import csv
import datetime
import decimal
import logging
import re
from collections.abc import Mapping
from typing import NamedTuple

import beangulp
from beancount.core import amount, data, flags, position
from beangulp import exceptions

from ... import csvfile, stock_history
from . import CATEGORY_SOURCE_STATEMENT, META_BANK_TYPE, UNCATEGORIZED, identity, qif

_REQUIRED_COLS = {
    "amount",
    "asset",
    "balance",
    "fee",
    "refid",
    "subtype",
    "time",
    "txid",
    "type",
}

# The tail that a product adds to a coin, such as `.S`, `28.S` or `.HOLD`.
_PRODUCT_SUFFIX = re.compile(r"\d*\.[A-Z]+$")

# Codes that differ from the usual name. Newer coins may start with X or Z
# too. The prefix alone does not tell.
_RENAMED = {
    "ETH2": "ETH",
    "XBT": "BTC",
    "XETC": "ETC",
    "XETH": "ETH",
    "XLTC": "LTC",
    "XMLN": "MLN",
    "XREP": "REP",
    "XXBT": "BTC",
    "XXDG": "DOGE",
    "XXLM": "XLM",
    "XXMR": "XMR",
    "XXRP": "XRP",
    "XZEC": "ZEC",
    "ZAUD": "AUD",
    "ZCAD": "CAD",
    "ZEUR": "EUR",
    "ZGBP": "GBP",
    "ZJPY": "JPY",
    "ZUSD": "USD",
}

_FIAT = {"AED", "AUD", "CAD", "CHF", "EUR", "GBP", "JPY", "USD"}

# Rows that move a coin between products of one account. Each has a twin with
# the opposite amount.
_INTERNAL = {
    ("earn", "allocation"),
    ("earn", "autoallocation"),
    ("earn", "deallocation"),
    ("earn", "migration"),
    ("transfer", "spotfromstaking"),
    ("transfer", "spottostaking"),
    ("transfer", "stakingfromspot"),
    ("transfer", "stakingtospot"),
}
_REWARDS = {("earn", "reward"), ("staking", "")}
_TRADE = "trade"

# The cost currency of a coin with no price, or of lots from an older file.
_DEFAULT_CURRENCY = "USD"

# The digits kept of a computed price. The rest is noise of the division.
_PRICE_CONTEXT = decimal.Context(prec=10)

# Separates the fee's import ID from its row's.
_FEE_ID_MARKER = "fee"

logger = logging.getLogger(__name__)


class Accounts(NamedTuple):
    cash: str
    coins: str
    fees: str = "Expenses:Kraken:Fees"
    pnl: str = "Income:Kraken:PnL"
    rewards: str = "Income:Kraken:Rewards"


class _Row(NamedTuple):
    amount: decimal.Decimal
    commodity: str
    fee: decimal.Decimal
    refid: str
    subtype: str
    time: str
    txid: str
    type: str
    usd_value: decimal.Decimal

    @property
    def date(self) -> datetime.date:
        return datetime.date.fromisoformat(self.time[:10])

    @property
    def is_fiat(self) -> bool:
        return self.commodity in _FIAT

    @property
    def kind(self) -> tuple[str, str]:
        return self.type, self.subtype

    @property
    def net(self) -> decimal.Decimal:
        return self.amount - self.fee

    @property
    def usd_price(self) -> decimal.Decimal | None:
        """Returns the price of one coin by Kraken's own USD value, if any."""
        if self.amount and self.usd_value:
            return _PRICE_CONTEXT.divide(self.usd_value, self.amount)
        return None


class _Lot(NamedTuple):
    cost: position.Cost
    number: decimal.Decimal


class _Lots:
    """The coins that a file shows arriving and that have not left yet."""

    def __init__(self):
        self._open: dict[str, list[_Lot]] = {}

    def add(self, commodity: str, lot: _Lot) -> None:
        self._open.setdefault(commodity, []).append(lot)

    def take(self, commodity: str, number: decimal.Decimal) -> list[_Lot]:
        """Closes the oldest lots, up to `number` coins, and returns them."""
        taken = []
        lots = self._open.get(commodity, [])
        while number and lots:
            lot = lots.pop(0)
            part = min(number, lot.number)
            taken.append(lot._replace(number=part))
            number -= part
            if part < lot.number:
                lots.insert(0, lot._replace(number=lot.number - part))
        return taken


def _commodity(asset: str) -> str:
    """Returns the usual name of the coin or currency behind a Kraken code."""
    name = _PRODUCT_SUFFIX.sub("", asset)
    return _RENAMED.get(name, name)


def _read(filepath: str) -> list[_Row]:
    """Returns the booked rows, oldest first."""
    rows = [
        _Row(
            amount=decimal.Decimal(row["amount"]),
            commodity=_commodity(row["asset"]),
            fee=decimal.Decimal(row["fee"]),
            refid=row["refid"],
            subtype=row["subtype"],
            time=row["time"],
            txid=row["txid"],
            type=row["type"],
            # Older exports lack this column.
            usd_value=decimal.Decimal(row.get("amountusd") or 0),
        )
        for row in csv.DictReader(csvfile.read_text(filepath).splitlines())
        # A row without an ID is still pending. Once booked, it comes again.
        if row["txid"]
    ]
    return sorted(rows, key=lambda row: row.time)


def _id_fields(date: datetime.date, number: decimal.Decimal, *hashed: str) -> identity.IdFields:
    return identity.IdFields(str(date), identity.canonical_amount(number), ("kraken", *hashed))


def _transaction(
    row: _Row, narration: str, postings: list[data.Posting], booked: bool = True
) -> data.Transaction:
    meta = {META_BANK_TYPE: ":".join(filter(None, row.kind))}
    if booked:
        meta[qif.META_CATEGORY_SOURCE] = CATEGORY_SOURCE_STATEMENT
    return data.Transaction(
        meta,
        row.date,
        flags.FLAG_OKAY if booked else flags.FLAG_WARNING,
        None,
        narration,
        data.EMPTY_SET,
        data.EMPTY_SET,
        postings,
    )


def _posting(
    account: str,
    units: amount.Amount | None,
    cost: position.Cost | position.CostSpec | None = None,
    price: amount.Amount | None = None,
) -> data.Posting:
    return data.Posting(account, units, cost, price, None, None)


class Importer(beangulp.Importer):
    """Importer for Kraken ledger CSVs.

    A trade books at its price, with the fee apart. A sale closes the oldest
    lots. Its gain goes to `pnl`. A reward is income at the coin's price, net
    of Kraken's share. Both sides of a move between Kraken's own products are
    left out.

    Every other row, such as a deposit, stays uncategorized for the transfer
    matcher or a person. A coin that arrives this way takes its price as its
    cost. A coin that leaves takes its lots' cost with it.

    The price comes from the row's `amountusd`. Without that value it is the
    day's close from `histories`. A coin with neither costs zero. A warning
    says so.

    The importer books no balance assertions. Each row states the balance of
    its own product, such as `DOT28.S`. Several products book as one coin. A
    file also lists only the products that changed.

    Import one export that goes back to the first row. A coin that leaves needs
    the cost currency of its lots. Lots from another file count as USD. A load
    error shows where that is wrong.

    Open the coins account `"FIFO"`.
    """

    def __init__(self, accounts: Accounts, histories: Mapping[str, stock_history.History]):
        """Takes `histories` from `stock_history.load`."""
        self._accounts = accounts
        self._histories = histories

    def identify(self, filepath: str) -> bool:
        if not filepath.lower().endswith(".csv"):
            return False
        try:
            header = csvfile.read_text(filepath).partition("\n")[0]
            return _REQUIRED_COLS <= set(next(csv.reader([header]), []))
        except (OSError, UnicodeDecodeError, csv.Error):
            return False

    def account(self, filepath: str) -> data.Account:
        return self._accounts.coins

    def extract(self, filepath: str, existing: data.Entries) -> data.Entries:
        rows = _read(filepath)
        lots = _Lots()
        trades: dict[str, list[_Row]] = {}
        for row in rows:
            if row.type == _TRADE:
                trades.setdefault(row.refid, []).append(row)

        built: list[tuple[identity.IdFields, data.Transaction]] = []
        for row in rows:
            if row.type == _TRADE:
                # The first row books the trade for both.
                legs = trades.pop(row.refid, None)
                if legs:
                    lowest = min(leg.amount for leg in legs)
                    fields = _id_fields(row.date, lowest, row.refid)
                    built.append((fields, self._trade(legs, lots)))
            elif row.kind in _REWARDS:
                # Kraken's share can take up all of a tiny reward.
                if row.net:
                    fields = _id_fields(row.date, row.net, row.txid)
                    built.append((fields, self._reward(row, lots)))
            elif row.kind not in _INTERNAL:
                if row.amount:
                    fields = _id_fields(row.date, row.amount, row.txid)
                    built.append((fields, self._move(row, lots)))
                if row.fee:
                    fields = _id_fields(row.date, -row.fee, row.txid, _FEE_ID_MARKER)
                    built.append((fields, self._fee(row, lots)))

        ids = identity.import_ids([fields for fields, _ in built])
        meta = data.new_metadata(filepath, 0)
        return [
            txn._replace(meta={**meta, identity.META_KEY: import_id, **txn.meta})
            for import_id, (_, txn) in zip(ids, built)
        ]

    def deduplicate(self, entries: data.Entries, existing: data.Entries) -> None:
        identity.mark_duplicates(entries, existing)

    def _trade(self, rows: list[_Row], lots: _Lots) -> data.Transaction:
        bought = [row for row in rows if row.amount > 0]
        sold = [row for row in rows if row.amount < 0]
        if len(bought) != 1 or len(sold) != 1:
            raise exceptions.Error(
                f"Kraken trade {rows[0].refid} needs one row in and one out, "
                f"it has {len(bought)} and {len(sold)}"
            )
        (into,), (out,) = bought, sold
        accounts = self._accounts
        into_units = amount.Amount(into.net, into.commodity)
        # Between two currencies, the price ties the two sides together.
        rate = None
        if into.is_fiat and out.is_fiat:
            rate = amount.Amount(-out.amount / into.amount, out.commodity)

        if into.is_fiat:
            postings = [_posting(accounts.cash, into_units, price=rate)]
        elif out.is_fiat:
            unit_cost = -out.amount / into.net
            cost = position.Cost(unit_cost, out.commodity, into.date, None)
            postings = [self._coins_in(into_units, cost, lots)]
        else:
            postings = self._holding(into, into.net, lots)

        if into.commodity == _DEFAULT_CURRENCY and not out.is_fiat:
            price = amount.Amount(into.amount / -out.net, into.commodity)
            postings += self._coins_out(out.commodity, -out.net, price, lots)
        else:
            postings += self._holding(out, out.net, lots)

        # A fee in a coin is part of what that coin cost or brought in.
        for row in (into, out):
            if row.is_fiat and row.fee:
                fee = amount.Amount(row.fee, row.commodity)
                postings.append(_posting(accounts.fees, fee, price=rate if row is into else None))
        if not out.is_fiat:
            postings.append(_posting(accounts.pnl, None))
        return _transaction(into, f"Trade {out.commodity} for {into.commodity}", postings)

    def _reward(self, row: _Row, lots: _Lots) -> data.Transaction:
        return _transaction(
            row,
            f"Reward {row.commodity}",
            [*self._holding(row, row.net, lots), _posting(self._accounts.rewards, None)],
        )

    def _move(self, row: _Row, lots: _Lots) -> data.Transaction:
        """Books a row whose other side is not in the file."""
        return _transaction(
            row,
            f"{row.type.capitalize()} {row.commodity}",
            [*self._holding(row, row.amount, lots), _posting(UNCATEGORIZED, None)],
            booked=False,
        )

    def _fee(self, row: _Row, lots: _Lots) -> data.Transaction:
        # A transaction of its own lets the transfer matcher pair the row by
        # the amount that the other side sees.
        return _transaction(
            row,
            f"Fee: {row.type.capitalize()} {row.commodity}",
            [*self._holding(row, -row.fee, lots), _posting(self._accounts.fees, None)],
        )

    def _holding(self, row: _Row, number: decimal.Decimal, lots: _Lots) -> list[data.Posting]:
        """Returns the postings that change the row's balance by `number`."""
        units = amount.Amount(number, row.commodity)
        if row.is_fiat:
            return [_posting(self._accounts.cash, units)]
        price = self._price(row)
        if number < 0:
            return self._coins_out(row.commodity, -number, price, lots)
        return [self._coins_in(units, position.Cost(*price, row.date, None), lots)]

    def _coins_in(self, units: amount.Amount, cost: position.Cost, lots: _Lots) -> data.Posting:
        lots.add(units.currency, _Lot(cost=cost, number=units.number))
        return _posting(self._accounts.coins, units, cost)

    def _coins_out(
        self, commodity: str, number: decimal.Decimal, price: amount.Amount, lots: _Lots
    ) -> list[data.Posting]:
        # Booking needs the cost currency of the lots. Beancount prints a cost
        # of only a currency as `{}`. A price or the full cost can give it.
        # The price is short and fits lots of any cost. The full cost is only
        # for lots in another currency.
        coins = self._accounts.coins
        postings = []
        for lot in lots.take(commodity, number):
            if lot.cost.currency != price.currency:
                spec = position.CostSpec(
                    lot.cost.number, None, lot.cost.currency, lot.cost.date, None, False
                )
                postings.append(_posting(coins, amount.Amount(-lot.number, commodity), spec))
                number -= lot.number
        if number:
            spec = position.CostSpec(None, None, None, None, None, False)
            postings.append(_posting(coins, amount.Amount(-number, commodity), spec, price))
        return postings

    def _price(self, row: _Row) -> amount.Amount:
        """Returns the coin's price, or zero if neither source has one."""
        # Kraken knows coins and days that Yahoo has no close for.
        if row.usd_price:
            return amount.Amount(row.usd_price, "USD")
        history = self._histories.get(row.commodity)
        # Without a declared ticker, `fetch-stocks` takes the commodity's name.
        # Yahoo may list an unrelated stock or fund under it.
        if history and history.ticker != row.commodity:
            close = stock_history.close(history, row.date)
            # The cache rounds a tiny price to zero.
            if close:
                return amount.Amount(close, history.currency)
        logger.warning(
            "Kraken %s %s on %s: No price near that day. It counts as zero. "
            "Declare the coin's Yahoo ticker, such as "
            'price: "USD:yahoo/%s-USD". Then run fetch-stocks.',
            row.type,
            row.commodity,
            row.date,
            row.commodity,
        )
        return amount.Amount(decimal.Decimal(0), _DEFAULT_CURRENCY)

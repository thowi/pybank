"""The split and price history of the stocks in a ledger, cached in a file.

A history holds the splits of one stock and its daily closes as traded on
each day, before any later split. Importers read the cache file and never go
to the network, so an import gives the same result each run.

- `held_symbols` names the stocks of a ledger and their Yahoo tickers.
- `fetch` gets the history of one ticker from Yahoo Finance.
- `refresh` fetches the history of each ticker into a cache.
- `load` and `save` read and write the cache file.
- `close` gives the close of a day.
- `visible_splits`, `factor` and `scale` tell the scale that a price is at.
"""

import datetime
import decimal
import json
import pathlib
from typing import Any, NamedTuple

from beancount.core import data
from beanprice import price
from beanprice.sources import yahoo

_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"

# Yahoo sends floats, which carry noise past the 4th decimal.
_PLACES = decimal.Decimal("1e-4")

_TIMEOUT_SECONDS = 30

# How far a price may stray from the close it is checked against. A split
# with a ratio inside this band cannot be told from a day's price spread.
_TOLERANCE = decimal.Decimal("1.25")

# How many days back a search looks for a close, to step over holidays.
_CLOSE_DAYS = 7


class Split(NamedTuple):
    """A split: From `date` on, `denominator` old shares are `numerator` new."""

    # The cache file stores a split as this tuple, so the order is load-bearing.
    date: datetime.date
    numerator: int
    denominator: int

    @property
    def ratio(self) -> decimal.Decimal:
        return decimal.Decimal(self.numerator) / decimal.Decimal(self.denominator)


class History(NamedTuple):
    closes: dict[datetime.date, decimal.Decimal]
    currency: str
    splits: list[Split]
    ticker: str


def held_symbols(entries: data.Entries) -> dict[str, str]:
    """Maps each commodity held at cost to its Yahoo ticker.

    The ticker is the commodity name, unless the commodity declares a Yahoo
    source in bean-price's `price` metadata, such as `"USD:yahoo/ABC.SW"`. A
    commodity priced by other sources only, such as a currency, is left out.
    """
    held = {
        posting.units.currency
        for entry in entries
        if isinstance(entry, data.Transaction)
        for posting in entry.postings
        if isinstance(posting.cost, data.Cost)
    }
    tickers = {symbol: symbol for symbol in held}
    for entry in entries:
        if isinstance(entry, data.Commodity) and entry.currency in held and "price" in entry.meta:
            groups = price.parse_source_map(entry.meta["price"]).values()
            # bean-price tries the sources in order, so the first one wins.
            found = [s.symbol for group in groups for s in group if s.module is yahoo]
            if found:
                tickers[entry.currency] = found[0]
            else:
                del tickers[entry.currency]
    return tickers


def fetch(session: Any, ticker: str) -> History:
    """Returns the full daily history of `ticker`.

    `session` is a session of bean-price's Yahoo source, which carries the
    cookies Yahoo asks for.
    """
    params = {"events": "split", "interval": "1d", "period1": 0, "period2": 2**31 - 1}
    response = session.get(_URL.format(ticker), params=params, timeout=_TIMEOUT_SECONDS)
    result = yahoo.parse_response(response)
    # The exchange's own offset, so a timestamp falls on its trading day.
    offset = datetime.timedelta(seconds=int(result["meta"]["gmtoffset"]))

    def day(timestamp: int) -> datetime.date:
        return (datetime.datetime.fromtimestamp(timestamp, datetime.UTC) + offset).date()

    splits = sorted(
        Split(day(int(s["date"])), int(s["numerator"]), int(s["denominator"]))
        for s in result.get("events", {}).get("splits", {}).values()
    )
    closes = {}
    raw_closes = result["indicators"]["quote"][0]["close"]
    for timestamp, close in zip(result.get("timestamp", []), raw_closes, strict=True):
        if close is None:
            continue
        date = day(timestamp)
        # Yahoo restates the closes before a split at the newest scale.
        for split in splits:
            if split.date > date:
                close = close * split.numerator / split.denominator
        closes[date] = close.quantize(_PLACES)
    return History(closes=closes, currency=result["meta"]["currency"], splits=splits, ticker=ticker)


def refresh(
    session: Any, tickers: dict[str, str], histories: dict[str, History]
) -> dict[str, Exception]:
    """Fetches each ticker into `histories`, and returns the failures.

    `tickers` maps a commodity to its ticker, as `held_symbols` returns.
    A failed ticker keeps its old history, and the others still run.
    """
    failures = {}
    for symbol, ticker in sorted(tickers.items()):
        try:
            histories[symbol] = fetch(session, ticker)
        except Exception as err:  # noqa: BLE001
            failures[symbol] = err
    return failures


def load(path: pathlib.Path) -> dict[str, History]:
    """Returns the histories by commodity, or an empty dict if no file."""
    if not path.exists():
        return {}
    raw = json.loads(path.read_text())
    return {
        symbol: History(
            closes={
                datetime.date.fromisoformat(d): decimal.Decimal(c) for d, c in h["closes"].items()
            },
            currency=h["currency"],
            splits=[Split(datetime.date.fromisoformat(d), n, m) for d, n, m in h["splits"]],
            ticker=h["ticker"],
        )
        for symbol, h in raw.items()
    }


def save(path: pathlib.Path, histories: dict[str, History]) -> None:
    raw = {
        symbol: {
            "closes": {d.isoformat(): str(c) for d, c in sorted(h.closes.items())},
            "currency": h.currency,
            "splits": [[s.date.isoformat(), s.numerator, s.denominator] for s in h.splits],
            "ticker": h.ticker,
        }
        for symbol, h in sorted(histories.items())
    }
    path.write_text(json.dumps(raw, indent=1) + "\n")


def visible_splits(history: History) -> list[Split]:
    """Returns the splits that change the scale more than a price check sees.

    The others are neither scaled nor booked.
    """
    return [s for s in history.splits if not 1 / _TOLERANCE < s.ratio < _TOLERANCE]


def factor(history: History, after: datetime.date, until: datetime.date) -> decimal.Decimal:
    """Returns the ratio of the visible splits after `after`, up to `until`."""
    result = decimal.Decimal(1)
    for split in visible_splits(history):
        if after < split.date <= until:
            result *= split.ratio
    return result


def close(history: History, day: datetime.date) -> decimal.Decimal | None:
    """Returns the newest close up to `day`, or None if none is cached near."""
    days = (day - datetime.timedelta(days=k) for k in range(_CLOSE_DAYS))
    return next((history.closes[d] for d in days if d in history.closes), None)


def scale(history: History, day: datetime.date, price: decimal.Decimal) -> decimal.Decimal | None:
    """Returns the factor that a later split divided `price` on `day` by.

    The factor is 1 for a price as traded on `day`, or the ratio of the
    visible splits from `day` up to some later split, for a price restated
    after them. Returns None if no close is cached near `day`, or if `price`
    fits no factor.
    """
    traded = close(history, day)
    if traded is None or not price:
        return None
    observed = traded / price
    candidate = decimal.Decimal(1)
    candidates = [candidate]
    for split in visible_splits(history):
        if split.date > day:
            candidate *= split.ratio
            candidates.append(candidate)
    return next((c for c in candidates if 1 / _TOLERANCE < observed / c < _TOLERANCE), None)

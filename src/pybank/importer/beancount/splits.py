"""A beangulp hook that books stock splits, from the cached stock histories.

An importer that books each row at the share scale of its own day, such as
`schwab.EacImporter`, leaves the splits in between to `book`. A split swaps
each lot held for a lot of `ratio` times the units, at the cost divided by
`ratio`, with the lot's date kept.
"""

import datetime
import decimal
from collections.abc import Collection, Iterable, Mapping

from beancount.core import amount, data, flags, position
from beangulp import extract

from ... import stock_history
from . import identity
from .hooks import Group

# A lot: Its date, its cost per share, and the cost's currency.
_Lot = tuple[datetime.date, decimal.Decimal, str]


def book(
    histories: Mapping[str, stock_history.History],
    accounts: Collection[data.Account],
    extracted: list[Group],
    existing: data.Entries,
) -> list[Group]:
    """Adds a transaction for each split of a stock that `accounts` hold.

    A split is booked once a new row of the stock in one of `accounts` falls
    on or after the split date. The lots come from the ledger and the new
    rows before that date, so import older files first or together. A split
    that the ledger holds already is left alone.
    """
    known = {e.meta[identity.META_KEY] for e in existing if identity.META_KEY in (e.meta or {})}
    fresh = [
        (index, entry)
        for index, (_, entries, _, _) in enumerate(extracted)
        for entry in entries
        if isinstance(entry, data.Transaction) and not entry.meta.get(extract.DUPLICATE)
    ]
    # beangulp's existing entries also hold every row this run extracted.
    files = {filepath for filepath, *_ in extracted}
    ledger = [
        entry
        for entry in existing
        if isinstance(entry, data.Transaction) and entry.meta.get("filename") not in files
    ]
    added: dict[int, data.Entries] = {}
    for account in sorted(accounts):
        for symbol, history in sorted(histories.items()):
            moves = [
                (entry.date, posting)
                for entry in ledger + [entry for _, entry in fresh]
                for posting in entry.postings
                if _touches(posting, account, symbol)
            ]
            for split in stock_history.visible_splits(history):
                (import_id,) = identity.import_ids(
                    [
                        identity.IdFields(
                            str(split.date),
                            identity.canonical_amount(split.ratio),
                            ("split", account, symbol),
                        )
                    ]
                )
                later = [
                    index
                    for index, entry in fresh
                    if entry.date >= split.date
                    and any(_touches(p, account, symbol) for p in entry.postings)
                ]
                if import_id in known or not later:
                    continue
                lots = _held(move for move in moves if move[0] < split.date)
                if not lots:
                    continue
                txn = _split(import_id, account, symbol, split, lots)
                added.setdefault(later[0], []).append(txn)
                moves.extend((split.date, posting) for posting in txn.postings)
    return [
        (name, entries + added.get(index, []), account, importer)
        for index, (name, entries, account, importer) in enumerate(extracted)
    ]


def _touches(posting: data.Posting, account: data.Account, symbol: str) -> bool:
    return posting.account == account and bool(posting.units) and posting.units.currency == symbol


def _held(moves: Iterable[tuple[datetime.date, data.Posting]]) -> dict[_Lot, decimal.Decimal]:
    """Returns the units of each lot left after `moves`, oldest lot first."""
    lots: dict[_Lot, decimal.Decimal] = {}
    for date, posting in sorted(moves, key=lambda move: move[0]):
        units = posting.units.number
        cost = posting.cost
        if isinstance(cost, position.CostSpec) and units > 0 and cost.number_per is not None:
            # An unbooked new lot, which opens on its entry's date by default.
            cost = position.Cost(cost.number_per, cost.currency, cost.date or date, None)
        if isinstance(cost, position.Cost):
            key = (cost.date, cost.number, cost.currency)
            lots[key] = lots.get(key, decimal.Decimal(0)) + units
        elif isinstance(cost, position.CostSpec) and units < 0:
            # An importer's reduction names a lot by its date at most. The
            # oldest matching lots go first, as the FIFO booking does.
            left = -units
            for key in sorted(lots):
                if left and (cost.date is None or key[0] == cost.date):
                    take = min(left, lots[key])
                    lots[key] -= take
                    left -= take
        lots = {key: units for key, units in lots.items() if units}
    return dict(sorted(lots.items()))


def _split(
    import_id: str,
    account: data.Account,
    symbol: str,
    split: stock_history.Split,
    lots: dict[_Lot, decimal.Decimal],
) -> data.Transaction:
    postings = []
    for (date, number, currency), units in lots.items():
        old = position.Cost(number, currency, date, None)
        new = position.Cost(number / split.ratio, currency, date, None)
        more = units * split.numerator / split.denominator
        postings.append(data.Posting(account, amount.Amount(-units, symbol), old, None, None, None))
        postings.append(data.Posting(account, amount.Amount(more, symbol), new, None, None, None))
    meta = {**data.new_metadata("<splits>", 0), identity.META_KEY: import_id}
    narration = f"{symbol} split {split.numerator} for {split.denominator}"
    empty = data.EMPTY_SET
    return data.Transaction(
        meta, split.date, flags.FLAG_OKAY, None, narration, empty, empty, postings
    )

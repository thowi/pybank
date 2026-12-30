"""A beangulp hook that keeps hand-written rows from being imported again.

A hand row copies an importer row, import-id included, and books it by hand.
Call `mark` with the existing ledger's path to drop the importer's copy.
"""

from beancount import loader
from beancount.core import data
from beangulp import extract

from . import identity
from .hooks import Group


def mark(ledger: str, extracted: list[Group], existing: data.Entries) -> list[Group]:
    """Marks the rows that `ledger` holds on an entry with a load error.

    Run it as the first hook. The other hooks then skip these rows.
    """
    # beangulp dedupes against the booked entries only, and the loader drops
    # an entry that fails to book. A hand row that sells or moves lots fails
    # when the ledger passed as existing lacks the entries that opened the
    # lots. It must still keep the importer from writing its row. An error on
    # an entry the loader keeps marks a row that the dedupe marks anyway.
    _entries, errors, _options = loader.load_file(ledger)
    dropped = {
        error.entry.meta[identity.META_KEY]
        for error in errors
        if isinstance(error.entry, data.Transaction) and identity.META_KEY in error.entry.meta
    }
    for _, entries, _, _ in extracted:
        for entry in entries:
            if entry.meta.get(identity.META_KEY) in dropped:
                entry.meta[extract.DUPLICATE] = True
    return extracted

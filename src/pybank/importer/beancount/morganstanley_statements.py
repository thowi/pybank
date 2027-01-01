"""Morgan Stanley stock plan statement importer for beangulp.

`Importer` reads the quarterly statement of a stock plan account, a PDF. It
books the dividends and the US tax on them.
An older statement has another layout. It is not supported.

`morganstanley` reads the activity report. It books the vests and the sales.
"""

import datetime
import decimal
import logging
import re
from typing import NamedTuple

import beangulp
from beancount.core import amount, data, flags, number
from beangulp import exceptions

from ... import pdffile
from . import CATEGORY_SOURCE_STATEMENT, META_BANK_TYPE, identity, qif

_CURRENCY = "USD"
_ACTIVITY_DATE_FORMAT = "%m/%d/%y"
_PERIOD_DATE_FORMAT = "%B %d, %Y"

_ACCOUNT = re.compile(r"^Account Number: (\S+)", re.MULTILINE)
_HEAD = re.compile(r"STATEMENT For the Period .* (\w+ \d{1,2}, \d{4})")
_ISSUER = re.compile(r"^Issuer Description: (.+)", re.MULTILINE)
_NAME = "Morgan Stanley"

_DIVIDEND = "Dividend Credit"
_TAX = "Withholding Tax"
_CASH_KINDS = (_DIVIDEND, _TAX)

_MONEY = r"\(?\$?[\d,]+\.\d\d\)?"
# The opening value can be blank. The closing value comes last.
_CASH = re.compile(rf"^Cash Value.* ({_MONEY})$", re.MULTILINE)
_ACTIVITY = re.compile(r"^(\d{1,2}/\d{1,2}/\d\d) (.+)", re.MULTILINE)
# The net amount comes last.
_CASH_ACTIVITY = re.compile(rf"({'|'.join(_CASH_KINDS)})(?: {_MONEY})* ({_MONEY})")

logger = logging.getLogger(__name__)


class Accounts(NamedTuple):
    cash: str
    withholding_tax: str
    dividends: str = "Income:MorganStanley:Dividends"


class _Row(NamedTuple):
    date: datetime.date
    kind: str
    net: decimal.Decimal


def _date(value: str, date_format: str) -> datetime.date:
    return datetime.datetime.strptime(value, date_format).date()


def _money(value: str) -> decimal.Decimal:
    """Returns `$1,234.56` as a number and `(1.00)` as a negative one."""
    result = number.D(value.strip("()").replace("$", ""))
    return -result if value.startswith("(") else result


def _find(pattern: re.Pattern, text: str, name: str) -> str:
    """Returns the first group of the first match.

    Raises `exceptions.Error` if there is none.
    """
    match = pattern.search(text)
    if match is None:
        raise exceptions.Error(f"Morgan Stanley statement has no {name}")
    return match[1].strip()


def _rows(text: str) -> list[_Row]:
    rows = []
    for day, activity in _ACTIVITY.findall(text):
        match = _CASH_ACTIVITY.fullmatch(activity.strip())
        if match is not None:
            rows.append(_Row(_date(day, _ACTIVITY_DATE_FORMAT), match[1], _money(match[2])))
        elif activity.startswith(_CASH_KINDS):
            logger.warning("Skipped a dividend or tax on %s. Its amount can't be read.", day)
        else:
            logger.info("Skipped an activity on %s. It is no dividend and no tax.", day)
    return rows


class Importer(beangulp.Importer):
    """Importer for the quarterly statements of a Morgan Stanley stock plan.

    A dividend and the tax withheld from it book as two transactions.
    All other activities are skipped.
    The closing cash books as a balance. It fails if a skipped activity moved
    cash that no other source booked.

    Only one stock is supported. Each stock has its own statement with its own
    cash. Two stocks would give conflicting balances.
    """

    def __init__(self, accounts: Accounts):
        self._accounts = accounts

    def identify(self, filepath: str) -> bool:
        if not filepath.lower().endswith(".pdf"):
            return False
        try:
            first_page = next(pdffile.page_texts(filepath), "")
        # A broken PDF raises almost any type. It must not stop the import.
        except Exception as err:  # noqa: BLE001
            logger.warning("Skipped a PDF that can't be read: %s", err)
            return False
        return _HEAD.match(first_page) is not None and _NAME in first_page

    def account(self, filepath: str) -> data.Account:
        return self._accounts.cash

    def extract(self, filepath: str, existing: data.Entries) -> data.Entries:
        text = "\n".join(pdffile.page_texts(filepath))
        account_number = _find(_ACCOUNT, text, "account number")
        issuer = _find(_ISSUER, text, "issuer")
        rows = _rows(text)
        ids = identity.import_ids(
            [
                identity.IdFields(
                    str(row.date),
                    identity.canonical_amount(row.net),
                    ("morganstanley", account_number, issuer, row.kind),
                )
                for row in rows
            ]
        )
        entries = [
            self._transaction(
                {**data.new_metadata(filepath, 0), identity.META_KEY: import_id}, row, issuer
            )
            for row, import_id in zip(rows, ids)
        ]
        return [*entries, self._balance(filepath, text)]

    def deduplicate(self, entries: data.Entries, existing: data.Entries) -> None:
        identity.mark_duplicates(entries, existing)

    def _transaction(self, meta: data.Meta, row: _Row, issuer: str) -> data.Transaction:
        contra = {
            _DIVIDEND: self._accounts.dividends,
            _TAX: self._accounts.withholding_tax,
        }[row.kind]
        return data.Transaction(
            {
                **meta,
                META_BANK_TYPE: row.kind,
                qif.META_CATEGORY_SOURCE: CATEGORY_SOURCE_STATEMENT,
            },
            row.date,
            flags.FLAG_OKAY,
            None,
            f"{row.kind} {issuer}",
            data.EMPTY_SET,
            data.EMPTY_SET,
            [
                data.Posting(account, amount.Amount(value, _CURRENCY), None, None, None, None)
                for account, value in ((self._accounts.cash, row.net), (contra, -row.net))
            ],
        )

    def _balance(self, filepath: str, text: str) -> data.Balance:
        last_day = _date(_find(_HEAD, text, "period"), _PERIOD_DATE_FORMAT)
        return data.Balance(
            data.new_metadata(filepath, 0),
            # A balance holds at the start of its day.
            last_day + datetime.timedelta(days=1),
            self._accounts.cash,
            amount.Amount(_money(_find(_CASH, text, "closing cash")), _CURRENCY),
            None,
            None,
        )

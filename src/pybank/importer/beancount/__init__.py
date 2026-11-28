"""Beancount importers, run through beangulp."""

from typing import NamedTuple

# Clearing account for transfers.
IN_TRANSIT = "Assets:Transfers:InTransit"

# Contra account during import time. Categorization replaces it later.
UNCATEGORIZED = "Expenses:Uncategorized"


class SharedAccounts(NamedTuple):
    """The accounts that several importers and hooks book to.

    The config's `[accounts]` table overrides each one.
    """

    bank_fees: str = "Expenses:Fees:Bank"
    # The spread of a currency conversion.
    fx_fees: str = "Expenses:Fees:ForeignExchange"
    opening_balances: str = "Equity:Opening-Balances"
    withholding_tax: str = "Expenses:Taxes:Withholding"


# The statement's own columns decided where a row went, not a person or a hint.
CATEGORY_SOURCE_STATEMENT = "statement"

# A model suggested the category, and no person approved it yet.
CATEGORY_SOURCE_SUGGESTED = "suggested"

# The bank's own type of a row, a hint for categorization.
META_BANK_TYPE = "bank-type"

# The two legs of a currency conversion share it. The transfer matcher pairs
# them by it.
META_CONVERSION_ID = "conversion-id"

# The other side's account number. More stable than a payee name.
META_COUNTERPARTY_ACCOUNT = "counterparty-account"

"""Builds a beangulp run from the config: The importers and the hooks.

Call `ingest` with the path of the config file. A front end runs the result
through its `cli`, or through its `importers` and `hooks`.
"""

import datetime
import functools
import pathlib

import beangulp

from pybank import config, stock_history

from . import (
    SharedAccounts,
    categorize,
    date_range,
    dkb,
    ibkr,
    kraken,
    morganstanley,
    morganstanley_statements,
    postfinance,
    qif,
    qif_sidecar,
    refunds,
    revolut,
    routing,
    rules,
    schwab,
    see,
    splits,
    transfer_hints,
    transfer_matcher,
    wise,
)


def _accounts(section: dict, key: str, table: str) -> dict | None:
    """Returns the fragment-to-account table under `key`, if it is there."""
    accounts = section.get(key)
    if accounts is None:
        return None
    if not isinstance(accounts, dict):
        raise routing.ConfigError(
            f"[{table}] must be a table mapping a fragment of the account "
            f"identifier to an account, not a bare account name."
        )
    return accounts


def _shared(loaded: dict) -> SharedAccounts:
    try:
        return SharedAccounts(**loaded.get("accounts", {}))
    except TypeError as err:
        raise routing.ConfigError(f"[accounts]: {err}") from err


def _date_range(section: dict, name: str) -> date_range.DateRange:
    """Returns the optional `from` and `until` of a section, both included."""
    first = section.get("from", datetime.date.min)
    last = section.get("until", datetime.date.max)
    for key, value in (("from", first), ("until", last)):
        # `isinstance` would accept a TOML time too.
        if type(value) is not datetime.date:
            raise routing.ConfigError(f"[{name}] {key} must be a date such as 2020-12-31")
    if first > last:
        raise routing.ConfigError(f"[{name}] from is after until")
    for key, value in section.items():
        if isinstance(value, dict) and {"from", "until"} & value.keys():
            raise routing.ConfigError(f"[{name}.{key}] from and until belong in [{name}]")
    return date_range.DateRange(first, last)


def _dkb(section: dict, shared: SharedAccounts) -> list[beangulp.Importer]:
    # The library is EUR-only in practice, but the account decides, not us.
    currency = section.get("currency", "EUR")
    importers = []
    card = _accounts(section, "card", "dkb.card")
    if card is not None:
        importers.append(dkb.CreditCardImporter(card, currency))
    checking = _accounts(section, "checking", "dkb.checking")
    if checking is not None:
        importers.append(dkb.CheckingImporter(checking, currency))
    return importers


def _ibkr(section: dict, shared: SharedAccounts) -> list[beangulp.Importer]:
    try:
        accounts = ibkr.Accounts(**{"withholding_tax": shared.withholding_tax, **section})
    except TypeError as err:
        raise routing.ConfigError(f"[ibkr]: {err}") from err
    return [ibkr.Importer(accounts)]


def _kraken(
    section: dict, shared: SharedAccounts, histories: dict[str, stock_history.History]
) -> list[beangulp.Importer]:
    try:
        accounts = kraken.Accounts(**section)
    except TypeError as err:
        raise routing.ConfigError(f"[kraken]: {err}") from err
    return [kraken.Importer(accounts, histories)]


def _morganstanley(
    section: dict, shared: SharedAccounts, histories: dict[str, stock_history.History]
) -> list[beangulp.Importer]:
    plans = section.get("plans")
    if not plans or not isinstance(plans, dict):
        raise routing.ConfigError("[morganstanley.plans] must map at least one plan to a stock")
    names = {key: value for key, value in section.items() if key != "plans"}
    try:
        accounts = morganstanley.Accounts(**names)
    except TypeError as err:
        raise routing.ConfigError(f"[morganstanley]: {err}") from err
    return [morganstanley.Importer(accounts, histories, plans)]


def _morganstanley_statements(section: dict, shared: SharedAccounts) -> list[beangulp.Importer]:
    try:
        accounts = morganstanley_statements.Accounts(
            **{"withholding_tax": shared.withholding_tax, **section}
        )
    except TypeError as err:
        raise routing.ConfigError(f"[morganstanley_statements]: {err}") from err
    return [morganstanley_statements.Importer(accounts)]


def _postfinance(section: dict, shared: SharedAccounts) -> list[beangulp.Importer]:
    importers = []
    card = _accounts(section, "card", "postfinance.card")
    if card is not None:
        importers.append(postfinance.CreditCardImporter(card))
    checking = _accounts(section, "checking", "postfinance.checking")
    if checking is not None:
        importers.append(postfinance.CheckingImporter(checking))
    return importers


def _qif_targets(section: dict, table: str) -> dict[str, qif.Target]:
    targets = {}
    for name, target in section.get("targets", {}).items():
        try:
            targets[name] = qif.Target(target["account"], target["currency"])
        except (KeyError, TypeError) as err:
            raise routing.ConfigError(
                f"[{table}.targets] {name!r} needs account and currency"
            ) from err
    if not targets:
        raise routing.ConfigError(
            f"[{table}] needs at least one target, or the export imports nothing"
        )
    return targets


def _qif(section: dict, shared: SharedAccounts) -> list[beangulp.Importer]:
    return [qif.Importer(_qif_targets(section, "qif"), shared, section.get("categories", {}))]


def _revolut(section: dict, shared: SharedAccounts) -> list[beangulp.Importer]:
    accounts = _accounts(section, "accounts", "revolut.accounts")
    if not accounts:
        raise routing.ConfigError("[revolut.accounts] must map at least one currency to an account")
    return [revolut.Importer(accounts, shared)]


def _schwab(
    section: dict, shared: SharedAccounts, histories: dict[str, stock_history.History]
) -> list[beangulp.Importer]:
    kinds = {
        "brokerage": (schwab.BrokerageAccounts, schwab.BrokerageImporter),
        "eac": (schwab.EacAccounts, functools.partial(schwab.EacImporter, histories=histories)),
    }
    unknown = sorted(set(section) - set(kinds))
    if unknown:
        raise routing.ConfigError(f"Unknown [schwab] tables: {', '.join(unknown)}")
    if not section:
        raise routing.ConfigError("[schwab] needs a brokerage or an EAC table")
    importers = []
    for name, (accounts, importer) in kinds.items():
        if name in section:
            try:
                table = {"withholding_tax": shared.withholding_tax, **section[name]}
                importers.append(importer(accounts(**table)))
            except TypeError as err:
                raise routing.ConfigError(f"[schwab.{name}]: {err}") from err
    return importers


def _see(section: dict, shared: SharedAccounts) -> list[beangulp.Importer]:
    # The database holds what the QIF export holds, so the config is the same.
    return [see.Importer(_qif_targets(section, "see"), shared, section.get("categories", {}))]


def _wise(section: dict, shared: SharedAccounts) -> list[beangulp.Importer]:
    accounts = _accounts(section, "accounts", "wise.accounts")
    if not accounts:
        raise routing.ConfigError("[wise.accounts] must map at least one currency to an account")
    return [wise.Importer(accounts, shared)]


# One builder per config section. A section that is absent contributes no
# importer, which is how an institution gets turned off.
_BUILDERS = {
    "dkb": _dkb,
    "ibkr": _ibkr,
    "kraken": _kraken,
    "morganstanley": _morganstanley,
    "morganstanley_statements": _morganstanley_statements,
    "postfinance": _postfinance,
    "qif": _qif,
    "revolut": _revolut,
    "schwab": _schwab,
    "see": _see,
    "wise": _wise,
}


def _importers(
    loaded: dict, histories: dict[str, stock_history.History]
) -> dict[beangulp.Importer, date_range.DateRange]:
    """Returns one importer per configured source, with the dates to import.

    Raises `routing.ConfigError` on a bad section.
    """
    unknown = sorted(set(loaded) - set(_BUILDERS) - {"accounts", "categorize", "transfers"})
    if unknown:
        raise routing.ConfigError(f"Unknown config sections: {', '.join(unknown)}")
    shared = _shared(loaded)
    result = {}
    # Only Kraken, Morgan Stanley and the Schwab EAC read the stock histories.
    builders = {
        **_BUILDERS,
        "kraken": functools.partial(_kraken, histories=histories),
        "morganstanley": functools.partial(_morganstanley, histories=histories),
        "schwab": functools.partial(_schwab, histories=histories),
    }
    for name, build in builders.items():
        if name in loaded:
            dates = _date_range(loaded[name], name)
            section = {k: v for k, v in loaded[name].items() if k not in ("from", "until")}
            result.update(dict.fromkeys(build(section, shared), dates))
    if not result:
        raise routing.ConfigError(
            f"No importers configured. Expected one of: {', '.join(_BUILDERS)}"
        )
    return result


def _split_accounts(loaded: dict) -> set[str]:
    """Returns the accounts whose lots the `splits` hook splits."""
    securities = loaded.get("schwab", {}).get("eac", {}).get("securities")
    return {securities} if securities else set()


def _hooks(
    ranges: dict[beangulp.Importer, date_range.DateRange],
    histories: dict[str, stock_history.History],
    split_accounts: set[str],
    shared: SharedAccounts,
    hints: list[transfer_hints.Hint],
    answers: transfer_matcher.Answers,
    categorization: list[rules.Rule],
    refund: refunds.Config,
    categories: dict[str, str],
    suggested: dict[str, str],
) -> list:
    """Returns the beangulp hooks, in the order they must run."""
    # `donate` and the hints change only rows that are still uncategorized.
    # A row hinted first would hide from `donate`, which then keeps the export's
    # copy of it as a second transaction. The rules run last, so a transfer is
    # booked before a rule sees it. A pair that still waits for an answer is
    # not booked yet, so a rule that matches one of its legs takes it. The
    # refunds run after the rules, so a refund follows its purchase's account.
    # The approved and suggested categories run last, so they book only what
    # is still open. The splits touch no open row. They can go early.
    # The date range goes first. The hooks after it get no row that it drops.
    return [
        functools.partial(date_range.book, ranges),
        functools.partial(splits.book, histories, split_accounts),
        functools.partial(qif_sidecar.donate, shared),
        functools.partial(transfer_hints.book, hints),
        functools.partial(transfer_matcher.book, answers, shared),
        functools.partial(rules.book, categorization),
        functools.partial(refunds.book, refund),
        functools.partial(categorize.book, categories, suggested),
    ]


def ingest(config_path: str) -> beangulp.Ingest:
    """Returns the beangulp run for this config file.

    Raises `routing.ConfigError` on a bad config, rules or answers file.
    """
    loaded = config.load(config_path)
    rules_path = config.rules_path(config_path)
    histories = stock_history.load(pathlib.Path(config.stock_history_path(config_path)))
    importers = _importers(loaded, histories)
    hooks = _hooks(
        importers,
        histories,
        _split_accounts(loaded),
        _shared(loaded),
        config.hints(loaded),
        transfer_matcher.load_answers(config.answers_path(config_path)),
        config.load_rules(rules_path),
        config.load_refunds(rules_path),
        categorize.load_answers(config.category_answers_path(config_path)),
        categorize.load_suggested(config.suggestions_path(config_path)),
    )
    return beangulp.Ingest(list(importers), hooks=hooks)

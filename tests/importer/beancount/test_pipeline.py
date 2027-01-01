import datetime
import pathlib

import pytest
from beancount.core import amount, data, flags

from pybank import config, stock_history
from pybank.importer.beancount import (
    UNCATEGORIZED,
    SharedAccounts,
    date_range,
    dkb,
    ibkr,
    kraken,
    morganstanley,
    morganstanley_statements,
    pipeline,
    postfinance,
    qif,
    refunds,
    revolut,
    routing,
    schwab,
    see,
    wise,
)

FULL_CONFIG = """\
[dkb.card]
"1111" = "Liabilities:Other:Card"

[dkb.checking]
"2222" = "Assets:Other:Checking"

[ibkr]
cash = "Assets:Broker:Cash"
securities = "Assets:Broker:Securities"

[kraken]
cash = "Assets:Exchange:Cash"
coins = "Assets:Exchange:Coins"

[morganstanley]
cash = "Assets:Plan:Cash"
securities = "Assets:Plan:Shares"
vest = "Income:Vest"

[morganstanley.plans]
"Plan A" = "ABCD"

[morganstanley_statements]
cash = "Assets:Plan:Cash"

[postfinance.card]
"0000" = "Liabilities:Bank:Card"

[postfinance.checking]
"3333" = "Assets:Bank:Checking"

[qif.targets]
"Old Checking" = { account = "Assets:Bank:Checking", currency = "CHF" }

[qif.categories]
"Odd Label" = "Expenses:Other"

[revolut.accounts]
CHF = "Assets:App:CHF"

[schwab.brokerage]
cash = "Assets:Broker2:Cash"

[schwab.eac]
cash = "Assets:Awards:Cash"
securities = "Assets:Awards:Shares"
vest = "Income:Vest"

[see.targets]
"Old Savings" = { account = "Assets:Bank:Savings", currency = "EUR" }

[wise.accounts]
EUR = "Assets:Transfer:EUR"

[[transfers]]
account = "Liabilities:Other:Card"
text = "card repayment"
"""


ONE_SECTION = """\
[postfinance.checking]
"0000" = "Assets:A"
"""


def _write(tmp_path, content):
    path = tmp_path / "pybank.toml"
    path.write_text(content, encoding="utf-8")
    return str(path)


def _of_type(importers, cls):
    # Exact, since `see.Importer` is a `qif.Importer` too.
    return [importer for importer in importers if type(importer) is cls]


def test_a_full_config_builds_every_importer(tmp_path):
    built = pipeline._importers(config.load(_write(tmp_path, FULL_CONFIG)), {})

    assert len(built) == 14
    for cls in (
        dkb.CheckingImporter,
        dkb.CreditCardImporter,
        ibkr.Importer,
        kraken.Importer,
        morganstanley.Importer,
        morganstanley_statements.Importer,
        postfinance.CheckingImporter,
        postfinance.CreditCardImporter,
        qif.Importer,
        revolut.Importer,
        schwab.BrokerageImporter,
        schwab.EacImporter,
        see.Importer,
        wise.Importer,
    ):
        assert len(_of_type(built, cls)) == 1


def test_a_missing_section_turns_that_institution_off(tmp_path):
    loaded = config.load(_write(tmp_path, ONE_SECTION))

    built = pipeline._importers(loaded, {})

    assert len(built) == 1
    assert _of_type(built, postfinance.CheckingImporter)


def test_the_configured_account_reaches_the_importer(tmp_path):
    loaded = config.load(_write(tmp_path, ONE_SECTION))

    (importer,) = pipeline._importers(loaded, {})

    assert importer._router.account_for("CH00 0000") == "Assets:A"


def test_the_card_table_reaches_the_card_importer(tmp_path):
    loaded = config.load(_write(tmp_path, FULL_CONFIG))

    importer = _of_type(pipeline._importers(loaded, {}), postfinance.CreditCardImporter)[0]

    assert importer._router.account_for("XXXX 0000 Visa") == "Liabilities:Bank:Card"


@pytest.mark.parametrize("section", ["revolut", "wise"])
def test_a_currency_app_without_accounts_is_reported(tmp_path, section):
    loaded = config.load(_write(tmp_path, f"[{section}]\n"))

    with pytest.raises(routing.ConfigError, match=rf"\[{section}\.accounts\]"):
        pipeline._importers(loaded, {})


def test_a_bare_account_name_where_a_table_belongs_is_reported(tmp_path):
    loaded = config.load(_write(tmp_path, '[postfinance]\nchecking = "Assets:A"\n'))

    with pytest.raises(routing.ConfigError, match=r"postfinance\.checking"):
        pipeline._importers(loaded, {})


IBKR_SECTION = '[ibkr]\ncash = "Assets:Broker:Cash"\nsecurities = "Assets:Broker:Securities"\n'


def test_ibkr_overrides_only_what_the_config_names(tmp_path):
    loaded = config.load(_write(tmp_path, IBKR_SECTION))

    (importer,) = pipeline._importers(loaded, {})

    assert importer.account("ignored.xml") == "Assets:Broker:Cash"
    assert importer._accounts.dividends == ibkr.Accounts._field_defaults["dividends"]
    assert importer._accounts.withholding_tax == SharedAccounts().withholding_tax


def test_a_section_withholding_tax_wins_over_the_accounts_table(tmp_path):
    content = (
        '[accounts]\nwithholding_tax = "Expenses:Tax:Shared"\n\n'
        + IBKR_SECTION
        + 'withholding_tax = "Expenses:Tax:Own"\n\n'
        + '[morganstanley_statements]\ncash = "Assets:Plan:Cash"\n\n'
        + '[schwab.brokerage]\ncash = "Assets:Broker2:Cash"\n'
    )
    built = pipeline._importers(config.load(_write(tmp_path, content)), {})

    (broker,) = _of_type(built, ibkr.Importer)
    (statements,) = _of_type(built, morganstanley_statements.Importer)
    (brokerage,) = _of_type(built, schwab.BrokerageImporter)
    assert broker._accounts.withholding_tax == "Expenses:Tax:Own"
    assert brokerage._accounts.withholding_tax == "Expenses:Tax:Shared"
    assert statements._accounts.withholding_tax == "Expenses:Tax:Shared"


def test_ibkr_without_securities_is_reported(tmp_path):
    loaded = config.load(_write(tmp_path, '[ibkr]\ncash = "Assets:Broker:Cash"\n'))

    with pytest.raises(routing.ConfigError, match="securities"):
        pipeline._importers(loaded, {})


def test_qif_targets_become_account_and_currency(tmp_path):
    loaded = config.load(_write(tmp_path, FULL_CONFIG))

    importer = _of_type(pipeline._importers(loaded, {}), qif.Importer)[0]

    assert importer._targets == {"Old Checking": qif.Target("Assets:Bank:Checking", "CHF")}
    assert importer._categories == {"Odd Label": "Expenses:Other"}


# The card's statement and a QIF export both cover one repayment.
# A hint classifies that repayment as a transfer.
OVERLAP_CONFIG = """\
[postfinance.card]
"0000" = "Liabilities:Bank:Card"

[qif.targets]
"Old Card" = { account = "Liabilities:Bank:Card", currency = "CHF" }

[[transfers]]
account = "Liabilities:Bank:Card"
text = "card repayment"
"""


def _row(contra, flag):
    units = amount.Amount(data.Decimal("50"), "CHF")
    postings = [
        data.Posting("Liabilities:Bank:Card", units, None, None, None, None),
        data.Posting(contra, None, None, None, None, None),
    ]
    day = datetime.date(2019, 3, 4)
    return data.Transaction(
        {}, day, flag, None, "Card repayment", data.EMPTY_SET, data.EMPTY_SET, postings
    )


def test_the_hooks_keep_one_copy_of_a_hinted_row_the_export_also_holds(tmp_path):
    loaded = config.load(_write(tmp_path, OVERLAP_CONFIG))
    card, export = pipeline._importers(loaded, {})
    groups = [
        ("card.csv", [_row(UNCATEGORIZED, flags.FLAG_WARNING)], "Liabilities:Bank:Card", card),
        (
            "old.qif",
            [_row("Assets:Receivable:Friends", flags.FLAG_OKAY)],
            "Liabilities:Bank:Card",
            export,
        ),
    ]

    hooks = pipeline._hooks(
        {}, {}, set(), SharedAccounts(), config.hints(loaded), {}, [], refunds.Config(), {}, {}
    )
    for hook in hooks:
        groups = hook(groups, [])

    statements, exported = groups[0][1], groups[1][1]
    assert exported == []
    (kept,) = statements
    assert kept.postings[1].account == "Assets:Receivable:Friends"
    assert kept.meta[qif.META_CATEGORY_SOURCE] == qif.CATEGORY_SOURCE_QIF


SHARED_CONFIG = """\
[accounts]
opening_balances = "Equity:Start"
withholding_tax = "Expenses:Tax:AtSource"

[postfinance.card]
"0000" = "Liabilities:Bank:Card"

[qif.targets]
"Old Card" = { account = "Liabilities:Bank:Card", currency = "CHF" }

[schwab.brokerage]
cash = "Assets:Broker2:Cash"
"""


def test_the_accounts_table_reaches_the_importers_and_the_hooks(tmp_path):
    run = pipeline.ingest(_write(tmp_path, SHARED_CONFIG))
    card, export, brokerage = run.importers
    # The export books an opening balance that a statement deposit repeats.
    groups = [
        ("card.csv", [_row(UNCATEGORIZED, flags.FLAG_WARNING)], "Liabilities:Bank:Card", card),
        ("old.qif", [_row("Equity:Start", flags.FLAG_OKAY)], "Liabilities:Bank:Card", export),
    ]

    for hook in run.hooks:
        groups = hook(groups, [])

    assert brokerage._accounts.withholding_tax == "Expenses:Tax:AtSource"
    # An opening balance is no statement row, so the export keeps it.
    assert len(groups[1][1]) == 1


def test_an_unknown_accounts_key_is_reported(tmp_path):
    loaded = config.load(_write(tmp_path, '[accounts]\nnonsense = "Assets:A"\n' + ONE_SECTION))

    with pytest.raises(routing.ConfigError, match=r"\[accounts\]"):
        pipeline._importers(loaded, {})


def test_an_empty_config_is_an_error_rather_than_a_silent_no_op(tmp_path):
    with pytest.raises(routing.ConfigError, match="No importers"):
        pipeline._importers(config.load(_write(tmp_path, "")), {})


def test_a_misspelled_section_is_reported_rather_than_ignored(tmp_path):
    loaded = config.load(_write(tmp_path, '[postfinanace]\nchecking = "Assets:A"\n'))

    with pytest.raises(routing.ConfigError, match="postfinanace"):
        pipeline._importers(loaded, {})


def test_see_targets_become_account_and_currency(tmp_path):
    loaded = config.load(_write(tmp_path, FULL_CONFIG))

    (importer,) = _of_type(pipeline._importers(loaded, {}), see.Importer)

    assert importer._targets == {"Old Savings": qif.Target("Assets:Bank:Savings", "EUR")}


def test_a_qif_target_missing_its_currency_names_the_target(tmp_path):
    content = '[qif.targets]\n"Old Checking" = { account = "Assets:A" }\n'
    loaded = config.load(_write(tmp_path, content))

    with pytest.raises(routing.ConfigError, match="Old Checking"):
        pipeline._importers(loaded, {})


def test_an_unknown_ibkr_key_is_reported(tmp_path):
    loaded = config.load(_write(tmp_path, IBKR_SECTION + 'nonsense = "Assets:A"\n'))

    with pytest.raises(routing.ConfigError, match="ibkr"):
        pipeline._importers(loaded, {})


def test_schwab_accounts_reach_each_importer(tmp_path):
    built = pipeline._importers(config.load(_write(tmp_path, FULL_CONFIG)), {})

    (eac,) = _of_type(built, schwab.EacImporter)
    assert eac._accounts.vest == "Income:Vest"
    assert eac._accounts.pnl == schwab.EacAccounts._field_defaults["pnl"]
    (brokerage,) = _of_type(built, schwab.BrokerageImporter)
    assert brokerage.account("ignored.csv") == "Assets:Broker2:Cash"


def test_a_bad_kraken_section_is_reported(tmp_path):
    loaded = config.load(_write(tmp_path, '[kraken]\ncash = "Assets:A"\n'))

    with pytest.raises(routing.ConfigError, match="kraken"):
        pipeline._importers(loaded, {})


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ('[schwab.eac]\ncash = "Assets:A"\n', r"schwab\.eac"),
        ('[schwab.ira]\ncash = "Assets:A"\n', "ira"),
        ("[schwab]\n", "brokerage or an EAC"),
    ],
)
def test_a_bad_schwab_section_is_reported(tmp_path, content, match):
    loaded = config.load(_write(tmp_path, content))

    with pytest.raises(routing.ConfigError, match=match):
        pipeline._importers(loaded, {})


@pytest.mark.parametrize(
    "content",
    [
        '[morganstanley]\ncash = "Assets:A"\nsecurities = "Assets:B"\nvest = "Income:C"\n',
        '[morganstanley.plans]\n"Plan A" = "ABCD"\n',
        "[morganstanley_statements]\n",
    ],
)
def test_a_bad_morganstanley_section_is_reported(tmp_path, content):
    loaded = config.load(_write(tmp_path, content))

    with pytest.raises(routing.ConfigError, match="morganstanley"):
        pipeline._importers(loaded, {})


def test_a_date_range_drops_rows_before_any_other_hook(tmp_path):
    section = "[postfinance]\nfrom = 2019-03-05\nuntil = 2019-12-31\n\n"
    run = pipeline.ingest(_write(tmp_path, section + ONE_SECTION))
    (importer,) = run.importers
    group = ("a.csv", [_row(UNCATEGORIZED, flags.FLAG_WARNING)], "Assets:A", importer)

    (dropped,) = run.hooks[0]([group], [])

    assert dropped == ("a.csv", [], "Assets:A", importer)


def test_a_section_without_a_range_keeps_every_date(tmp_path):
    loaded = config.load(_write(tmp_path, ONE_SECTION))

    (dates,) = pipeline._importers(loaded, {}).values()

    assert dates == date_range.DateRange()


@pytest.mark.parametrize(
    "dates",
    ['from = "2020-01-01"', "until = 2020-01-01T10:00:00", "from = 2020-01-02\nuntil = 2020-01-01"],
)
def test_a_bad_date_range_is_reported(tmp_path, dates):
    loaded = config.load(_write(tmp_path, f"[postfinance]\n{dates}\n\n{ONE_SECTION}"))

    with pytest.raises(routing.ConfigError, match=r"\[postfinance\]"):
        pipeline._importers(loaded, {})


def test_a_date_range_in_a_subtable_is_reported(tmp_path):
    loaded = config.load(_write(tmp_path, f"{ONE_SECTION}until = 2020-12-31\n"))

    with pytest.raises(routing.ConfigError, match=r"belong in \[postfinance\]"):
        pipeline._importers(loaded, {})


def test_the_stock_histories_reach_their_readers(tmp_path):
    path = _write(tmp_path, FULL_CONFIG)
    history = stock_history.History(closes={}, currency="USD", splits=[], ticker="ABCD")
    stock_history.save(pathlib.Path(config.stock_history_path(path)), {"ABCD": history})

    run = pipeline.ingest(path)

    (eac,) = _of_type(run.importers, schwab.EacImporter)
    assert eac._histories == {"ABCD": history}
    (exchange,) = _of_type(run.importers, kraken.Importer)
    assert exchange._histories == {"ABCD": history}
    assert run.hooks[1].args == ({"ABCD": history}, {"Assets:Awards:Shares"})


def test_ingest_wires_every_importer_and_hook(tmp_path):
    run = pipeline.ingest(_write(tmp_path, FULL_CONFIG))

    assert len(run.importers) == 14
    assert len(run.hooks) == 8

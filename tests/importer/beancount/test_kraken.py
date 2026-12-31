import collections
import datetime
import decimal

import pytest
from beancount import loader
from beancount.core import data
from beancount.parser import printer
from beangulp import exceptions, extract

from pybank import stock_history
from pybank.importer.beancount import UNCATEGORIZED, identity, kraken

D = decimal.Decimal

ACCOUNTS = kraken.Accounts(cash="Assets:Exchange:Cash", coins="Assets:Exchange:Coins")

_HEADER = "txid,refid,time,type,subtype,aclass,asset,amount,fee,balance"
# Newer exports add columns.
_NEW_HEADER = "txid,refid,time,type,subtype,aclass,subclass,asset,wallet,amount,fee,balance"


def _history(price):
    return stock_history.History(
        closes={datetime.date(2030, 1, day): D(price) for day in range(1, 29)},
        currency="USD",
        splits=[],
        ticker="X",
    )


HISTORIES = {"BTC": _history("100"), "DOT": _history("5"), "ETH": _history("20")}


def _write(tmp_path, *rows, header=_HEADER):
    """Writes rows of `refid,day,type,subtype,asset,amount,fee`."""
    lines = [header]
    for i, row in enumerate(rows):
        refid, day, kind, subtype, asset, number, fee = row.split(",")
        lines.append(
            f"L{i},{refid},2030-01-{day} 10:00:{i:02},{kind},{subtype},currency,"
            f"{asset},{number},{fee},0"
        )
    path = tmp_path / "ledgers.csv"
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def _extract(path, histories=HISTORIES):
    return kraken.Importer(ACCOUNTS, histories).extract(path, [])


def _load(tmp_path, entries):
    """Returns the entries as beancount books them from their printed form."""
    ledger = tmp_path / "main.beancount"
    with open(ledger, "w") as file:
        file.write(f'2000-01-01 open {ACCOUNTS.coins} "FIFO"\n')
        accounts = {*ACCOUNTS, UNCATEGORIZED} - {ACCOUNTS.coins}
        file.writelines(f"2000-01-01 open {account}\n" for account in accounts)
        printer.print_entries(entries, file=file)
    loaded, errors, _ = loader.load_file(str(ledger))
    assert not errors
    return [entry for entry in loaded if isinstance(entry, data.Transaction)]


def _totals(entries):
    result = collections.defaultdict(D)
    for entry in entries:
        for posting in entry.postings:
            result[posting.account, posting.units.currency] += posting.units.number
    return result


@pytest.mark.parametrize("header", [_HEADER, _NEW_HEADER])
def test_a_ledger_export_is_identified_by_its_header(tmp_path, header):
    path = _write(tmp_path, header=header)

    assert kraken.Importer(ACCOUNTS, {}).identify(path)


def test_a_trades_export_is_not_identified(tmp_path):
    path = _write(tmp_path, header="txid,ordertxid,pair,time,type,price,cost,fee,vol,ledgers")

    assert not kraken.Importer(ACCOUNTS, {}).identify(path)


@pytest.mark.parametrize(
    ("asset", "expected"),
    [
        ("XXBT", "BTC"),
        ("XETH", "ETH"),
        ("ETH2", "ETH"),
        ("ETH2.S", "ETH"),
        ("DOT28.S", "DOT"),
        ("USD.M", "USD"),
        ("EUR.HOLD", "EUR"),
        ("ZEUR", "EUR"),
        # A newer coin that only looks like a legacy code.
        ("ZETA", "ZETA"),
    ],
)
def test_a_kraken_code_books_as_its_usual_name(asset, expected):
    assert kraken._commodity(asset) == expected


def test_a_buy_and_a_sale_book_the_price_the_fees_and_the_gain(tmp_path):
    path = _write(
        tmp_path,
        "T1,02,trade,,ZUSD,-300,1",
        "T1,02,trade,,XXBT,3,0",
        "T2,05,trade,,XXBT,-2,0",
        "T2,05,trade,,ZUSD,250,1",
    )

    buy, sale = loaded = _load(tmp_path, _extract(path))

    assert buy.narration == "Trade USD for BTC"
    (lot,) = [p for p in buy.postings if p.cost]
    assert (lot.cost.number, lot.cost.currency) == (D(100), "USD")
    assert _totals([sale])[ACCOUNTS.pnl, "USD"] == D(-50)
    totals = _totals(loaded)
    assert totals[ACCOUNTS.cash, "USD"] == D(-52)
    assert totals[ACCOUNTS.coins, "BTC"] == D(1)
    assert totals[ACCOUNTS.fees, "USD"] == D(2)


def test_a_coin_for_a_coin_is_valued_at_the_close(tmp_path):
    path = _write(
        tmp_path,
        "T1,02,trade,,ZUSD,-10,0",
        "T1,02,trade,,DOT,4,0",
        "T2,05,trade,,DOT,-4,0",
        "T2,05,trade,,XETH,1.1,0.1",
    )

    _, swap = _load(tmp_path, _extract(path))

    totals = _totals([swap])
    assert totals[ACCOUNTS.coins, "ETH"] == D(1)
    assert totals[ACCOUNTS.pnl, "USD"] == D(-10)


def test_a_currency_for_a_currency_books_both_sides(tmp_path):
    path = _write(tmp_path, "T1,02,trade,,ZEUR,-100.00,1.00", "T1,02,trade,,ZUSD,120.00,2.00")

    totals = _totals(_load(tmp_path, _extract(path)))

    assert totals[ACCOUNTS.cash, "EUR"] == D(-101)
    assert totals[ACCOUNTS.cash, "USD"] == D(118)


def test_a_trade_with_one_side_is_an_error(tmp_path):
    path = _write(tmp_path, "T1,02,trade,,ZUSD,-100,1")

    with pytest.raises(exceptions.Error, match="T1"):
        _extract(path)


@pytest.mark.parametrize("kind", ["staking,", "earn,reward"])
def test_a_reward_is_income_at_the_close_net_of_krakens_share(tmp_path, kind):
    path = _write(tmp_path, f"R1,02,{kind},DOT.S,1.25,0.25")

    (reward,) = _load(tmp_path, _extract(path))

    totals = _totals([reward])
    assert totals[ACCOUNTS.coins, "DOT"] == D(1)
    assert totals[ACCOUNTS.rewards, "USD"] == D(-5)


def test_a_reward_in_a_currency_is_cash(tmp_path):
    path = _write(tmp_path, "R1,02,earn,reward,USD.M,0.5,0")

    (reward,) = _load(tmp_path, _extract(path))

    assert _totals([reward])[ACCOUNTS.cash, "USD"] == D("0.5")


def test_a_reversed_reward_takes_the_coins_back(tmp_path):
    path = _write(tmp_path, "R1,02,earn,reward,DOT,1,0", "R2,03,earn,reward,DOT,-1,0")

    totals = _totals(_load(tmp_path, _extract(path)))

    assert totals[ACCOUNTS.coins, "DOT"] == 0
    assert totals[ACCOUNTS.rewards, "USD"] == 0


def test_a_reward_that_kraken_keeps_is_left_out(tmp_path):
    assert not _extract(_write(tmp_path, "R1,02,earn,reward,DOT,0.1,0.1"))


def test_krakens_own_usd_value_wins_over_the_close(tmp_path):
    header = f"{_HEADER},amountusd"
    path = tmp_path / "ledgers.csv"
    path.write_text(
        f"{header}\n"
        "L1,R1,2030-01-02 10:00:00,staking,,currency,DOT,1.25,0.25,0,7.5\n"
        "L2,R2,2030-01-03 10:00:00,staking,,currency,DOT,1,0,0,\n"
    )

    valued, blank = _load(tmp_path, _extract(str(path)))

    assert _totals([valued])[ACCOUNTS.rewards, "USD"] == D(-6)
    assert _totals([blank])[ACCOUNTS.rewards, "USD"] == D(-5)


def test_a_coin_without_a_price_costs_zero_and_is_reported(tmp_path, caplog):
    path = _write(tmp_path, "R1,02,staking,,NEW,1,0")

    (reward,) = _load(tmp_path, _extract(path))

    assert reward.postings[0].cost.number == 0
    assert "No price near that day" in caplog.text


def test_a_price_under_the_coins_own_name_is_not_used(tmp_path):
    path = _write(tmp_path, "R1,02,staking,,DOT,1,0")
    unrelated = {"DOT": HISTORIES["DOT"]._replace(ticker="DOT")}

    (reward,) = _load(tmp_path, _extract(path, unrelated))

    assert reward.postings[0].cost.number == 0


def test_a_buy_of_many_cheap_coins_balances(tmp_path):
    path = _write(tmp_path, "T1,02,trade,,ZUSD,-99.9900,0", "T1,02,trade,,DOT,1234567.1,0")

    assert _load(tmp_path, _extract(path))


def test_the_order_of_a_trades_rows_does_not_change_its_id(tmp_path):
    rows = ["T1,02,trade,,ZUSD,-300,1", "T1,02,trade,,XXBT,3,0"]

    (first,) = _extract(_write(tmp_path, *rows))
    (swapped,) = _extract(_write(tmp_path, *reversed(rows)))

    assert first.meta[identity.META_KEY] == swapped.meta[identity.META_KEY]


def test_a_row_with_only_a_fee_books_the_fee(tmp_path):
    path = _write(tmp_path, "D1,02,deposit,,XXBT,1,0", "F1,03,transfer,,XXBT,0,0.1")

    _, fee = _load(tmp_path, _extract(path))

    assert _totals([fee])[ACCOUNTS.fees, "USD"] == D(10)


def test_moves_between_krakens_products_are_left_out(tmp_path):
    path = _write(
        tmp_path,
        "M1,02,transfer,spottostaking,DOT,-1,0",
        "M2,02,transfer,stakingfromspot,DOT.S,1,0",
        "M3,03,earn,migration,DOT.S,-1,0",
        "M3,03,earn,migration,DOT,1,0",
    )

    assert not _extract(path)


def test_a_pending_row_is_left_out(tmp_path):
    path = tmp_path / "ledgers.csv"
    path.write_text(f"{_HEADER}\n,A1,2030-01-02 10:00:00,deposit,,currency,DOT,1,0,\n")

    assert not _extract(str(path))


def test_a_bank_transfer_keeps_its_fee_apart(tmp_path):
    path = _write(tmp_path, "W1,02,withdrawal,,ZEUR,-100,2")

    move, fee = _load(tmp_path, _extract(path))

    assert move.flag == "!"
    assert _totals([move])[UNCATEGORIZED, "EUR"] == D(100)
    assert _totals([fee])[ACCOUNTS.fees, "EUR"] == D(2)


def test_a_coin_arrives_at_the_close_and_leaves_at_its_cost(tmp_path):
    path = _write(tmp_path, "D1,02,deposit,,XXBT,2,0", "W1,03,withdrawal,,XXBT,-1,0")
    histories = {
        "BTC": HISTORIES["BTC"]._replace(
            closes={datetime.date(2030, 1, 2): D(100), datetime.date(2030, 1, 3): D(150)}
        )
    }

    arrival, leaving = _load(tmp_path, _extract(path, histories))

    assert _totals([arrival])[UNCATEGORIZED, "USD"] == D(-200)
    assert _totals([leaving])[UNCATEGORIZED, "USD"] == D(100)


def test_coins_leave_lots_that_cost_different_currencies(tmp_path):
    path = _write(
        tmp_path,
        "T1,02,trade,,ZEUR,-90,0",
        "T1,02,trade,,XXBT,1,0",
        "D1,03,deposit,,XXBT,1,0",
        "W1,04,withdrawal,,XXBT,-1.5,0",
        "T2,05,trade,,XXBT,-0.5,0",
        "T2,05,trade,,ZEUR,45,0",
    )

    loaded = _load(tmp_path, _extract(path))

    (leaving,) = [entry for entry in loaded if entry.narration == "Withdrawal BTC"]
    totals = _totals([leaving])
    assert totals[UNCATEGORIZED, "EUR"] == D(90)
    assert totals[UNCATEGORIZED, "USD"] == D(50)
    assert _totals(loaded)[ACCOUNTS.coins, "BTC"] == 0


def test_an_unknown_row_is_left_for_a_person(tmp_path):
    path = _write(tmp_path, "C1,02,transfer,delistingconversion,DOT,1,0")

    (entry,) = _load(tmp_path, _extract(path))

    assert entry.flag == "!"
    assert entry.meta["bank-type"] == "transfer:delistingconversion"


def test_a_reimport_is_all_duplicates(tmp_path):
    path = _write(
        tmp_path,
        "T1,02,trade,,ZUSD,-300,1",
        "T1,02,trade,,XXBT,3,0",
        "W1,03,withdrawal,,XXBT,-1,0.1",
        "R1,04,staking,,DOT.S,1,0",
    )
    importer = kraken.Importer(ACCOUNTS, HISTORIES)
    first = importer.extract(path, [])
    again = importer.extract(path, [])

    importer.deduplicate(again, first)

    assert len({entry.meta[identity.META_KEY] for entry in first}) == 4
    assert all(entry.meta[extract.DUPLICATE] for entry in again)

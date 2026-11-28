import datetime
import decimal
import json
import textwrap

from beancount import loader

from pybank import stock_history

D = decimal.Decimal

# 23:00 UTC is the morning of the next day at an exchange 10 hours ahead.
DAY_1, DAY_2, DAY_3 = 1893452400, 1893538800, 1893625200

CHART = {
    "chart": {
        "error": None,
        "result": [
            {
                "events": {
                    "splits": {str(DAY_3): {"date": DAY_3, "denominator": 1, "numerator": 4}}
                },
                "indicators": {"quote": [{"close": [25.1234567, None, 26.5]}]},
                "meta": {"currency": "USD", "gmtoffset": 36000},
                "timestamp": [DAY_1, DAY_2, DAY_3],
            }
        ],
    }
}


class _Response:
    status_code = 200
    text = json.dumps(CHART)

    def json(self, parse_float):
        return json.loads(self.text, parse_float=parse_float)


class _Session:
    def __init__(self):
        self.urls = []

    def get(self, url, params, timeout):
        self.urls.append(url)
        if url.endswith("BAD"):
            raise ConnectionError("down")
        return _Response()


def test_fetch_gives_the_closes_as_traded_before_a_split():
    session = _Session()

    history = stock_history.fetch(session, "ABC.X")

    assert session.urls == ["https://query1.finance.yahoo.com/v8/finance/chart/ABC.X"]
    assert history == stock_history.History(
        closes={datetime.date(2030, 1, 1): D("100.4938"), datetime.date(2030, 1, 3): D("26.5000")},
        currency="USD",
        splits=[stock_history.Split(datetime.date(2030, 1, 3), 4, 1)],
        ticker="ABC.X",
    )


def test_held_symbols_are_the_commodities_held_at_cost(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        textwrap.dedent("""\
            2030-01-01 open Assets:Broker
            2030-01-01 open Assets:Cash
            2030-01-01 open Assets:Fx
            2030-01-01 commodity USD
              price: "CHF:pybank.ecb_rates/USD-CHF"
            2030-01-01 commodity XYZ
              price: "USD:yahoo/XYZ.SW"
            2030-01-02 * "Buy"
              Assets:Broker  1 ABC {10 USD}
              Assets:Broker  1 XYZ {10 USD}
              Assets:Cash   -20 USD
            2030-01-02 * "Exchange"
              Assets:Fx      10 USD {0.9 CHF}
              Assets:Cash    -9 CHF
        """)
    )
    entries, errors, _ = loader.load_file(str(ledger))
    assert not errors

    assert stock_history.held_symbols(entries) == {"ABC": "ABC", "XYZ": "XYZ.SW"}


def test_a_failed_ticker_keeps_its_old_history():
    old = stock_history.History(closes={}, currency="USD", splits=[], ticker="BAD")
    histories = {"XYZ": old}

    failures = stock_history.refresh(_Session(), {"ABC": "ABC", "XYZ": "BAD"}, histories)

    assert list(failures) == ["XYZ"]
    assert histories["XYZ"] is old
    assert histories["ABC"].ticker == "ABC"


def test_a_saved_history_loads_back(tmp_path):
    path = tmp_path / "history.json"
    histories = {"ABC": stock_history.fetch(_Session(), "ABC")}

    stock_history.save(path, histories)

    assert stock_history.load(path) == histories


def test_a_missing_cache_loads_empty(tmp_path):
    assert stock_history.load(tmp_path / "missing.json") == {}

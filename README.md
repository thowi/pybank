Python modules and scripts to download bank statements and import them into
Beancount.

# Set up the virtual environment and install requirements.

I'm using `uv` to create a virtual environment and install the dependencies:
```bash
$ uv venv
$ source .venv/bin/activate
$ uv sync
```

I recommend using (direnv)[https://direnv.net/] to automatically activate the
environment in your shell when entering the directory. Setup for this project:
```
$ echo 'export VIRTUAL_ENV=".venv"\nlayout python' > .envrc
$ direnv allow
```

# Run

Two entry points, `pybank-import` and `pybank-fetch`. Run either with
`--help` for details.

```bash
$ uv run pybank-import --config "$config" extract "$statements" > "$outfile"
```

# Configuration

`pybank-import` reads a TOML file, mostly one section per institution. An
institution without a section is not imported.

## Institutions

Each section names the accounts to book to:

```toml
[ibkr]
cash = "Assets:IBKR:Cash"
securities = "Assets:IBKR:Securities"

[morganstanley]
cash = "Assets:MorganStanley:Cash"
securities = "Assets:MorganStanley:Securities"
vest = "Income:Salary:Stocks"

[morganstanley.plans]  # The stock of each plan in the report.
"Example Plan" = "ABCD"

[morganstanley_statements]
cash = "Assets:MorganStanley:Cash"
```

`[morganstanley]` reads the CSV activity report, for the vests and sales.
`[morganstanley_statements]` reads the quarterly PDF statements, for the
dividends and the US tax on them. It supports one stock, and not the older
statements with another layout.

The activity report can hold dividends too. If both sources cover one, limit
a section with a [date range](#date-range).

## Shared accounts

The optional `[accounts]` table names the accounts that several importers
book to. Each key is optional:

```toml
[accounts]
bank_fees = "Expenses:Fees:Bank"
fx_fees = "Expenses:Fees:ForeignExchange"  # The spread of a conversion.
opening_balances = "Equity:Opening-Balances"
withholding_tax = "Expenses:Taxes:Withholding"
```

`[ibkr]`, `[morganstanley_statements]`, `[schwab.brokerage]` and
`[schwab.eac]` can name their own `withholding_tax`.

## Date range

Every institution's section takes an optional `from` and `until`, both days
included. Rows outside that range are dropped. Use it when two sources cover
the same rows, such as after a move to another broker:

```toml
[morganstanley]
until = 2020-12-31
```

Put them in the section itself, not in a subtable such as
`[morganstanley.plans]`.

# Development

```bash
$ uv run pytest
$ uv run ruff check
$ uv run ruff format
```

The review page of `pybank-import review-ui` is a React app in `web/`. Its
build goes into `src/pybank/web/static/`:
```bash
$ cd web && npm install && npm run build
```

# Web scrapers

The selenium scrapers under `src/pybank/download` are unmaintained. They are
kept for reference until replaced, see `docs/plans`. They need:
```bash
$ brew install geckodriver chromedriver
```

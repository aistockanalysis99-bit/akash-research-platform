"""Signal Desk — 24/7 news-driven long/short signals with a paper book.

A self-contained, additive module. It never places a broker order: every
"trade" here is a paper entry priced off real quotes, kept so the strategy can
prove itself for a few months before any live capital is considered.

    config.py    tunable rules (stored in the shared settings table, `desk_*`)
    store.py     SQLite tables: universe, news seen, signals, trades, events
    rules.py     pure maths: ATR, coverable-move score, sizing, entry/exit rules
    market.py    FMP quotes (regular + extended-hours bid/ask), bars, news
    universe.py  daily ranking that picks the 20-30 stocks worth watching
    brain.py     the two LLM steps (triage, deep read) on the local DGX model
    engine.py    the cycles the scheduler runs: news, mark, universe refresh
    stats.py     live results: win rate, expectancy, equity curve, go-live gate
"""

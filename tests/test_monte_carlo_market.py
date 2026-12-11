"""Unit tests for Monte Carlo market parsing (Phase 7) — no network."""

from unittest.mock import patch

import pytest

from src.monte_carlo.market import extract_strike, fetch_orderbook, yes_token_id
from src.trading.strategies import MarketSnapshot, MonteCarloStrategy


class TestExtractStrike:
    def test_above_dollars(self):
        assert extract_strike("Will Bitcoin be above $58,000 on Feb 23?") == 58000.0

    def test_decimal_strike(self):
        assert extract_strike("BTC above $23,456.78 at end of September?") == 23456.78

    def test_reach(self):
        assert extract_strike("Will BTC price reach $70,000 before November?") == 70000.0

    def test_k_suffix(self):
        assert extract_strike("ETH over 100k by year end?") == 100000.0

    def test_no_strike_returns_none(self):
        assert extract_strike("Will Xi Jinping out before 2027?") is None

    def test_empty_returns_none(self):
        assert extract_strike("") is None


class TestYesTokenId:
    def test_json_string_tokens(self):
        m = {"clobTokenIds": '["111", "222"]'}
        assert yes_token_id(m) == "111"

    def test_list_tokens(self):
        assert yes_token_id({"clobTokenIds": ["111", "222"]}) == "111"

    def test_missing_returns_none(self):
        assert yes_token_id({}) is None
        assert yes_token_id({"clobTokenIds": "not-json"}) is None


class _FakeResp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class TestFetchOrderbook:
    def test_best_bid_ask_selected(self):
        payload = {
            "bids": [{"price": "0.61", "size": "100"}, {"price": "0.62", "size": "50"}],
            "asks": [{"price": "0.65", "size": "200"}, {"price": "0.64", "size": "80"}],
        }
        with patch("src.monte_carlo.market.requests.get", return_value=_FakeResp(200, payload)):
            book = fetch_orderbook("tok123")
        assert book is not None
        assert book.best_bid == 0.62
        assert book.best_ask == 0.64
        assert book.bid_size == 50.0
        assert book.ask_size == 80.0

    def test_http_error_returns_none(self):
        with patch("src.monte_carlo.market.requests.get", return_value=_FakeResp(404, {})):
            assert fetch_orderbook("tok123") is None

    def test_network_error_returns_none(self):
        with patch("src.monte_carlo.market.requests.get", side_effect=ConnectionError("down")):
            assert fetch_orderbook("tok123") is None

    def test_empty_book_returns_none(self):
        with patch("src.monte_carlo.market.requests.get", return_value=_FakeResp(200, {"bids": [], "asks": []})):
            assert fetch_orderbook("tok123") is None


class TestStrategyPhase7:
    def _snap(self, question, metadata=None):
        return MarketSnapshot(
            market_id="m1", prices=[0.6] * 30, volumes=[1000.0] * 30,
            current_price=0.6, days_left=30, question=question,
            metadata=metadata or {},
        )

    def test_no_strike_holds(self):
        sig = MonteCarloStrategy(n_sims=100).generate_signal(
            self._snap("Will Xi Jinping out before 2027?")
        )
        assert sig.action.value == "HOLD"
        assert "no parseable strike" in sig.reason

    def test_strike_without_token_holds(self):
        sig = MonteCarloStrategy(n_sims=100).generate_signal(
            self._snap("Will Bitcoin be above $60,000 today?")
        )
        assert sig.action.value == "HOLD"
        assert "no YES token id" in sig.reason

    def test_bad_book_holds(self):
        snap = self._snap(
            "Will Bitcoin be above $60,000 today?",
            metadata={"yes_token_id": "999999999999999999999999"},
        )
        with patch("src.monte_carlo.market.requests.get", return_value=_FakeResp(404, {})):
            sig = MonteCarloStrategy(n_sims=100).generate_signal(snap)
        assert sig.action.value == "HOLD"
        assert "L2 book unavailable" in sig.reason

    def test_real_book_dry_run_holds_with_metadata(self):
        payload = {
            "bids": [{"price": "0.58", "size": "500"}],
            "asks": [{"price": "0.60", "size": "500"}],
        }
        snap = self._snap(
            "Will Bitcoin be above $60,000 today?",
            metadata={"yes_token_id": "tok-real"},
        )
        with patch("src.monte_carlo.market.requests.get", return_value=_FakeResp(200, payload)):
            sig = MonteCarloStrategy(n_sims=2000).generate_signal(snap)
        # Dry-run is default-true in config → HOLD but with sizing metadata
        assert sig.action.value == "HOLD"
        assert sig.metadata.get("dry_run") is True
        assert "size_shares" in sig.metadata

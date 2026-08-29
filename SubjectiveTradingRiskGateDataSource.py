import sys
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from subjective_abstract_data_source_package import SubjectiveDataSource

from trading_contracts.order import validate_order
from trading_contracts.plugin_support import as_bool, icon_for


class SubjectiveTradingRiskGateDataSource(SubjectiveDataSource):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        connection = self._connection
        self.max_notional = Decimal(str(connection.get("max_notional_usdt", 25)))
        self.max_position_pct = Decimal(str(connection.get("max_position_pct", 0.1)))
        self.max_open_symbols = int(connection.get("max_open_symbols", 5))
        self.cooldown_sec = int(connection.get("cooldown_sec", 60))
        self.allow_quote = str(connection.get("allow_quote", "USDT")).upper()
        self.allow_futures = as_bool(connection.get("allow_futures", False))
        self.max_leverage = int(connection.get("max_leverage", 2))
        self.fee_slippage_buffer_pct = Decimal(str(connection.get("fee_slippage_buffer_pct", 0.2)))
        self._last_order = {}

    @classmethod
    def connection_schema(cls):
        return {
            "max_notional_usdt": {"type": "number", "label": "Max Notional USDT", "default": 25, "min": 0},
            "max_position_pct": {"type": "number", "label": "Max Position Fraction", "default": 0.1, "min": 0, "max": 1},
            "max_open_symbols": {"type": "int", "label": "Max Open Symbols", "default": 5, "min": 1},
            "cooldown_sec": {"type": "int", "label": "Cooldown Seconds", "default": 60, "min": 0},
            "allow_quote": {"type": "text", "label": "Allowed Quote", "default": "USDT"},
            "allow_futures": {"type": "bool", "label": "Allow Futures", "default": False},
            "max_leverage": {"type": "int", "label": "Max Leverage", "default": 2, "min": 1},
            "fee_slippage_buffer_pct": {"type": "number", "label": "Fee and Slippage Buffer Percent", "default": 0.2, "min": 0, "max": 100},
            "max_entry_slippage_pct": {"type": "number", "label": "Max Entry Slippage Percent", "default": 1.0},
            "trade_new_listings": {"type": "bool", "label": "Trade New Listings", "default": False},
        }

    @classmethod
    def request_schema(cls):
        return {"orders": {"type": "array", "label": "Candidate Orders"}, "rejected": {"type": "array", "label": "Prior Rejections"}, "market": {"type": "object", "label": "Market Event"}, "portfolio": {"type": "object", "label": "Portfolio"}, "valid_spot_symbols": {"type": "array", "label": "Valid Spot Symbols"}, "valid_futures_symbols": {"type": "array", "label": "Valid Futures Symbols"}, "strategy": {"type": "text", "label": "Strategy"}, "market_ts": {"type": "text", "label": "Market Timestamp"}}

    @classmethod
    def output_schema(cls):
        return {"orders": {"type": "array", "label": "Accepted Orders"}, "rejected": {"type": "array", "label": "Rejected Orders"}, "market_ts": {"type": "text", "label": "Market Timestamp"}, "strategy": {"type": "text", "label": "Strategy"}}

    @classmethod
    def icon(cls):
        return icon_for(__file__)

    @staticmethod
    def _free_quote(portfolio, quote):
        for balance in (portfolio or {}).get("balances", []):
            if str(balance.get("asset", "")).upper() == quote:
                return Decimal(str(balance.get("free", 0)))
        return None

    def run(self, request):
        request = request or {}
        market = request.get("market") or request.get("event") or {}
        if isinstance(market, dict) and isinstance(market.get("event"), dict):
            market = market["event"]
        try:
            mark = Decimal(str(request.get("mark_price") or market.get("last") or market.get("close") or 0))
            now = float(request.get("now", time.time()))
        except (ArithmeticError, TypeError, ValueError):
            mark, now = Decimal("0"), time.time()
        portfolio = request.get("portfolio") or {}
        open_symbols = set()
        for item in portfolio.get("positions", []):
            try:
                if Decimal(str(item.get("positionAmt", item.get("qty", 0)))) != 0:
                    open_symbols.add(str(item.get("symbol", "")).upper())
            except ArithmeticError:
                continue
        for balance in portfolio.get("balances", []):
            asset = str(balance.get("asset", "")).upper()
            try:
                if asset and asset != self.allow_quote and Decimal(str(balance.get("free", 0))) + Decimal(str(balance.get("locked", 0))) > 0:
                    open_symbols.add(f"{asset}{self.allow_quote}")
            except ArithmeticError:
                continue
        cap = self.max_notional
        free_quote = self._free_quote(portfolio, self.allow_quote)
        if free_quote is not None:
            cap = min(cap, free_quote * self.max_position_pct)
        cap *= max(Decimal("0"), Decimal("1") - self.fee_slippage_buffer_pct / Decimal("100"))
        accepted, rejected = [], list(request.get("rejected") or [])
        valid_spot = {str(value).upper() for value in request.get("valid_spot_symbols", [])}
        valid_futures = {str(value).upper() for value in request.get("valid_futures_symbols", [])}
        market_symbol = str(market.get("symbol", "")).upper() if isinstance(market, dict) else ""
        accepted_symbols = set()
        client_order_ids = set()
        for candidate in request.get("orders") or []:
            try:
                order = validate_order(candidate)
                symbol = order["symbol"]
                if order["client_order_id"] in client_order_ids:
                    raise ValueError("duplicate client_order_id in order sequence")
                if not symbol.endswith(self.allow_quote):
                    raise ValueError(f"symbol quote must be {self.allow_quote}")
                if order["market"] == "futures" and not self.allow_futures:
                    raise ValueError("futures disabled")
                universe = valid_futures if order["market"] == "futures" else valid_spot
                if universe and symbol not in universe:
                    raise ValueError("symbol unavailable on Binance market")
                if not universe and symbol != market_symbol:
                    raise ValueError("symbol not verified by Binance market input")
                if order.get("leverage") and order["leverage"] > self.max_leverage:
                    order["leverage"] = self.max_leverage
                if symbol not in accepted_symbols and now - self._last_order.get(symbol, float("-inf")) < self.cooldown_sec:
                    raise ValueError("symbol cooldown active")
                if symbol not in open_symbols and len(open_symbols) >= self.max_open_symbols:
                    raise ValueError("max_open_symbols reached")
                if order.get("quote_amt") is not None:
                    if cap <= 0:
                        raise ValueError("notional cap is zero")
                    order["quote_amt"] = format(min(Decimal(order["quote_amt"]), cap), "f")
                elif mark > 0:
                    notional = Decimal(order["qty"]) * mark
                    if notional > cap:
                        order["qty"] = format(cap / mark, "f")
                elif order["side"] == "BUY":
                    raise ValueError("mark price required for base-quantity buy risk check")
                validate_order(order)
                accepted.append(order)
                client_order_ids.add(order["client_order_id"])
                accepted_symbols.add(symbol)
                open_symbols.add(symbol)
            except Exception as exc:
                rejected.append({"order": candidate, "reason": str(exc)})
        for symbol in accepted_symbols:
            self._last_order[symbol] = now
        return {"orders": accepted, "rejected": rejected, "market_ts": str(request.get("market_ts") or market.get("ts") or ""), "strategy": str(request.get("strategy") or "unknown")}

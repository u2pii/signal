# -*- coding: utf-8 -*-
"""币安合约 REST API 客户端（HMAC SHA256 签名）

只用标准库。支持主网和测试网：
  BinanceFutures(key, secret)                         # 主网 fapi.binance.com
  BinanceFutures(key, secret, base=TESTNET)           # 测试网
"""
import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request

FAPI = "https://fapi.binance.com"
# 官方文档（2026-12）：合约演示（testnet）地址改成了 demo-fapi
TESTNET = "https://demo-fapi.binance.com"
TESTNET_OLD = "https://testnet.binancefuture.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


class APIError(Exception):
    def __init__(self, code, msg, raw=""):
        self.code = code
        self.msg = msg
        self.raw = raw
        super().__init__("币安 API 错误 %s: %s" % (code, msg))


class BinanceFutures:
    def __init__(self, api_key="", api_secret="", base=FAPI):
        self.key = api_key
        self.secret = api_secret
        self.base = base.rstrip("/")

    # ---------- 底层 ----------
    def _open(self, req, timeout=20):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            try:
                d = json.loads(body)
                raise APIError(d.get("code"), d.get("msg", ""), body)
            except APIError:
                raise
            except Exception:
                raise APIError(e.code, body[:200], body)

    def public(self, path, **params):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        return self._open(req)

    def signed(self, method, path, **params):
        if not self.key or not self.secret:
            raise APIError(-1, "没有 API key / secret")
        params = dict(params)
        params["timestamp"] = int(time.time() * 1000)
        params.setdefault("recvWindow", 5000)
        query = urllib.parse.urlencode(params)
        sig = hmac.new(self.secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
        url = self.base + path + "?" + query + "&signature=" + sig
        req = urllib.request.Request(url, headers={"User-Agent": UA, "X-MBX-APIKEY": self.key},
                                     method=method)
        return self._open(req)

    # ---------- 账户 ----------
    def account(self):
        return self.signed("GET", "/fapi/v2/account")

    def balance(self):
        a = self.account()
        return {"wallet": float(a.get("totalWalletBalance", 0)),
                "available": float(a.get("availableBalance", 0)),
                "unrealized": float(a.get("totalUnrealizedProfit", 0)),
                "margin": float(a.get("totalMarginBalance", 0))}

    def exchange_info(self):
        return self.public("/fapi/v1/exchangeInfo")

    def position_risk(self, symbol=None):
        p = {"symbol": symbol} if symbol else {}
        d = self.signed("GET", "/fapi/v2/positionRisk", **p)
        return d if isinstance(d, list) else [d]

    def open_orders(self, symbol=None):
        p = {"symbol": symbol} if symbol else {}
        return self.signed("GET", "/fapi/v1/openOrders", **p)

    # ---------- 设置 ----------
    def set_leverage(self, symbol, leverage):
        return self.signed("POST", "/fapi/v1/leverage", symbol=symbol, leverage=int(leverage))

    def set_margin_type(self, symbol, margin_type="ISOLATED"):
        try:
            return self.signed("POST", "/fapi/v1/marginType", symbol=symbol, marginType=margin_type)
        except APIError as e:
            if e.code == -4046:   # 已经是这个模式
                return None
            raise

    # ---------- 下单 ----------
    def market_order(self, symbol, side, quantity):
        return self.signed("POST", "/fapi/v1/order", symbol=symbol, side=side,
                           type="MARKET", quantity=quantity)

    def stop_market(self, symbol, side, stop_price, close_position=True):
        p = dict(symbol=symbol, side=side, type="STOP_MARKET",
                 stopPrice=stop_price, workingType="MARK_PRICE")
        if close_position:
            p["closePosition"] = "true"
        return self.signed("POST", "/fapi/v1/order", **p)

    def take_profit_market(self, symbol, side, stop_price, close_position=True):
        p = dict(symbol=symbol, side=side, type="TAKE_PROFIT_MARKET",
                 stopPrice=stop_price, workingType="MARK_PRICE")
        if close_position:
            p["closePosition"] = "true"
        return self.signed("POST", "/fapi/v1/order", **p)

    def cancel_order(self, symbol, order_id):
        return self.signed("DELETE", "/fapi/v1/order", symbol=symbol, orderId=order_id)

    def cancel_all(self, symbol):
        return self.signed("DELETE", "/fapi/v1/allOpenOrders", symbol=symbol)

    # ---------- 公开行情 ----------
    def klines(self, symbol, interval="1d", limit=200):
        return self.public("/fapi/v1/klines", symbol=symbol, interval=interval, limit=limit)

    def ticker_price(self, symbol):
        d = self.public("/fapi/v1/ticker/price", symbol=symbol)
        return float(d["price"])

    def mark_price(self, symbol):
        d = self.public("/fapi/v1/premiumIndex", symbol=symbol)
        return float(d["markPrice"])

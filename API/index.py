import json, urllib.request, urllib.parse, ssl, os, time, gzip, io, csv, re, math, statistics
from datetime import datetime, timedelta
from http.cookiejar import CookieJar
from flask import Flask, request, jsonify

app = Flask(__name__)

DHAN_BASE = "https://api.dhan.co/v2"
SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"

eq_map = {}
fut_map = {}
scrip_loaded = False
ctx = ssl.create_default_context()

HEADERS_YAHOO = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}
_yahoo_crumb = {"crumb": None, "cookie": None, "ts": 0}

def _get_yahoo_crumb():
    now = time.time()
    if _yahoo_crumb["crumb"] and (now - _yahoo_crumb["ts"]) < 3600:
        return _yahoo_crumb["crumb"], _yahoo_crumb["cookie"]
    try:
        cj = CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), urllib.request.HTTPSHandler(context=ctx))
        req = urllib.request.Request("https://finance.yahoo.com/", headers=HEADERS_YAHOO)
        opener.open(req, timeout=5)
        req2 = urllib.request.Request("https://query2.finance.yahoo.com/v1/test/getcrumb", headers=HEADERS_YAHOO)
        crumb = opener.open(req2, timeout=5).read().decode().strip()
        if crumb:
            _yahoo_crumb["crumb"] = crumb
            _yahoo_crumb["cookie"] = "; ".join(f"{c.name}={c.value}" for c in cj)
            _yahoo_crumb["ts"] = now
            return crumb, _yahoo_crumb["cookie"]
    except Exception: pass
    return None, None

def ensure_scrip_master():
    global eq_map, fut_map, scrip_loaded
    if scrip_loaded: return
    try:
        req = urllib.request.Request(SCRIP_MASTER_URL, headers={"User-Agent": "Mozilla/5.0"})
        r = urllib.request.urlopen(req, timeout=10, context=ctx)
        raw = gzip.decompress(r.read()) if "gzip" in r.headers.get("Content-Encoding", "") else r.read()
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8", errors="ignore")))
        
        eq_temp, fut_rows = {}, []
        for row in reader:
            if row.get("SEM_EXM_EXCH_ID", "").strip() != "NSE": continue
            inst = row.get("SEM_INSTRUMENT_NAME", "").strip().upper()
            sym = row.get("SEM_TRADING_SYMBOL", "").strip()
            sec_id = row.get("SEM_SMST_SECURITY_ID", "").strip()
            if not sec_id or not sym: continue
            if inst == "EQUITY" and sym.upper() not in eq_temp: eq_temp[sym.upper()] = sec_id
            elif inst == "FUTSTK": fut_rows.append(row)

        eq_symbols = set(eq_temp.keys())
        fut_temp = {}
        for row in fut_rows:
            sym = row.get("SEM_TRADING_SYMBOL", "").strip().upper()
            base = next((eq_sym for eq_sym in sorted(eq_symbols, key=len, reverse=True) if sym.startswith(eq_sym) and (len(sym) == len(eq_sym) or not sym[len(eq_sym)].isalpha())), None)
            if not base:
                m = re.match(r'^([A-Z&]+?)(?:\d{2}[A-Z]{3}|\s|$)', sym)
                if m and m.group(1) in eq_symbols: base = m.group(1)
            if base:
                fut_temp.setdefault(base, []).append({
                    "security_id": row.get("SEM_SMST_SECURITY_ID", "").strip(),
                    "expiry": row.get("SEM_EXPIRY_DATE", "").strip(),
                    "trading_symbol": row.get("SEM_TRADING_SYMBOL", "").strip(),
                    "lot_size": row.get("SEM_LOT_UNITS", "").strip()
                })

        today = datetime.now().strftime("%Y-%m-%d")
        for key, contracts in fut_temp.items():
            valid = sorted([c for c in contracts if c["expiry"] >= today], key=lambda c: c["expiry"])
            fut_map[key] = valid[0] if valid else sorted(contracts, key=lambda c: c["expiry"], reverse=True)[0]
        
        eq_map = eq_temp
        scrip_loaded = True
    except Exception as e: print("Scrip Master Error:", e)

def find_security_ids(symbol):
    sym = symbol.upper().strip()
    return eq_map.get(sym), fut_map.get(sym)

def dhan_post(path, body):
    client_id = request.headers.get("X-Dhan-Client-Id")
    access_token = request.headers.get("X-Dhan-Token")
    if not client_id or not access_token: return None

    try:
        req = urllib.request.Request(DHAN_BASE + path, data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "Accept": "application/json",
            "access-token": access_token, "client-id": str(client_id), "User-Agent": "Mozilla/5.0"
        }, method="POST")
        r = urllib.request.urlopen(req, timeout=5, context=ctx)
        raw = gzip.decompress(r.read()) if "gzip" in r.headers.get("Content-Encoding", "") else r.read()
        return json.loads(raw)
    except Exception as e: return {"error": str(e)}

def fetch_futures_quote(fut_info):
    if not fut_info: return None
    sec_id = int(fut_info["security_id"])
    for endpoint in ["/marketfeed/quote", "/marketfeed/full"]:
        resp = dhan_post(endpoint, {"NSE_FNO": [sec_id]})
        if not resp or not isinstance(resp, dict) or "error" in resp: continue
        quote = None
        if "data" in resp:
            quote = resp["data"].get("NSE_FNO", {}).get(str(sec_id))
            if not quote:
                for v in resp["data"].get("NSE_FNO", {}).values():
                    if isinstance(v, dict) and ("last_price" in v or "ltp" in v):
                        quote = v
                        break
        elif "NSE_FNO" in resp:
            quote = resp["NSE_FNO"].get(str(sec_id))
        
        if quote:
            if "ltp" in quote and "last_price" not in quote: quote["last_price"] = quote["ltp"]
            return quote
    return None

def fetch_dhan_historical_oi(fut_info, days=30):
    if not fut_info: return None
    sec_id = int(fut_info["security_id"])
    today = datetime.now()
    from_date = (today - timedelta(days=days)).strftime("%Y-%m-%d")
    to_date = today.strftime("%Y-%m-%d")

    resp = dhan_post("/charts/historical", {
        "securityId": str(sec_id), "exchangeSegment": "NSE_FNO",
        "instrument": "FUTIDX", "expiryCode": 0, "oi": True,
        "fromDate": from_date, "toDate": to_date
    })
    if not resp or "error" in resp:
        resp = dhan_post("/charts/historical", {
            "securityId": str(sec_id), "exchangeSegment": "NSE_FNO",
            "instrument": "FUTSTK", "expiryCode": 0, "oi": True,
            "fromDate": from_date, "toDate": to_date
        })
    if not resp or "error" in resp: return None

    oi_list = resp.get("oi") or resp.get("open_interest") or []
    timestamps = resp.get("timestamp") or resp.get("timestamps") or []
    closes = resp.get("close") or []
    
    if oi_list and timestamps: return {"oi": oi_list, "timestamps": timestamps, "closes": closes}
    return resp

def fetch_option_chain(eq_id, symbol):
    if not eq_id: return None
    expiry_resp = dhan_post("/optionchain/expirylist", {"UnderlyingScrip": int(eq_id), "UnderlyingSeg": "NSE_EQ"})
    if not expiry_resp or "error" in expiry_resp: return None
    
    expiry_list = expiry_resp.get("data") if isinstance(expiry_resp, dict) else expiry_resp
    if not isinstance(expiry_list, list) or not expiry_list: return None

    today = datetime.now().strftime("%Y-%m-%d")
    future = sorted([e for e in expiry_list if isinstance(e, str) and e >= today])
    expiry_date = future[0] if future else sorted(expiry_list)[-1]
    
    return dhan_post("/optionchain", {"UnderlyingScrip": int(eq_id), "UnderlyingSeg": "NSE_EQ", "Expiry": expiry_date})

def process_option_chain(oc_raw):
    result = {}
    oc_data = oc_raw.get("data", oc_raw) if isinstance(oc_raw, dict) else oc_raw
    if not isinstance(oc_data, dict) or "oc" not in oc_data: return result
    
    oc = oc_data["oc"]
    if not isinstance(oc, dict): return result

    max_ce, max_pe = {"strike": None, "oi": 0}, {"strike": None, "oi": 0}
    tot_ce = tot_pe = prev_ce = prev_pe = 0

    for strike_str, sdata in oc.items():
        try: strike = float(strike_str)
        except: continue
        if not isinstance(sdata, dict): continue

        ce, pe = sdata.get("ce", {}), sdata.get("pe", {})
        ce_oi, pe_oi = ce.get("oi", 0), pe.get("oi", 0)
        tot_ce += ce_oi
        tot_pe += pe_oi
        prev_ce += (ce.get("previous_oi") or ce.get("prev_oi") or 0)
        prev_pe += (pe.get("previous_oi") or pe.get("prev_oi") or 0)

        if ce_oi > max_ce["oi"]: max_ce = {"strike": strike, "oi": ce_oi}
        if pe_oi > max_pe["oi"]: max_pe = {"strike": strike, "oi": pe_oi}

    result.update({
        "maxCEStrike": max_ce["strike"], "maxCEOI": max_ce["oi"],
        "maxPEStrike": max_pe["strike"], "maxPEOI": max_pe["oi"],
        "totalCEOI": tot_ce, "totalPEOI": tot_pe,
        "pcr": round(tot_pe / tot_ce, 3) if tot_ce > 0 else None
    })

    total_prev = prev_ce + prev_pe
    total_curr = tot_ce + tot_pe
    if total_prev > 0:
        result["optOIChg"] = total_curr - total_prev
        result["optOIChgPct"] = round((total_curr - total_prev) / total_prev * 100, 2)

    if isinstance(oc_data, dict) and "last_price" in oc_data:
        result["underlying_ltp"] = oc_data["last_price"]

    return result

def fetch_yahoo_history(symbol):
    ys = symbol.replace("_", "-") + ".NS"
    crumb, cookie = _get_yahoo_crumb()
    attempts = []
    if crumb: attempts.append((f"https://query1.finance.yahoo.com/v8/finance/chart/{ys}?range=3y&interval=1d&crumb={urllib.parse.quote(crumb)}", cookie))
    attempts.append((f"https://query1.finance.yahoo.com/v8/finance/chart/{ys}?range=3y&interval=1d", None))
    if crumb: attempts.append((f"https://query2.finance.yahoo.com/v8/finance/chart/{ys}?range=3y&interval=1d&crumb={urllib.parse.quote(crumb)}", cookie))

    for url, ck in attempts:
        try:
            headers = dict(HEADERS_YAHOO)
            if ck: headers["Cookie"] = ck
            req = urllib.request.Request(url, headers=headers)
            r = urllib.request.urlopen(req, timeout=10, context=ctx)
            raw = gzip.decompress(r.read()) if "gzip" in r.headers.get("Content-Encoding", "") else r.read()
            data = json.loads(raw)
            if data and data.get("chart", {}).get("result"): return data
        except Exception: pass
    return None

# MOCKED SNAPSHOT STORAGE FOR VERCEL
def load_oi_snapshots(): return {}
def save_oi_snapshot(symbol, oi_value, price): pass
def get_oi_snapshot(symbol, days_ago): return None

def get_previous_expiry():
    today = datetime.now()
    day = (today.replace(day=1) - timedelta(days=1))
    while day.weekday() != 3: day -= timedelta(days=1)
    return day.strftime("%Y-%m-%d")

index_cache = {}
SECTOR_INDEX_MAP = {
    "IT": ["^CNXIT", "NIFTYIT.NS"], "Fin Ser-Private Bank": ["^NSEBANK", "BANKNIFTY.NS"],
    "Fin Ser-PSU Bank": ["^NSEBANK", "BANKNIFTY.NS"], "Fin Ser": ["^CNXFINANCE", "NIFTYFINSERVICE.NS"],
    "Fin Ser-NBFC": ["^CNXFINANCE", "NIFTYFINSERVICE.NS"], "Fin Ser-Insurance": ["^CNXFINANCE", "NIFTYFINSERVICE.NS"],
    "Fin Ser-Exchange": ["^CNXFINANCE", "NIFTYFINSERVICE.NS"], "Healthcare": ["^CNXPHARMA", "NIFTYPHARMA.NS"],
    "Automobile": ["^CNXAUTO", "NIFTYAUTO.NS"], "Auto Components": ["^CNXAUTO", "NIFTYAUTO.NS"],
    "Metals & Mining": ["^CNXMETAL", "NIFTYMETAL.NS"], "FMCG": ["^CNXFMCG", "NIFTYFMCG.NS"],
    "Realty": ["NIFTYREALTY.NS", "^CNXREALTY"], "Oil Gas & Fuels": ["^CNXENERGY", "NIFTYENERGY.NS"],
    "Power": ["^CNXENERGY", "NIFTYENERGY.NS"], "Construction": ["^CNXINFRA", "NIFTYINFRA.NS"],
    "Capital Goods": ["^CNXINFRA", "NIFTYINFRA.NS"], "Cement": ["^CNXINFRA", "NIFTYINFRA.NS"],
    "Chemicals": ["^CRSLDX", "NIFTY500.NS"], "Telecomm": ["^CRSLDX", "NIFTY500.NS"],
    "Services": ["^CRSLDX", "NIFTY500.NS"], "Consumer Durables": ["^CNXCONSUMPTION", "NIFTY500.NS"],
    "Consumer Services": ["^CNXCONSUMPTION", "NIFTY500.NS"], "Textiles": ["^CRSLDX", "NIFTY500.NS"]
}

def fetch_index_history(tickers):
    if isinstance(tickers, str): tickers = [tickers]
    for ticker in tickers:
        if ticker in index_cache and (time.time() - index_cache[ticker]["ts"]) < 3600:
            return index_cache[ticker]
        crumb, cookie = _get_yahoo_crumb()
        attempts = []
        if crumb: attempts.append((f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=1y&interval=1d&crumb={urllib.parse.quote(crumb)}", cookie))
        attempts.append((f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=1y&interval=1d", None))
        
        for url, ck in attempts:
            try:
                headers = dict(HEADERS_YAHOO)
                if ck: headers["Cookie"] = ck
                req = urllib.request.Request(url, headers=headers)
                r = urllib.request.urlopen(req, timeout=10, context=ctx)
                raw = gzip.decompress(r.read()) if "gzip" in r.headers.get("Content-Encoding", "") else r.read()
                data = json.loads(raw)
                if data.get("chart", {}).get("result"):
                    result = data["chart"]["result"][0]
                    q = result.get("indicators", {}).get("quote", [{}])[0]
                    closes = q.get("close") or []
                    timestamps = result.get("timestamp") or []
                    if [c for c in closes if c is not None]:
                        cached = {"closes": closes, "timestamps": timestamps, "ts": time.time(), "ticker": ticker}
                        index_cache[ticker] = cached
                        return cached
            except Exception: pass
    return None

def fetch_cnx500_history():
    return fetch_index_history(["^CRSLDX", "^CNX500", "^NSEI", "^NIFTY"])

def get_sector_for_symbol(symbol):
    FO_SECTORS = {"RELIANCE": "Oil Gas & Fuels", "TCS": "IT", "INFY": "IT", "HDFCBANK": "Fin Ser-Private Bank"}
    for k,v in SECTOR_INDEX_MAP.items(): 
        if symbol in str(v): return k 
    return FO_SECTORS.get(symbol, None)

def calc_adr_pct(highs, lows, closes, period=50):
    n = min(len(highs), len(lows), len(closes), period)
    if n < 5: return None
    ranges = [(highs[i] - lows[i]) / closes[i] * 100 for i in range(-n, 0) if closes[i] and highs[i] and lows[i]]
    return round(sum(ranges) / len(ranges), 2) if ranges else None

def calc_burst_power(closes, period=None):
    if len(closes) < 20: return None
    subset = closes[-period:] if period and len(closes) >= period else closes
    count_5 = count_10 = count_19 = 0
    for i in range(1, len(subset)):
        if subset[i - 1] <= 0: continue
        pct_move = abs((subset[i] - subset[i - 1]) / subset[i - 1]) * 100
        if pct_move >= 19: count_19 += 1
        elif pct_move >= 10: count_10 += 1
        elif pct_move >= 5: count_5 += 1
    return round((count_5 / 5) + (count_10 / 2) + (count_19 / 0.5), 1)

def calc_purple_dots(closes, volumes, period=125, pct_threshold=5, vol_threshold=1000000):
    if len(closes) < 2 or len(volumes) < 2: return 0
    return sum(1 for i in range(max(1, min(len(closes), len(volumes)) - period), min(len(closes), len(volumes))) 
               if closes[i-1] > 0 and abs((closes[i] - closes[i-1])/closes[i-1])*100 >= pct_threshold and volumes[i] >= vol_threshold)

def _sma(data, period, idx):
    return sum(data[idx - period + 1:idx + 1]) / period if idx >= period - 1 else None

def _atr(highs, lows, closes, period, idx):
    if idx < period: return None
    tr_vals = [max(h - l, abs(h - pc), abs(l - pc)) for h, l, pc in zip(highs[max(1, idx - period + 1):idx + 1], lows[max(1, idx - period + 1):idx + 1], closes[max(0, idx - period):idx]) if h and l and pc]
    return sum(tr_vals[-period:]) / period if len(tr_vals) >= period else None

def _stochastic(closes, highs, lows, period, idx):
    if idx < period - 1: return None
    hh = max(h for h in highs[idx - period + 1:idx + 1] if h is not None)
    ll = min(l for l in lows[idx - period + 1:idx + 1] if l is not None)
    return ((closes[idx] - ll) / (hh - ll)) * 100 if hh != ll else 50.0

def _calc_ema_series(data, period):
    if len(data) < period: return [None] * len(data)
    result = [None] * (period - 1)
    ema = sum(data[:period]) / period
    result.append(ema)
    mult = 2 / (period + 1)
    for i in range(period, len(data)):
        ema = (data[i] - ema) * mult + ema
        result.append(ema)
    return result

def _find_anchor_and_contractions(closes, lows, highs, ema50_series, end_idx, lookback_months=6):
    lookback = min(end_idx, lookback_months * 21)
    if lookback < 20: return None, []
    best_anchor = None
    for i in range(end_idx - 10, max(-1, end_idx - lookback - 1), -1):
        if i < 1 or lows[i] <= 0: continue
        peak_idx, peak_price = max(((j, highs[j]) for j in range(i + 1, min(i + 90, end_idx + 1))), key=lambda x: x[1])
        if (peak_price - lows[i]) / lows[i] * 100 >= 20:
            best_anchor = {"origin_idx": i, "peak_idx": peak_idx, "advance_pct": round((peak_price - lows[i]) / lows[i] * 100, 1)}
            break
            
    if not best_anchor: return None, []
    
    t0_idx = best_anchor["peak_idx"]
    contractions = []
    if t0_idx >= end_idx - 3: return best_anchor, []
    
    current_high, in_contraction, contraction_low, contraction_low_idx = highs[t0_idx], False, None, None
    for i in range(t0_idx + 1, end_idx + 1):
        ema50_val = ema50_series[i] if i < len(ema50_series) else None
        if ema50_val is None: continue
        if highs[i] > current_high: current_high = highs[i]
        touches_ema = lows[i] <= ema50_val * 1.01
        
        if touches_ema and not in_contraction:
            in_contraction, contraction_low, contraction_low_idx = True, lows[i], i
        elif touches_ema and in_contraction and lows[i] < contraction_low:
            contraction_low, contraction_low_idx = lows[i], i
        elif not touches_ema and in_contraction:
            if current_high > 0 and contraction_low is not None:
                contractions.append({"touch_idx": contraction_low_idx, "depth": round((current_high - contraction_low) / current_high * 100, 1), "low": round(contraction_low, 2), "high_before": round(current_high, 2)})
            in_contraction, current_high, contraction_low = False, highs[i], None
            
    if in_contraction and contraction_low is not None and current_high > 0:
        contractions.append({"touch_idx": contraction_low_idx, "depth": round((current_high - contraction_low) / current_high * 100, 1), "low": round(contraction_low, 2), "high_before": round(current_high, 2)})
    return best_anchor, contractions

def calc_vcp(closes, highs, lows, volumes, timestamps, index_data=None):
    n = len(closes)
    if n < 200 or len(highs) < 200 or len(lows) < 200 or len(volumes) < 200:
        return {"active": False, "stage": "Insufficient Data", "conditions": {}, "trendTemplate": {}, "contractions": [], "insufficient": True}
    
    idx, price = n - 1, closes[-1]
    sma_50, sma_150, sma_200 = _sma(closes, 50, idx), _sma(closes, 150, idx), _sma(closes, 200, idx)
    
    tt1 = (price > sma_150 and price > sma_200) if sma_150 and sma_200 else False
    tt2 = (sma_150 > sma_200) if sma_150 and sma_200 else False
    tt3 = sum(1 for d in range(20) if idx - d - 1 >= 199 and _sma(closes, 200, idx - d) and _sma(closes, 200, idx - d - 1) and _sma(closes, 200, idx - d) > _sma(closes, 200, idx - d - 1)) >= 15 if sma_200 and n > 220 else False
    tt4 = (sma_50 > sma_150 and sma_50 > sma_200) if sma_50 and sma_150 and sma_200 else False
    tt5 = (price > sma_50) if sma_50 else False
    low_52w, high_52w = min(lows[max(0, idx - 251):idx + 1]), max(highs[max(0, idx - 251):idx + 1])
    tt6 = ((price - low_52w) / low_52w * 100 >= 30) if low_52w and low_52w > 0 else False
    tt7 = ((high_52w - price) / high_52w * 100 <= 25) if high_52w and high_52w > 0 else False
    
    ema50_series, ema200_series = _calc_ema_series(closes, 50), _calc_ema_series(closes, 200)
    stage2 = (price > ema50_series[idx] > ema200_series[idx]) if ema50_series[idx] and ema200_series[idx] else False
    
    tt8_rs, rs_spread = False, None
    if index_data and len(index_data.get("closes", [])) > 210 and n > 210:
        idx_by_date = {int(t) // 86400: index_data["closes"][i] for i, t in enumerate(index_data["timestamps"]) if index_data["closes"][i]}
        d_now, d_210 = int(timestamps[idx]) // 86400, int(timestamps[idx - 210]) // 86400
        idx_now = idx_by_date.get(d_now) or idx_by_date.get(d_now - 1) or idx_by_date.get(d_now + 1)
        idx_210 = idx_by_date.get(d_210) or idx_by_date.get(d_210 - 1) or idx_by_date.get(d_210 + 1)
        stk_210 = closes[idx - 210]
        if stk_210 and idx_now and idx_210:
            rs_spread = round(100 * (price - stk_210) / stk_210 - 100 * (idx_now - idx_210) / idx_210, 2)
            tt8_rs = rs_spread > 0

    trend_template = {"priceAbove150_200": tt1, "ma150Above200": tt2, "ma200SlopeUp": tt3, "ma50Above150_200": tt4, "priceAbove50": tt5, "above30PctFrom52wLow": tt6, "within25PctOf52wHigh": tt7, "rsOutperforming": tt8_rs}
    tt_passed = sum(1 for v in trend_template.values() if v)
    
    anchor, contractions_raw = _find_anchor_and_contractions(closes, lows, highs, ema50_series, idx)
    contraction_details = [{"t": i + 1, "depth": c["depth"]} for i, c in enumerate(contractions_raw)]
    
    t_count = len(contractions_raw)
    depths_decreasing = all(contractions_raw[i]["depth"] < contractions_raw[i-1]["depth"] for i in range(1, len(contractions_raw))) if len(contractions_raw) >= 2 else False
    base_lookback = min(90, idx - 200) if not anchor else idx - anchor["peak_idx"]
    base_depth_pct = round((max(highs[max(0, idx - base_lookback):idx + 1]) - min(lows[max(0, idx - base_lookback):idx + 1])) / max(highs[max(0, idx - base_lookback):idx + 1]) * 100, 1) if max(highs[max(0, idx - base_lookback):idx + 1]) > 0 else 0
    
    avg_vol_50 = sum(volumes[max(0, idx - 49):idx + 1]) / min(50, idx + 1)
    min_recent_vol = min(volumes[max(0, idx - 2):idx + 1]) if volumes[max(0, idx - 2):idx + 1] else 0
    vdu_active = (min_recent_vol <= avg_vol_50 * 0.50) if avg_vol_50 > 0 else False
    
    atr_2, atr_10, atr_30 = _atr(highs, lows, closes, 2, idx), _atr(highs, lows, closes, 10, idx), _atr(highs, lows, closes, 30, idx)
    s2, s10, s30 = _sma(closes, 2, idx), _sma(closes, 10, idx), _sma(closes, 30, idx)
    atr_pct_2 = (atr_2 / s2 * 100) if atr_2 and s2 else None
    atr_pct_10 = (atr_10 / s10 * 100) if atr_10 and s10 else None
    atr_pct_30 = (atr_30 / s30 * 100) if atr_30 and s30 else None
    atr_contracting = (atr_pct_2 < atr_pct_10 < atr_pct_30) if atr_pct_2 and atr_pct_10 and atr_pct_30 else False
    
    conditions = {"trendTemplate": tt_passed >= 6, "stage2Confirmed": stage2, "momentumAnchor": anchor is not None, "contractions": t_count >= 2, "tCountValid": 2 <= t_count <= 4, "depthReduction": depths_decreasing, "finalTight": contractions_raw[-1]["depth"] <= 8 if contractions_raw else False, "baseWithinRange": base_depth_pct <= 35, "vduActive": vdu_active, "volDeclining": False, "volContraction": sum(volumes[max(0, idx - 1):idx + 1]) / 2 < sum(volumes[max(0, idx - 9):idx + 1]) / min(10, idx + 1) < sum(volumes[max(0, idx - 39):idx + 1]) / min(40, idx + 1), "atrContracting": atr_contracting, "rsOutperforming": tt8_rs}
    passed = sum(1 for v in conditions.values() if v)
    
    if t_count >= 5: stage, verdict = "EXHAUSTED", "NO TRADE"
    elif passed >= 11 and tt_passed >= 6 and depths_decreasing and anchor and stage2: stage, verdict = "ACTIVE", "GO"
    elif passed >= 8 and tt_passed >= 6 and anchor: stage, verdict = "FORMING", "WATCH"
    elif tt_passed >= 5 and anchor: stage, verdict = "EARLY BASE", "WATCH"
    elif not anchor: stage, verdict = "NO ANCHOR", "NO TRADE"
    else: stage, verdict = "NO SETUP", "NO TRADE"
    
    return {
        "active": stage == "ACTIVE", "stage": stage, "verdict": verdict, "passed": passed, "total": len(conditions), "footprint": f"{int(round(base_lookback / 5, 0))}W {'/'.join([str(int(c['depth'])) for c in contractions_raw[-4:]]) if contractions_raw else 'N/A'} {t_count}T",
        "trendTemplate": trend_template, "ttPassed": tt_passed, "ttTotal": len(trend_template), "stage2Confirmed": stage2,
        "momentumAnchor": anchor is not None, "originAdvancePct": anchor["advance_pct"] if anchor else 0,
        "tCount": t_count, "tCountValid": 2 <= t_count <= 4, "tooManyContractions": t_count >= 5, "contractions": contraction_details[-5:],
        "baseDepth": base_depth_pct, "baseDays": base_lookback, "baseWeeks": int(round(base_lookback / 5, 0)),
        "finalTightDepth": contractions_raw[-1]["depth"] if contractions_raw else None, "depthReduction": depths_decreasing,
        "vduActive": vdu_active, "vduRatio": round(min_recent_vol / avg_vol_50 * 100, 1) if avg_vol_50 > 0 else None,
        "atrContracting": atr_contracting, "atrPct2": round(atr_pct_2, 2) if atr_pct_2 else None, "atrPct10": round(atr_pct_10, 2) if atr_pct_10 else None, "atrPct30": round(atr_pct_30, 2) if atr_pct_30 else None,
        "rsSpread": rs_spread, "pivotPrice": round(contractions_raw[-1]["high_before"], 2) if contractions_raw else None, "distFromPivot": round((price - contractions_raw[-1]["high_before"]) / contractions_raw[-1]["high_before"] * 100, 2) if contractions_raw and contractions_raw[-1]["high_before"] > 0 else None,
        "stopLoss": round(contractions_raw[-1]["low"], 2) if contractions_raw else None, "conditions": conditions, "insufficient": False
    }

def calc_volume_usd(volume, close_price, usd_inr=83.5):
    if not volume or not close_price: return None
    return {"turnoverCr": round((volume * close_price) / 1e7, 1), "turnoverUsdM": round((volume * close_price) / (usd_inr * 1e6), 1)}

def calc_mansfield_rs(stock_closes, stock_timestamps, index_data, period_days=30):
    if not stock_closes or not stock_timestamps or not index_data: return None, None
    idx_closes, idx_ts = index_data.get("closes", []), index_data.get("timestamps", [])
    idx_by_date = {int(t) // 86400: c for t, c in zip(idx_ts, idx_closes) if c}
    rs_series = [sc / (idx_by_date.get(int(t) // 86400) or idx_by_date.get(int(t) // 86400 - 1) or idx_by_date.get(int(t) // 86400 + 1)) for sc, t in zip(stock_closes, stock_timestamps) if sc and (idx_by_date.get(int(t) // 86400) or idx_by_date.get(int(t) // 86400 - 1) or idx_by_date.get(int(t) // 86400 + 1))]
    if len(rs_series) < period_days or sum(rs_series[-period_days:]) <= 0: return None, None
    return round((rs_series[-1] / (sum(rs_series[-period_days:]) / period_days) - 1) * 100, 2), round(rs_series[-1], 4)

def calc_alpha(stock_closes, stock_timestamps, sector_index_data, period_label):
    if not sector_index_data or not stock_closes or len(stock_closes) < 2: return None
    idx_closes = [c for c in sector_index_data.get("closes", []) if c is not None]
    if len(idx_closes) < 2: return None
    stk_now, idx_now = stock_closes[-1], idx_closes[-1]
    
    if period_label == "1d":
        stk_prev, idx_prev = stock_closes[-2], idx_closes[-2]
    elif period_label == "5d" and len(stock_closes) >= 6 and len(idx_closes) >= 6:
        stk_prev, idx_prev = stock_closes[-6], idx_closes[-6]
    elif period_label == "expiry":
        expiry_ts = time.mktime(datetime.strptime(get_previous_expiry(), "%Y-%m-%d").timetuple())
        stk_prev = next((c for t, c in zip(stock_timestamps, stock_closes) if t >= expiry_ts and c), None)
        idx_prev = next((c for t, c in zip(sector_index_data.get("timestamps", []), sector_index_data.get("closes", [])) if t >= expiry_ts and c), None)
    else: return None

    if not stk_prev or not idx_prev or stk_prev <= 0 or idx_prev <= 0: return None
    return round(((stk_now - stk_prev) / stk_prev * 100) - ((idx_now - idx_prev) / idx_prev * 100), 2)

def calc_positioning(closes, timestamps, current_oi, symbol):
    pos = {}
    if len(closes) >= 2 and closes[-2]: pos["px1d"] = round((closes[-1] - closes[-2]) / closes[-2] * 100, 2)
    if len(closes) >= 6 and closes[-6]: pos["px5d"] = round((closes[-1] - closes[-6]) / closes[-6] * 100, 2)
    
    expiry_ts = time.mktime(datetime.strptime(get_previous_expiry(), "%Y-%m-%d").timetuple())
    expiry_close = next((c for t, c in zip(timestamps, closes) if t >= expiry_ts and c), None)
    if expiry_close:
        pos["pxExpiry"] = round((closes[-1] - expiry_close) / expiry_close * 100, 2)
        pos["expiryDate"] = get_previous_expiry()
    return pos

fund_cache = {}
def _parse_screener_html(html, symbol):
    result = {}
    try:
        table_html = re.search(r'<section[^>]*id="quarters"[^>]*>(.*?)</section>', html, re.DOTALL)
        table_html = table_html.group(1) if table_html else re.search(r'Quarterly\s+Results.*?(<table.*?</table>)', html, re.DOTALL).group(1)
        sales_vals, opm_vals, eps_vals = [], [], []
        
        for row in re.findall(r'<tr[^>]*>(.*?)</tr>', table_html, re.DOTALL):
            cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL)
            if not cells: continue
            label = re.sub(r'<[^>]+>', '', cells[0]).strip().lower()
            vals = [float(re.sub(r'<[^>]+>', '', c).strip().replace(',', '').replace('%', '')) if re.sub(r'<[^>]+>', '', c).strip() else None for c in cells[1:]]
            if 'sales' in label or 'revenue' in label: sales_vals = list(reversed([v for v in vals if v is not None]))
            elif 'opm' in label: opm_vals = list(reversed([v for v in vals if v is not None]))
            elif 'eps' in label: eps_vals = list(reversed([v for v in vals if v is not None]))
            
        if sales_vals:
            result["revenue"], result["revenue8q"] = sales_vals[0], sales_vals[:8]
            if len(sales_vals) >= 2: result["revenueGrowth"] = round((sales_vals[0] - sales_vals[1]) / sales_vals[1] * 100, 1)
            if len(sales_vals) >= 5: result["revenueGrowthYoY"] = round((sales_vals[0] - sales_vals[4]) / sales_vals[4] * 100, 1)
        if opm_vals:
            result["ebitdaMargin"], result["opm8q"] = opm_vals[0], opm_vals[:8]
            if len(opm_vals) >= 2: result["ebitdaMarginChg"] = round(opm_vals[0] - opm_vals[1], 1)
        if eps_vals:
            result["eps"], result["eps8q"] = eps_vals[0], eps_vals[:8]
            if len(eps_vals) >= 5 and eps_vals[4]: result["epsGrowth"] = round((eps_vals[0] - eps_vals[4]) / abs(eps_vals[4]) * 100, 1)
    except Exception: pass
    return result

def fetch_fundamentals(symbol):
    if symbol in fund_cache and (time.time() - fund_cache[symbol]["ts"]) < 3600: return fund_cache[symbol]["data"]
    result = {}
    for suffix in ["/consolidated/", "/"]:
        try:
            req = urllib.request.Request(f"https://www.screener.in/company/{symbol}{suffix}", headers={"User-Agent": "Mozilla/5.0"})
            r = urllib.request.urlopen(req, timeout=10, context=ctx)
            raw = gzip.decompress(r.read()) if "gzip" in r.headers.get("Content-Encoding", "") else r.read()
            parsed = _parse_screener_html(raw.decode("utf-8", errors="ignore"), symbol)
            if parsed:
                result.update(parsed)
                break
        except Exception: pass
        
    if not result:
        ys = symbol.replace("_", "-") + ".NS"
        try:
            req = urllib.request.Request(f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ys}?modules=earningsHistory,incomeStatementHistoryQuarterly", headers=HEADERS_YAHOO)
            r = urllib.request.urlopen(req, timeout=10, context=ctx)
            raw = gzip.decompress(r.read()) if "gzip" in r.headers.get("Content-Encoding", "") else r.read()
            qr = json.loads(raw).get("quoteSummary", {}).get("result", [{}])[0]
            eh = qr.get("earningsHistory", {}).get("history", [])
            if eh:
                eps_list = list(reversed([q.get("epsActual", {}).get("raw") for q in eh]))
                if eps_list: result["eps"], result["eps8q"] = eps_list[0], eps_list[:8]
            inc_q = qr.get("incomeStatementHistoryQuarterly", {}).get("incomeStatementHistory", [])
            if inc_q:
                rev = inc_q[0].get("totalRevenue", {}).get("raw")
                if rev: result["revenue"] = round(rev / 1e7, 0)
        except Exception: pass

    if result: fund_cache[symbol] = {"data": result, "ts": time.time()}
    return result

def calc_result_analysis(symbol, closes, highs, lows, volumes, timestamps, fundamentals=None):
    analysis = {"symbol": symbol}
    n, idx = len(closes), len(closes) - 1
    price = closes[-1] if n > 0 else 0
    fund = fundamentals or {}
    
    eps_8q, rev_8q, opm_8q = fund.get("eps8q", []), fund.get("revenue8q", []), fund.get("opm8q", [])
    quarterly_reactions = []
    if len(eps_8q) >= 5:
        for i in range(min(4, len(eps_8q) - 4)):
            entry = {"quarter": f"Q{i+1}"}
            if eps_8q[i] is not None and eps_8q[i+4]: entry["epsGrowthYoY"] = round((eps_8q[i] - eps_8q[i+4]) / abs(eps_8q[i+4]) * 100, 1)
            if i < len(rev_8q) and i+4 < len(rev_8q) and rev_8q[i+4]: entry["revGrowthYoY"] = round((rev_8q[i] - rev_8q[i+4]) / rev_8q[i+4] * 100, 1)
            if i < len(opm_8q) and opm_8q[i] is not None: entry["opm"] = opm_8q[i]
            quarterly_reactions.append(entry)
    analysis["historicalReactions"] = quarterly_reactions

    pre_pos = {}
    if n >= 46 and closes[-46] > 0:
        chg = round((price - closes[-46]) / closes[-46] * 100, 2)
        pre_pos["change45d"] = chg
        pre_pos["signal"] = "Strong Run-Up" if chg > 10 else "Mild Run-Up" if chg > 3 else "Flat / Neutral" if chg > -3 else "Mild Sell-Off" if chg > -10 else "Deep Sell-Off"
        pre_pos["path"] = [round(c, 2) for c in closes[-46:]]
    analysis["prePositioning"] = pre_pos

    tech = {}
    if n >= 200:
        overhead_pct = round(sum(1 for c in closes[-250:] if c > price) / min(250, n) * 100, 1)
        tech["overheadSupplyPct"] = overhead_pct
        tech["leftSideTraffic"] = "Blue Sky Breakout" if overhead_pct < 10 else "Light Traffic" if overhead_pct < 30 else "Moderate Traffic" if overhead_pct < 60 else "Heavy Traffic"
    analysis["technicals"] = tech

    rr = {}
    if n >= 20:
        adr_pct = round((sum(abs(h - l) for h, l in zip(highs[-20:], lows[-20:])) / 20) / price * 100, 2) if price > 0 else 0
        rr["adrPct"] = adr_pct
        rr["expectedMoveUp"], rr["expectedMoveDown"] = round(adr_pct * 3, 1), round(adr_pct * 2, 1)
    analysis["riskReward"] = rr

    analysis["estimates"] = {"note": "Enter Bloomberg/street estimates in the UI fields"}
    analysis["cycleStage"] = {"note": "Select sector cycle stage in UI"}
    
    mgmt = {}
    if len(rev_8q) >= 2 and rev_8q[0] and rev_8q[1]:
        mgmt["tone"] = "Confident" if rev_8q[0] > rev_8q[1] else "Cautious/Defensive"
        mgmt["autoAssessed"] = True
    analysis["managementTone"] = mgmt

    analysis["resultTiming"] = {"note": "Auto-fetch pending"}
    analysis["probableDate"] = {"note": "Auto-fetch pending"}
    return analysis

def get_stock_data(symbol):
    result = {"symbol": symbol, "source": []}
    has_dhan = bool(request.headers.get("X-Dhan-Client-Id") and request.headers.get("X-Dhan-Token"))
    
    ydata = fetch_yahoo_history(symbol)
    closes, ts = [], []
    if ydata and ydata.get("chart", {}).get("result"):
        result["source"].append("Yahoo")
        yr = ydata["chart"]["result"][0]
        ts = yr.get("timestamp", [])
        q = yr.get("indicators", {}).get("quote", [{}])[0]
        closes, volumes, highs, lows = [c for c in q.get("close", []) if c], [v for v in q.get("volume", []) if v], [h for h in q.get("high", []) if h], [l for l in q.get("low", []) if l]
        
        if closes:
            result["cmp"] = closes[-1]
            if len(closes) > 1: result["changePct"] = ((closes[-1] - closes[-2]) / closes[-2]) * 100
            
            if len(closes) >= 20: result["dma20"] = round(sum(closes[-20:]) / 20, 2)
            if len(closes) >= 50: result["dma50"] = round(sum(closes[-50:]) / 50, 2)
            if len(closes) >= 200: result["dma200"] = round(sum(closes[-200:]) / 200, 2)
            
            result["burstPower"] = calc_burst_power(closes)
            if len(closes) >= 210 and len(highs) >= 210:
                result["vcp"] = calc_vcp(closes, highs, lows, volumes, ts, fetch_index_history(["NIFTY100EQUALWEIGHT.NS", "^CNXEQWT", "^NSEI"]))
        
        if len(closes) >= 30:
            cnx = fetch_cnx500_history()
            if cnx:
                rs, ratio = calc_mansfield_rs(closes, ts, cnx, 30)
                if rs is not None: result["rs30d"], result["rsRatio"] = rs, ratio

    positioning = calc_positioning(closes, ts, None, symbol)
    result["positioning"] = positioning

    sector = get_sector_for_symbol(symbol)
    result["sector"] = sector
    if len(closes) >= 2 and sector:
        sec_data = fetch_index_history(SECTOR_INDEX_MAP.get(sector, []))
        if sec_data:
            a1d, a5d, a_exp = calc_alpha(closes, ts, sec_data, "1d"), calc_alpha(closes, ts, sec_data, "5d"), calc_alpha(closes, ts, sec_data, "expiry")
            if a1d is not None: positioning["alpha1d"] = a1d
            if a5d is not None: positioning["alpha5d"] = a5d
            if a_exp is not None: positioning["alphaExpiry"] = a_exp

    if has_dhan and scrip_loaded:
        eq_id, fut_info = find_security_ids(symbol)
        if fut_info:
            fq = fetch_futures_quote(fut_info)
            if isinstance(fq, dict) and fq.get("last_price"):
                result["source"].append("Dhan-Fut")
                result["futPrice"], result["futOI"], result["futPrevOI"] = fq["last_price"], fq.get("oi"), (fq.get("previous_oi") or fq.get("prev_oi"))
                
            hist_oi = fetch_dhan_historical_oi(fut_info, days=45)
            if hist_oi and current_oi:= result.get("futOI"):
                oi_arr = hist_oi.get("oi") or []
                if len(oi_arr) >= 2 and oi_arr[-2]: positioning["oi1d"] = round((current_oi - oi_arr[-2]) / oi_arr[-2] * 100, 2)
                if len(oi_arr) >= 6 and oi_arr[-6]: positioning["oi5d"] = round((current_oi - oi_arr[-6]) / oi_arr[-6] * 100, 2)
        if eq_id:
            oc = fetch_option_chain(eq_id, symbol)
            if oc:
                result["source"].append("Dhan-OC")
                oc_parsed = process_option_chain(oc)
                result.update(oc_parsed)
                if oc_parsed.get("optOIChgPct") is not None:
                    result["futOIChgPct"] = oc_parsed["optOIChgPct"]
                    if "oi1d" not in positioning: positioning["oi1d"] = oc_parsed["optOIChgPct"]

    if cmp := result.get("cmp"):
        if fp := result.get("futPrice"):
            result["basis"] = round(fp - cmp, 2)
            result["basisPct"] = round((fp - cmp) / cmp * 100, 3)
            
    try:
        fundamentals = fetch_fundamentals(symbol)
        if fundamentals: result["fundamentals"] = fundamentals
        if len(closes) > 50: result["resultAnalysis"] = calc_result_analysis(symbol, closes, [], [], [], ts, fundamentals)
    except: pass

    px, oi_chg = result.get("changePct"), result.get("futOIChgPct")
    if px is not None and oi_chg is not None:
        result["signal"] = "Long Buildup" if px > 0 and oi_chg > 0 else "Short Buildup" if px <= 0 and oi_chg > 0 else "Long Unwinding" if px <= 0 and oi_chg <= 0 else "Short Covering"
    else: result["signal"] = "Data Pending"
    
    return result

@app.route('/api/stock', methods=['GET'])
def api_stock():
    ensure_scrip_master()
    sym = request.args.get("symbol")
    if not sym: return jsonify({"error": "symbol required"}), 400
    return jsonify(get_stock_data(sym.upper()))

@app.route('/api/status', methods=['GET'])
def api_status():
    ensure_scrip_master()
    return jsonify({
        "status": "ok",
        "dhan_configured": bool(request.headers.get("X-Dhan-Token")),
        "scrip_loaded": scrip_loaded,
        "equities": len(eq_map),
        "futures": len(fut_map)
    })

if __name__ == '__main__':
    app.run(port=5555)
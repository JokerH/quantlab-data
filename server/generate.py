#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QuantLab 每日荐股数据生成器

在 GitHub Actions 上每个交易日收盘后运行，抓取全市场快照与日线，
用 7 个量化策略完成筛选与打分，输出静态 JSON 供纯前端网站读取。

数据源策略：
  1) 优先使用 AKShare（东方财富系接口），可拿到上市日期等完整字段；
  2) 任一环节失败依次回退到新浪、腾讯行情接口；
  3) 全部失败时保留上一次的 daily.json，不覆盖。
"""

import json
import os
import sys
import time
import random
import datetime
import traceback

import requests

# AKShare 为可选依赖：装不上或不可用时自动走新浪/腾讯源
try:
    import akshare as ak
    HAS_AK = True
except Exception as e:  # pragma: no cover
    print("[warn] akshare 不可用: %s" % e)
    ak = None
    HAS_AK = False

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "..", "data")
OUT_PATH = os.path.join(OUT_DIR, "daily.json")

POOL_MAX = 800          # 候选池规模（按成交额）
BARS_N = 130            # 日线根数
MIN_BARS = 30           # 少于该等式视为数据不足
WORKERS = 6             # 日线并发

POS_MAP = {5: 20, 4: 15, 3: 10, 2: 5, 1: 3}

DEFAULTS = dict(
    minChg=3, maxChg=9.5, minVol=1.5,
    maxRet5=-8, maxVolBounce=0.8,
    minRet20=15, maxBias=15,
    minDif=0, maxDays=0,
    maxPe=15, maxPb=2,
    count=10,
)

# 策略 -> (涨幅下界, 涨幅上界, 取前 N 只)
ROUGH = {
    "breakout":        (3.0, 9.5, 60),
    "oversold_bounce": (-9.5, 3.0, 60),
    "pullback":        (0.0, 9.5, 60),
    "ma_trend":        (1.0, 9.5, 80),
    "macd_golden":     (-3.0, 9.5, 80),
    "value_low":       (-5.0, 9.5, 80),
    "multi_factor":    (-5.0, 9.5, 100),
}

NAMES = {
    "breakout": "放量突破",
    "oversold_bounce": "超跌反弹",
    "pullback": "强势回踩",
    "ma_trend": "均线多头",
    "macd_golden": "MACD 金叉",
    "value_low": "低估值",
    "multi_factor": "多因子综合",
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# ---------------------------------------------------------------- 工具函数

def fnum(v, default=None):
    """安全转 float，NaN / 空值 -> default"""
    try:
        if v is None:
            return default
        f = float(v)
        if f != f:
            return default
        return f
    except (TypeError, ValueError):
        return default


def pick_col(df, *names):
    for n in names:
        if n in df.columns:
            return n
    return None


def clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def sanitize(obj):
    """把 NaN / inf 转成 None，保证输出是合法 JSON"""
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v) for v in obj]
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        if obj != obj or obj in (float("inf"), float("-inf")):
            return None
        return obj
    return obj


def mean(xs):
    return (sum(xs) / len(xs)) if xs else None


def ema_series(arr, span):
    """指数移动平均，首值初始化，与前端 strategy.js 的递推一致"""
    k = 2.0 / (span + 1)
    out = [0.0] * len(arr)
    prev = float(arr[0])
    out[0] = prev
    for i in range(1, len(arr)):
        prev = float(arr[i]) * k + prev * (1 - k)
        out[i] = prev
    return out


def macd(closes):
    e12 = ema_series(closes, 12)
    e26 = ema_series(closes, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = ema_series(dif, 9)
    hist = [(a - b) * 2.0 for a, b in zip(dif, dea)]
    return dif, dea, hist


# ---------------------------------------------------------------- 数据源：快照

def spot_from_akshare():
    """AKShare 全市场快照。返回 list[dict]，失败返回 []"""
    if not HAS_AK:
        return []
    try:
        df = ak.stock_zh_a_spot_em()
    except Exception as e:
        print("[warn] akshare 快照失败: %s" % e)
        return []

    c_code = pick_col(df, "代码")
    c_name = pick_col(df, "名称")
    c_price = pick_col(df, "最新价")
    c_chg = pick_col(df, "涨跌幅")
    c_amt = pick_col(df, "成交额")
    c_vr = pick_col(df, "量比")
    c_turn = pick_col(df, "换手率")
    c_pe = pick_col(df, "市盈率-动态", "市盈率")
    c_pb = pick_col(df, "市净率")
    c_mc = pick_col(df, "总市值")

    if not (c_code and c_name and c_price):
        print("[warn] akshare 快照列名不匹配: %s" % list(df.columns))
        return []

    out = []
    for _, r in df.iterrows():
        code = str(r[c_code]).zfill(6)
        price = fnum(r[c_price])
        chg = fnum(r[c_chg])
        if price is None or price <= 0 or chg is None:
            continue
        out.append({
            "code": code,
            "name": str(r[c_name]).replace(" ", ""),
            "price": price,
            "chg": chg,
            "amount": fnum(r[c_amt], 0) or 0,
            "volRatio": fnum(r[c_vr], 0) or 0,
            "turnover": fnum(r[c_turn], 0) or 0,
            "pe": fnum(r[c_pe]),
            "pb": fnum(r[c_pb]),
            "mktcap": fnum(r[c_mc], 0) or 0,
        })
    print("[ok] akshare 快照 %d 只" % len(out))
    return out


def spot_from_tencent(pages=20):
    """腾讯排行接口，按成交额降序。返回 list[dict]"""
    sess = requests.Session()
    sess.headers.update({"User-Agent": UA, "Referer": "https://gu.qq.com/"})
    out, seen = [], set()

    for i in range(pages):
        url = ("https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
               "?_appver=11.17.0&board_code=aStock&sort_type=Turnover&direct=down"
               "&offset=%d&count=100" % (i * 100))
        items = []
        for attempt in range(3):
            try:
                r = sess.get(url, timeout=15)
                data = r.json().get("data") or {}
                items = data.get("rank_list") or []
                if items:
                    break
            except Exception as e:
                if attempt == 2:
                    print("[warn] 腾讯快照第 %d 页失败: %s" % (i + 1, e))
            time.sleep(0.8)

        for it in items:
            code = str(it.get("code", ""))[2:]
            if not code or code in seen:
                continue
            seen.add(code)
            price = fnum(it.get("zxj"))          # zxj=最新价，pn 是市净率
            if price is None or price <= 0:
                continue
            out.append({
                "code": code,
                "name": str(it.get("name", "")).replace(" ", ""),
                "price": price,
                "chg": fnum(it.get("zdf"), 0) or 0,
                "amount": (fnum(it.get("turnover"), 0) or 0) * 10000,   # 万元 -> 元
                "volRatio": fnum(it.get("lb"), 0) or 0,
                "turnover": fnum(it.get("hsl"), 0) or 0,
                "pe": fnum(it.get("pe_ttm")),
                "pb": fnum(it.get("pn")),
                "mktcap": (fnum(it.get("zsz"), 0) or 0) * 1e8,
            })
        time.sleep(0.3)

    print("[ok] 腾讯快照 %d 只" % len(out))
    return out


# ---------------------------------------------------------------- 数据源：上市日期

def load_listing_dates():
    """返回 {code: 'YYYY-MM-DD'}，用于排除次新股。失败返回 {}"""
    out = {}
    if not HAS_AK:
        return out

    try:
        df = ak.stock_info_sh_name_code(symbol="主板A股")
        c1 = pick_col(df, "证券代码", "代码")
        c2 = pick_col(df, "上市日期")
        if c1 and c2:
            for _, r in df.iterrows():
                out[str(r[c1]).zfill(6)] = str(r[c2])[:10]
    except Exception as e:
        print("[warn] 沪市上市日期失败: %s" % e)

    try:
        df = ak.stock_info_sz_name_code(symbol="A股列表")
        c1 = pick_col(df, "A股代码", "证券代码", "代码")
        c2 = pick_col(df, "A股上市日期", "上市日期")
        if c1 and c2:
            for _, r in df.iterrows():
                out[str(r[c1]).zfill(6)] = str(r[c2])[:10]
    except Exception as e:
        print("[warn] 深市上市日期失败: %s" % e)

    try:
        df = ak.stock_info_bj_name_code()
        c1 = pick_col(df, "证券代码", "代码")
        c2 = pick_col(df, "上市日期")
        if c1 and c2:
            for _, r in df.iterrows():
                out[str(r[c1]).zfill(6)] = str(r[c2])[:10]
    except Exception as e:
        print("[warn] 北交所上市日期失败: %s" % e)

    print("[ok] 上市日期 %d 条" % len(out))
    return out


# ---------------------------------------------------------------- 数据源：日线

def bars_from_akshare(code, start, end):
    if not HAS_AK:
        return None
    try:
        df = ak.stock_zh_a_hist(symbol=code, period="daily",
                                start_date=start, end_date=end,
                                adjust="qfq")
        if df is None or df.empty:
            return None
        c_d = pick_col(df, "日期")
        c_o = pick_col(df, "开盘")
        c_c = pick_col(df, "收盘")
        c_h = pick_col(df, "最高")
        c_l = pick_col(df, "最低")
        c_v = pick_col(df, "成交量")
        if not (c_d and c_c):
            return None
        bars = []
        for _, r in df.iterrows():
            close = fnum(r[c_c])
            if close is None or close <= 0:
                continue
            bars.append({
                "d": str(r[c_d])[:10],
                "o": fnum(r[c_o], close),
                "c": close,
                "h": fnum(r[c_h], close),
                "l": fnum(r[c_l], close),
                "v": fnum(r[c_v], 0) or 0,
            })
        return bars[-BARS_N:] if len(bars) >= MIN_BARS else None
    except Exception:
        return None


def bars_from_tencent(code, count=BARS_N):
    sym = ("sh" if code[0] in "65" else ("bj" if code[0] in "48" else "sz")) + code
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
           "?param=%s,day,,,%d,qfq" % (sym, count))
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": UA,
                                                   "Referer": "https://gu.qq.com/"})
        node = (r.json().get("data") or {}).get(sym) or {}
        arr = node.get("qfqday") or node.get("day") or []
        bars = []
        for a in arr:
            if len(a) < 6:
                continue
            close = fnum(a[2])
            if close is None or close <= 0:
                continue
            bars.append({"d": a[0], "o": fnum(a[1], close), "c": close,
                         "h": fnum(a[3], close), "l": fnum(a[4], close),
                         "v": fnum(a[5], 0) or 0})
        return bars[-BARS_N:] if len(bars) >= MIN_BARS else None
    except Exception:
        return None


def bars_from_sina(code, count=BARS_N):
    """新浪日线，服务端可用（浏览器无 CORS 头，但服务端不受限）"""
    sym = ("sh" if code[0] in "6" else ("bj" if code[0] in "48" else "sz")) + code
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "CN_MarketData.getKLineData?symbol=%s&scale=240&ma=no&datalen=%d"
           % (sym, count))
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": UA,
                                                   "Referer": "https://finance.sina.com.cn/"})
        arr = r.json()
        if not isinstance(arr, list):
            return None
        bars = []
        for a in arr:
            close = fnum(a.get("close"))
            if close is None or close <= 0:
                continue
            bars.append({
                "d": str(a.get("day"))[:10],
                "o": fnum(a.get("open"), close),
                "c": close,
                "h": fnum(a.get("high"), close),
                "l": fnum(a.get("low"), close),
                "v": (fnum(a.get("volume"), 0) or 0) / 100.0,   # 股 -> 手
            })
        return bars[-BARS_N:] if len(bars) >= MIN_BARS else None
    except Exception:
        return None


def fetch_bars(code, start, end, retries=2):
    for attempt in range(retries + 1):
        bars = bars_from_akshare(code, start, end)
        if bars:
            return bars, "akshare"
        bars = bars_from_sina(code)
        if bars:
            return bars, "sina"
        bars = bars_from_tencent(code)
        if bars:
            return bars, "tencent"
        if attempt < retries:
            time.sleep(0.5 + random.random() * 0.5)
    return None, None


# ---------------------------------------------------------------- 因子

def compute_factors(bars):
    if not bars or len(bars) < MIN_BARS:
        return None
    c = [float(b["c"]) for b in bars]
    h = [float(b["h"]) for b in bars]
    l = [float(b["l"]) for b in bars]
    v = [float(b["v"]) for b in bars]
    n = len(c)
    close = c[-1]

    ma5 = mean(c[-5:]) if n >= 5 else None
    ma10 = mean(c[-10:]) if n >= 10 else None
    ma20 = mean(c[-20:]) if n >= 20 else None
    ma60 = mean(c[-60:]) if n >= 60 else None

    high20 = max(h[-20:]) if n >= 20 else None
    low20 = min(l[-20:]) if n >= 20 else None

    avg_vol5 = mean(v[-6:-1]) if n >= 6 else 0.0

    ret5 = (close - c[-6]) / c[-6] * 100 if n >= 6 and c[-6] else None
    ret20 = (close - c[-21]) / c[-21] * 100 if n >= 21 and c[-21] else None

    dif_s, dea_s, hist_s = macd(c)

    golden_days = None
    lo = max(1, n - 60)
    for i in range(n - 1, lo - 1, -1):
        if dif_s[i - 1] <= dea_s[i - 1] and dif_s[i] > dea_s[i]:
            golden_days = n - 1 - i
            break

    ma_align = bool(ma5 and ma10 and ma20 and ma5 > ma10 > ma20 and close > ma5)
    is_new_high = bool(high20 and close >= high20 * 0.999)
    near_ma10 = bool(ma10 and abs(close - ma10) / ma10 <= 0.02)
    bias20 = (close - ma20) / ma20 * 100 if ma20 else None
    vol_ratio_bar = (v[-1] / avg_vol5) if avg_vol5 > 0 else None

    return {
        "close": close, "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60,
        "high20": high20, "low20": low20, "avgVol5": avg_vol5,
        "ret5": ret5, "ret20": ret20, "bias20": bias20,
        "dif": dif_s[-1], "dea": dea_s[-1], "hist": hist_s[-1],
        "goldenDays": golden_days,
        "maAlign": ma_align, "isNewHigh": is_new_high, "nearMa10": near_ma10,
        "volRatioBar": vol_ratio_bar, "bars": n,
    }


def composite_score(s, f):
    """多因子合成 0-100，权重与前端一致"""
    items = [
        (15, (f["ret5"] + 10) * 5 if f["ret5"] is not None else None),
        (20, (f["ret20"] + 20) * 2.5 if f["ret20"] is not None else None),
        (15, s["volRatio"] * 30),
        (10, 50 - f["bias20"] * 2.5 if f["bias20"] is not None else None),
        (15, 100 if f["maAlign"] else 0),
        (10, (f["dif"] + 2) * 25),
        (10, (15 - s["pe"]) * 100 / 15 if (s.get("pe") and s["pe"] > 0) else 0),
        (5, (3 - s["pb"]) * 100 / 3 if (s.get("pb") and s["pb"] > 0) else 0),
    ]
    sw, sv = 0.0, 0.0
    for w, val in items:
        if val is None:
            continue
        sw += w
        sv += clamp(val, 0, 100) * w
    return (sv / sw) if sw else None


# ---------------------------------------------------------------- 策略

def eval_strategy(key, s, f, p):
    """返回 None 表示不满足；否则返回 (score, stop, reasons, composite)"""
    if not f:
        return None
    score, stop, reasons, comp = 0, None, [], None

    if key == "breakout":
        if not f["isNewHigh"]:
            return None
        if s["volRatio"] < p["minVol"]:
            return None
        score = 5 if s["volRatio"] >= 3 else (4 if s["volRatio"] >= 2 else 3)
        if s["chg"] >= p["maxChg"] - 1.5:
            score += 1
            reasons.append("涨幅接近上限，动能强")
        if f["high20"] and f["close"] / f["high20"] >= 0.995:
            score += 1
            reasons.append("收盘价站上 20 日新高")
        stop = max(f["ma5"] or 0, f["close"] * 0.93)
        reasons.insert(0, "放量创 20 日新高，量比 %.2f" % s["volRatio"])

    elif key == "oversold_bounce":
        if f["ret5"] is None or f["ret5"] > p["maxRet5"]:
            return None
        if s["volRatio"] > p["maxVolBounce"]:
            return None
        if f["low20"] is not None and f["close"] < f["low20"]:
            return None
        score = 5 if f["ret5"] <= -15 else (4 if f["ret5"] <= -12 else 3)
        if s["volRatio"] <= 0.5:
            score += 1
            reasons.append("缩量到位，抛压衰竭")
        stop = f["low20"]
        reasons.insert(0, "5 日回调 %.1f%%，超跌后企稳" % f["ret5"])

    elif key == "pullback":
        if f["ret20"] is None or f["ret20"] < p["minRet20"]:
            return None
        if not f["nearMa10"] or s["volRatio"] > 0.9:
            return None
        score = 5 if f["ret20"] >= 25 else (4 if f["ret20"] >= 20 else 3)
        if s["volRatio"] <= 0.7:
            score += 1
            reasons.append("回踩幅度浅，守住 10 日线")
        stop = (f["ma10"] or f["close"]) * 0.97
        reasons.insert(0, "20 日涨幅 %.1f%%，强势中缩量回踩" % f["ret20"])

    elif key == "ma_trend":
        if not f["maAlign"]:
            return None
        if f["ret20"] is None or f["ret20"] < p["minRet20"]:
            return None
        if f["bias20"] is not None and f["bias20"] > p["maxBias"]:
            return None
        score = 5 if f["ret20"] >= 30 else (4 if f["ret20"] >= 20 else 3)
        if s["volRatio"] >= 1.2:
            score += 1
            reasons.append("量能同步放大")
        stop = (f["ma20"] or f["close"]) * 0.95
        reasons.insert(0, "均线多头排列，20 日涨 %.1f%%" % f["ret20"])

    elif key == "macd_golden":
        if f["dif"] is None or f["dif"] < p["minDif"]:
            return None
        if f["goldenDays"] is None or f["goldenDays"] > p["maxDays"] + 1:
            return None
        score = 5 if f["dif"] >= 0.8 else (4 if f["dif"] >= 0.4 else 3)
        if f["hist"] > 0:
            score += 1
            reasons.append("MACD 柱翻红")
        if f["goldenDays"] == 0:
            score += 1
            reasons.append("当日金叉")
        stop = (f["ma10"] or f["close"]) * 0.96
        reasons.insert(0, "DIF %.2f 上穿 DEA，金叉第 %d 日" % (f["dif"], f["goldenDays"] + 1))

    elif key == "value_low":
        if not (s.get("pe") and 0 < s["pe"] <= p["maxPe"]):
            return None
        if not (s.get("pb") and 0 < s["pb"] <= p["maxPb"]):
            return None
        score = 5 if s["pe"] <= 8 else (4 if s["pe"] <= 12 else 3)
        if s["pb"] <= 1:
            score += 1
            reasons.append("市净率低于 1，破净状态")
        if f["ret20"] is not None and f["ret20"] > 0:
            score += 1
            reasons.append("20 日涨幅转正")
        stop = f["close"] * 0.93
        reasons.insert(0, "PE %.1f / PB %.2f，估值处于低位" % (s["pe"], s["pb"]))

    elif key == "multi_factor":
        comp = composite_score(s, f)
        if comp is None:
            return None
        if comp >= 85:
            score = 5
        elif comp >= 70:
            score = 4
        elif comp >= 55:
            score = 3
        elif comp >= 40:
            score = 2
        else:
            score = 1
        stop = f["close"] * 0.95
        reasons.insert(0, "综合因子得分 %d 分（动量/量能/均线/估值）" % round(comp))

    return clamp(int(round(score)), 1, 5), stop, reasons, comp


# ---------------------------------------------------------------- 主流程

def main():
    today = datetime.date.today()
    date_str = today.strftime("%Y-%m-%d")
    print("=== QuantLab 数据生成 %s ===" % date_str)

    # 1. 快照
    snap = spot_from_akshare()
    src_snap = "akshare"
    if len(snap) < 1000:
        alt = spot_from_tencent()
        if len(alt) > len(snap):
            snap, src_snap = alt, "tencent"
    if not snap:
        print("[error] 两个数据源都没拿到快照，保留旧文件")
        return 1
    print("[info] 快照来源=%s，共 %d 只" % (src_snap, len(snap)))

    # 2. 上市日期（仅 AKShare 提供）
    listing = load_listing_dates()

    # 3. 全市场温度（用全量快照，比前端抽样更准）
    up = sum(1 for s in snap if s["chg"] > 0.01)
    down = sum(1 for s in snap if s["chg"] < -0.01)
    flat = len(snap) - up - down
    limit_up = sum(1 for s in snap if s["chg"] >= 9.9)
    limit_down = sum(1 for s in snap if s["chg"] <= -9.9)
    amount_all = sum(s["amount"] for s in snap)
    up_ratio = up / len(snap) if snap else 0
    lu_ratio = limit_up / max(1, limit_up + limit_down)
    mkt_score = int(clamp(up_ratio * 100 * 0.6 + lu_ratio * 40, 0, 100))
    label = ("偏热" if mkt_score >= 70 else "温和" if mkt_score >= 55 else
             "中性" if mkt_score >= 45 else "偏冷" if mkt_score >= 30 else "低迷")
    market = {
        "score": mkt_score, "label": label,
        "up": up, "down": down, "flat": flat,
        "limitUp": limit_up, "limitDown": limit_down,
        "amount": amount_all, "sample": len(snap), "scope": "全市场",
    }
    print("[info] 市场温度 %d(%s) 涨%d 跌%d 涨停%d" % (mkt_score, label, up, down, limit_up))

    # 4. 过滤
    now = today
    filtered = []
    for s in snap:
        name = s["name"]
        if "ST" in name or "st" in name or "退" in name:
            continue
        if name[:1] in ("N", "C"):
            continue
        if s["price"] <= 0 or s["chg"] >= 9.95:
            continue
        listed = listing.get(s["code"])
        if listed:
            try:
                d0 = datetime.date.fromisoformat(listed)
                if (now - d0).days < 60:
                    continue
            except ValueError:
                pass
        filtered.append(s)
    print("[info] 过滤后 %d 只" % len(filtered))

    filtered.sort(key=lambda x: x["amount"], reverse=True)
    pool = filtered[:POOL_MAX]

    # 5. 日线
    start = (today - datetime.timedelta(days=400)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    bars_map, src_bars, failed = {}, {"akshare": 0, "sina": 0, "tencent": 0}, 0
    t0 = time.time()

    from concurrent.futures import ThreadPoolExecutor, as_completed

    def job(s):
        return s["code"], fetch_bars(s["code"], start, end)

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = [ex.submit(job, s) for s in pool]
        done = 0
        for fu in as_completed(futs):
            code, (bars, src) = fu.result()
            done += 1
            if bars:
                bars_map[code] = bars
                src_bars[src or "akshare"] += 1
            else:
                failed += 1
            if done % 100 == 0:
                print("  日线 %d/%d  成功 %d  失败 %d  %.0fs"
                      % (done, len(pool), len(bars_map), failed, time.time() - t0))

    print("[info] 日线完成：成功 %d，失败 %d，来源 %s，耗时 %.0fs"
          % (len(bars_map), failed, src_bars, time.time() - t0))

    if len(bars_map) < 10:
        print("[error] 有效日线太少，保留旧文件")
        return 1

    # 6. 策略评估
    fac_cache = {}
    by_strategy = {}
    for key, (lo, hi, take) in ROUGH.items():
        hits = []
        for s in filtered:
            code = s["code"]
            if code not in bars_map:
                continue
            if s["chg"] < lo or s["chg"] > hi:
                continue
            if key == "value_low":
                if not (s.get("pe") and 0 < s["pe"] <= DEFAULTS["maxPe"]):
                    continue
                if not (s.get("pb") and 0 < s["pb"] <= DEFAULTS["maxPb"]):
                    continue
            if key == "breakout" and s["volRatio"] < DEFAULTS["minVol"]:
                continue
            if code not in fac_cache:
                fac_cache[code] = compute_factors(bars_map[code])
            f = fac_cache[code]
            r = eval_strategy(key, s, f, DEFAULTS)
            if not r:
                continue
            score, stop, reasons, comp = r
            hits.append({
                "code": s["code"], "name": s["name"],
                "price": s["price"], "chg": s["chg"],
                "score": score, "position": POS_MAP.get(score, 3),
                "stop": round(stop, 2) if stop else None,
                "reasons": reasons,
                "composite": round(comp, 1) if comp is not None else None,
                "amount": s["amount"],
            })
        hits.sort(key=lambda x: (-x["score"], -(x["composite"] or 0), -x["amount"]))
        by_strategy[key] = hits[:DEFAULTS["count"]]
        print("  %-16s 命中 %d" % (NAMES[key], len(hits)))

    # 7. 汇总去重 + 共振加权
    agg = {}
    for key, hits in by_strategy.items():
        for h in hits:
            cur = agg.get(h["code"])
            if not cur:
                cur = agg[h["code"]] = {
                    "code": h["code"], "name": h["name"],
                    "price": h["price"], "chg": h["chg"],
                    "score": h["score"], "position": h["position"],
                    "stop": h["stop"], "reasons": list(h["reasons"]),
                    "composite": h["composite"], "hits": [], "amount": h["amount"],
                }
            cur["hits"].append({"strategy": key, "label": NAMES[key], "score": h["score"]})
            if h["score"] > cur["score"]:
                cur["score"] = h["score"]
                cur["position"] = h["position"]
                cur["stop"] = h["stop"]
                cur["reasons"] = list(h["reasons"])
            if h["composite"] is not None and (cur["composite"] is None or h["composite"] > cur["composite"]):
                cur["composite"] = h["composite"]

    for a in agg.values():
        a["resonance"] = len(a["hits"])
        if a["resonance"] >= 3 and a["score"] < 5:
            a["score"] += 1
        elif a["resonance"] == 2 and a["score"] < 4:
            a["score"] += 1
        a["score"] = int(clamp(a["score"], 1, 5))
        a["position"] = POS_MAP.get(a["score"], 3)

    ranked = sorted(agg.values(),
                    key=lambda x: (-x["score"], -x["resonance"],
                                   -(x["composite"] or 0), -x["amount"]))
    # 每策略最多贡献 3 只，避免 10 只推荐全部来自同一类信号
    picks, used = [], {}
    for a in ranked:
        tags = [h["strategy"] for h in a["hits"]] or ["multi_factor"]
        if all(used.get(t, 0) >= 3 for t in tags) and len(picks) < 10:
            continue
        picks.append(a)
        for t in tags:
            used[t] = used.get(t, 0) + 1
        if len(picks) >= 10:
            break
    if len(picks) < 10:
        for a in ranked:
            if a not in picks:
                picks.append(a)
            if len(picks) >= 10:
                break

    # 星级按当日这 10 只的相对强度校准：策略分是绝对门槛，容易扎堆满分，
    # 展示用相对分位才有区分度（5★ 只给最强的 2 只）
    STARS = [5, 5, 4, 4, 4, 3, 3, 3, 2, 2]
    for i, a in enumerate(picks):
        a["rawScore"] = a["score"]
        a["score"] = STARS[i] if i < len(STARS) else 2
        a["position"] = POS_MAP.get(a["score"], 3)

    # 8. 输出
    payload = {
        "schema": 1,
        "date": date_str,
        "generatedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": {"snapshot": src_snap, "bars": src_bars, "listing": len(listing)},
        "market": market,
        "picks": [{k: v for k, v in p.items() if k != "amount"} for p in picks],
        "byStrategy": {
            k: [{kk: vv for kk, vv in h.items() if kk != "amount"} for h in v]
            for k, v in by_strategy.items()
        },
        "pool": [
            {"code": s["code"], "name": s["name"], "price": s["price"], "chg": s["chg"],
             "amount": s["amount"], "pe": s.get("pe"), "pb": s.get("pb"),
             "volRatio": s["volRatio"], "turnover": s["turnover"]}
            for s in filtered[:POOL_MAX]
        ],
        "counts": {
            "universe": len(snap), "filtered": len(filtered),
            "barsOk": len(bars_map), "barsFailed": failed,
        },
    }

    payload = sanitize(payload)
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT_PATH)

    size_kb = os.path.getsize(OUT_PATH) / 1024
    print("[done] 写入 %s（%.0f KB），推荐 %d 只" % (OUT_PATH, size_kb, len(picks)))
    for i, p in enumerate(picks[:5], 1):
        print("  %d. %s %s %d★ %d%% 止损%s" %
              (i, p["code"], p["name"], p["score"], p["position"], p["stop"]))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)

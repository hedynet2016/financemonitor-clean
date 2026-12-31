#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sentiment_index.py — 自訂多空評分指標（2026-10-16 新增）

使用者自訂的七項指標，第 1~6 項各 5/10/15 分、第 7 項 −10/0/+10 分，
合計 20 ~ 100 分（判定門檻維持原始標準，基準顯示 50 分）：

  1. 最新費半表現        費城半導體指數（^SOX）單日漲跌幅
                         [2026-11-06] 自「美股前 20 大平均漲跌 ±3%」改為：
                         [2026-12-02] 跌 > 3% → 5 分；漲 > 3% → 15 分；±3% 之間 → 10 分
  2. 最新美國 CPI 表現   實際 vs 市場預期
                         超出預期 → 5 分；低於預期 → 15 分；無最新數據 → 10 分
  3. 最新美國非農就業    實際 vs 市場預期（同上）
  4. 最新國際油價表現    Brent 布蘭特原油單日漲跌幅（Yahoo BZ=F）
                         漲 > 3% → 5 分（超出預期，通膨壓力，偏空）
                         跌 > 3% → 15 分（低於預期，偏多）；其他 → 10 分
  5. 前一日台股表現      加權指數漲跌點數
                         漲 > 500 點 → 5 分；跌 > 500 點 → 15 分；其他 → 10 分
  6. 最新 NVDA 收盤表現  NVDA 單日漲跌幅（Yahoo NVDA 日線）
                         [2026-11-20] 漲 > 3% → 15 分；跌 > 3% → 5 分；
                         ±3% 之間 → 10 分
  7. 最新費半盤後交易    費城半導體指數盤後交易漲跌幅（Yahoo ^SOX 分 K 含盤後）
                         [2026-12-02] 漲 > 3% → +10 分；跌 > 3% → −10 分；
                         其餘 → 0 分

判定：合計 > 60 → 建議做多 🔴；< 50 → 建議做空 🟢；50 ~ 60 → 觀望 ⚪
      門檻維持原始標準，不隨指標項數調整
比對：11:30 以台指期（TXF）漲跌比對方向命中率（見 format_hitrate_section）

資料來源（皆免 API key）：
  - 費半指數：          Yahoo spark v8（^SOX 日線，一次請求）
  - 費半盤後：          Yahoo chart v8（^SOX 5 分 K＋includePrePost，
                        取 16:00 ET 後最後成交價 vs 常規收盤）
  - CPI / 非農：        TradingView 經濟行事曆（含 forecast / actual）
  - 布蘭特油價：        Yahoo BZ=F 日線（最新收盤 vs 前一交易日漲跌幅）
  - 前一日台股：        證交所 FMTQIK（發行量加權股價指數＋漲跌點數），Yahoo ^TWII 備援
  - NVDA 股價：         Yahoo NVDA 日線（最新收盤 vs 前一交易日漲跌幅）
  - WTI 油價參考：      Yahoo CL=F（僅供顯示，不計分）
"""

import html
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import requests

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

logger = logging.getLogger(__name__)

TPE = ZoneInfo('Asia/Taipei') if ZoneInfo else timezone(timedelta(hours=8))

# ── 常數 ────────────────────────────────────────────────────────────
STATE_FILE = 'sentiment_index_state.json'
SCORE_BEAR, SCORE_NEUTRAL, SCORE_BULL = 5, 10, 15
BASE_TOTAL = 50                  # 中性基準（僅用於顯示；維持原始標準，不隨項數調整）
BULL_THRESHOLD = 60              # 總分 > 60 → 建議做多
BEAR_THRESHOLD = 50              # 總分 < 50 → 建議做空；50 ~ 60 → 觀望
TOTAL_MAX = 100                  # [2026-12-02] 第 7 項改雙向計分後實際滿分 90+10=100
SENTI_MAX_AGE_DAYS = 45          # CPI / 非農：約 1.5 個月，確保月度指標下次公布前仍有效
HISTORY_MAX = 60                 # 命中率歷史保留筆數
HIT_STATS_N = 10                 # 顯示近 N 次命中率
HIT_BLOCK = 23                   # 11:30（block = hour*2 + minute//30）
OIL_MOVEMENT_THRESHOLD_PCT = 3.0 # Brent 布蘭特油價單日漲跌幅門檻（%）
TAIEX_THRESHOLD_PTS = 500.0      # 前一日台股漲跌門檻（點）
SOX_INDEX_SYMBOL = '^SOX'        # 費城半導體指數（第 1 項計分來源）
SOX_MOVEMENT_THRESHOLD_PCT = 3.0 # [2026-12-02] 費半指數單日漲跌幅門檻（%，原 5%）
NVDA_SYMBOL = 'NVDA'             # 輝達（第 6 項計分來源，2026-11-20 新增）
NVDA_MOVEMENT_THRESHOLD_PCT = 3.0  # NVDA 單日漲跌幅門檻（%）
# ── 第 7 項：費半盤後交易（2026-12-01 新增）────────────────────────
SOX_POST_THRESHOLD_PCT = 3.0     # [2026-12-02] 盤後漲跌幅門檻（%，原 5%）
SOX_POST_BULL_SCORE = 10         # [2026-12-02] 盤後漲 > 3% → +10 分
SOX_POST_BEAR_SCORE = -10        # [2026-12-02] 盤後跌 > 3% → −10 分
SOX_POST_OTHER_SCORE = 0         # [2026-12-02] 其餘（±3% 內、平盤、無資料）→ 0 分
YAHOO_CHART_URL = ('https://query1.finance.yahoo.com/v8/finance/chart/'
                   '%5ESOX')     # ^SOX 分 K（含盤後）

_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
       '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36')
_HEADERS = {'User-Agent': _UA, 'Accept': 'application/json, text/plain, */*'}

TV_CAL_URL = 'https://economic-calendar.tradingview.com/events'
# v8 回扁平格式（{"BZ=F": {timestamp, close, previousClose…}}），Render 已實證可用；
# 解析一律走 _spark_response()（同時相容 v7 的 spark.result 嵌套格式）
YAHOO_SPARK_URL = 'https://query1.finance.yahoo.com/v8/finance/spark'
TWSE_FMTQIK_URL = 'https://www.twse.com.tw/exchangeReport/FMTQIK'

# TradingView 事件標題偏好（依序取第一個命中；採精確比對避免誤抓子項）
CPI_TITLES = ['CPI y/y', 'CPI m/m', 'CPI']
NFP_TITLES = ['Non Farm Payrolls', 'Nonfarm Payrolls', 'Non-Farm Payrolls']


# ── 通用工具 ────────────────────────────────────────────────────────
def now_tpe() -> datetime:
    return datetime.now(TPE)


def _num(v) -> Optional[float]:
    """把 '0.2%' / '90K' / 336.94 之類的值轉成 float，失敗回 None"""
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(',', '').replace('%', '').replace(' ', '')
    if not s or s in ('-', '—', 'N/A', 'n/a'):
        return None
    mult = 1.0
    tail = s[-1:]
    if tail in ('K', 'k'):
        mult, s = 1e3, s[:-1]
    elif tail in ('M', 'm'):
        mult, s = 1e6, s[:-1]
    elif tail in ('B', 'b'):
        mult, s = 1e9, s[:-1]
    try:
        return float(s) * mult
    except ValueError:
        return None


def _fmt_num(v: Optional[float]) -> str:
    if v is None:
        return '—'
    if v == int(v) and abs(v) >= 100:
        return f'{int(v):,}'
    return f'{v:g}'


def _score_label(score: int) -> str:
    return {SCORE_BULL: '15 分', SCORE_NEUTRAL: '10 分', SCORE_BEAR: '5 分'}.get(score, f'{score} 分')


# ── 1. 費半指數（^SOX 單日漲跌幅 ±3%，2026-12-02 起；2026-11-06 起取代美股前 20 大）──
def fetch_sox_index() -> Dict:
    """費城半導體指數（^SOX）最新收盤與前一交易日漲跌幅（Yahoo spark 日線）"""
    out = {'symbol': SOX_INDEX_SYMBOL, 'label': '費城半導體指數（SOX）',
           'date': None, 'last': None, 'prev': None, 'pct': None,
           'source': None, 'error': None}
    try:
        d = _spark_response([SOX_INDEX_SYMBOL], '1mo').get(SOX_INDEX_SYMBOL) or {}
    except Exception as e:
        out['error'] = f'Yahoo ^SOX {type(e).__name__}: {e}'
        return out

    # 主要路徑：日線最後兩個有效收盤（08:00 台北時美股已收盤，即最新交易日）
    seq = [(t, c) for t, c in zip(d.get('timestamp') or [], d.get('closes') or []) if c]
    if len(seq) >= 2:
        _, prev = seq[-2]
        ct, last = seq[-1]
        out.update({'prev': float(prev), 'last': float(last),
                    'pct': (float(last) / float(prev) - 1) * 100,
                    'date': _ts_to_dt(ct).astimezone(TPE).strftime('%Y-%m-%d') if ct else None,
                    'source': 'Yahoo Finance ^SOX（費城半導體指數）'})
        return out

    # 備援：meta 現價與官方漲跌幅
    meta = d.get('meta') or {}
    pct = meta.get('regularMarketChangePercent')
    last = meta.get('regularMarketPrice')
    if pct is not None and last is not None:
        ct = meta.get('regularMarketTime')
        out.update({'last': float(last),
                    'pct': float(pct),
                    'date': _ts_to_dt(ct).astimezone(TPE).strftime('%Y-%m-%d') if ct else None,
                    'source': 'Yahoo Finance ^SOX（費城半導體指數）'})
        return out

    out['error'] = 'Yahoo ^SOX 日線資料不足（<2 筆）'
    return out


def score_sox_index(data: Dict) -> Tuple[int, str]:
    """費半指數單日漲跌幅計分（[2026-12-02] 使用者指定規格）：
       漲 > 3% → 15 分；跌 > 3% → 5 分；±3% 之間（含無資料）→ 10 分
    """
    pct = (data or {}).get('pct')
    if pct is None:
        return SCORE_NEUTRAL, '無法取得費半指數資料（視為無最新數據）'
    if pct > SOX_MOVEMENT_THRESHOLD_PCT:
        return SCORE_BULL, (f'費半指數漲 {pct:+.2f}%'
                            f'（漲逾 {SOX_MOVEMENT_THRESHOLD_PCT:g}%）')
    if pct < -SOX_MOVEMENT_THRESHOLD_PCT:
        return SCORE_BEAR, (f'費半指數跌 {pct:+.2f}%'
                            f'（跌逾 {SOX_MOVEMENT_THRESHOLD_PCT:g}%）')
    return SCORE_NEUTRAL, (f'費半指數漲跌 {pct:+.2f}%'
                           f'（±{SOX_MOVEMENT_THRESHOLD_PCT:g}% 之間）')


def _spark_response(symbols: List[str], rng: str = '5d') -> Dict[str, Dict]:
    """Yahoo spark 一次取多檔，回傳統一結構 {sym: {meta, timestamp, closes}}

    相容兩種回應格式：
      v7（現行）：{"spark": {"result": [{"symbol":…, "response": [{meta,timestamp,indicators}]}]}}
      v8（舊）：  {"AAPL": {"timestamp": [...], "close": [...]}}
    """
    resp = requests.get(
        YAHOO_SPARK_URL,
        params={'symbols': ','.join(symbols), 'range': rng, 'interval': '1d'},
        headers={'User-Agent': _UA}, timeout=25)
    resp.raise_for_status()
    j = resp.json()
    out = {}
    for it in (j.get('spark') or {}).get('result') or []:
        sym = str(it.get('symbol') or '').upper()
        rl = it.get('response') or []
        if not rl:
            continue
        r = rl[0]
        out[sym] = {
            'meta': r.get('meta') or {},
            'timestamp': r.get('timestamp') or [],
            'closes': ((((r.get('indicators') or {}).get('quote') or [{}])[0]
                        .get('close')) or []),
        }
    if not out:  # v8 舊格式（以 symbol 為頂層 key）
        for sym in symbols:
            d = j.get(sym) or j.get(sym.upper()) or {}
            if d:
                out[sym.upper()] = {'meta': {}, 'timestamp': d.get('timestamp') or [],
                                    'closes': d.get('close') or []}
    return out


# ── 2/3/4. 經濟事件（實際 vs 市場預期）────────────────────────────
def _tv_events(days_back: int = 75, days_fwd: int = 2) -> List[Dict]:
    """TradingView 經濟行事曆（美國），含 forecast / actual"""
    now = datetime.now(timezone.utc)
    resp = requests.get(
        TV_CAL_URL,
        params={'from': (now - timedelta(days=days_back)).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                'to': (now + timedelta(days=days_fwd)).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                'countries': 'US'},
        headers={'User-Agent': _UA, 'Accept': 'application/json',
                 'Origin': 'https://www.tradingview.com',
                 'Referer': 'https://www.tradingview.com/'},
        timeout=25)
    resp.raise_for_status()
    return resp.json().get('result') or []


def _parse_event_date(raw: str) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw)[:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _pick_event(events: List[Dict], titles: List[str], max_age_days: int) -> Optional[Dict]:
    """在 max_age_days 內取最近一次符合標題的已公布事件"""
    now = datetime.now(timezone.utc)
    limit = now - timedelta(days=max_age_days)
    cands = []
    for e in events:
        title = str(e.get('title', '')).strip()
        if title not in titles:
            continue
        if str(e.get('currency', '')).upper() != 'USD':
            continue
        dt = _parse_event_date(e.get('date'))
        if dt is None or dt > now or dt < limit:
            continue
        cands.append((dt, e))
    if not cands:
        return None
    cands.sort(key=lambda x: x[0])
    dt, ev = cands[-1]
    return {'title': ev.get('title'), 'dt': dt,
            'actual': _num(ev.get('actual')), 'forecast': _num(ev.get('forecast')),
            'previous': _num(ev.get('previous')), 'source': ev.get('source'),
            'raw_actual': ev.get('actual'), 'raw_forecast': ev.get('forecast')}


def _score_surprise(ev: Optional[Dict]) -> Tuple[int, str]:
    """實際 vs 市場預期：超出 → 5 分；低於 → 15 分；無資料/符合 → 10 分"""
    if not ev:
        return SCORE_NEUTRAL, '無最新數據'
    a, f = ev.get('actual'), ev.get('forecast')
    if a is None or f is None:
        return SCORE_NEUTRAL, '無最新數據（缺實際或預期值）'
    if a > f:
        return SCORE_BEAR, '超出市場預期'
    if a < f:
        return SCORE_BULL, '低於市場預期'
    return SCORE_NEUTRAL, '符合市場預期'


def fetch_econ_events() -> Dict:
    out = {'events': [], 'source': None, 'error': None}
    try:
        out['events'] = _tv_events()
        out['source'] = 'TradingView 經濟行事曆'
    except Exception as e:
        out['error'] = f'TradingView {type(e).__name__}: {e}'
    return out


# ── 5. 前一日台股 ──────────────────────────────────────────────────
def fetch_prev_taiex() -> Dict:
    """前一個交易日加權指數收盤與漲跌點數（證交所 FMTQIK，Yahoo 備援）"""
    out = {'date': None, 'close': None, 'change': None, 'source': None, 'error': None}
    try:
        resp = requests.get(TWSE_FMTQIK_URL,
                            params={'response': 'json',
                                    'date': now_tpe().strftime('%Y%m%d')},
                            headers={'User-Agent': _UA}, timeout=20)
        resp.raise_for_status()
        data = resp.json().get('data') or []
        today_roc = _roc_date(now_tpe())
        rows = []
        for r in data:
            if len(r) < 6:
                continue
            rows.append({'roc': str(r[0]).strip(),
                         'close': _num(str(r[4]).replace(',', '')),
                         'change': _num(str(r[5]).replace(',', ''))})
        prev = [r for r in rows if r['roc'] < today_roc and r['close'] is not None]
        if not prev:
            prev = [r for r in rows if r['close'] is not None]
        if prev:
            last = prev[-1]
            out.update({'date': _roc_to_display(last['roc']), 'close': last['close'],
                        'change': last['change'], 'source': '證交所 FMTQIK'})
            return out
        out['error'] = '證交所 FMTQIK 無資料'
    except Exception as e:
        out['error'] = f'證交所 FMTQIK {type(e).__name__}: {e}'

    # 備援：Yahoo ^TWII 日收盤序列
    try:
        resp = requests.get(YAHOO_SPARK_URL,
                            params={'symbols': '^TWII', 'range': '10d', 'interval': '1d'},
                            headers={'User-Agent': _UA}, timeout=20)
        resp.raise_for_status()
        d = resp.json().get('^TWII') or {}
        closes = [c for c in (d.get('close') or []) if c]
        if len(closes) >= 2:
            out.update({'date': None, 'close': closes[-1],
                        'change': closes[-1] - closes[-2], 'source': 'Yahoo ^TWII'})
            out['error'] = None
    except Exception as e:
        out.setdefault('error', '')
        out['error'] = (out['error'] or '') + f' | Yahoo ^TWII {type(e).__name__}: {e}'
    return out


def _roc_date(dt: datetime) -> str:
    """西元日期 → 民國年字串，如 115/10/16（與證交所格式一致，可直接字串比較）"""
    return f'{dt.year - 1911:03d}/{dt.month:02d}/{dt.day:02d}'


def _roc_to_display(roc: str) -> str:
    parts = roc.split('/')
    if len(parts) != 3:
        return roc
    try:
        return f'{int(parts[0]) + 1911}/{parts[1]}/{parts[2]}'
    except ValueError:
        return roc


def score_prev_taiex(data: Dict) -> Tuple[int, str]:
    """前一日台股：跌逾 500 點 → 15 分；漲逾 500 點 → 5 分；其他 → 10 分

    注意方向與第 1 項（美股）相反：此項為逆勢（跌深反彈）設計。
    """
    ch = (data or {}).get('change')
    if ch is None:
        return SCORE_NEUTRAL, '無法取得前一日台股資料（視為無最新數據）'
    if ch < -TAIEX_THRESHOLD_PTS:
        return SCORE_BULL, f'加權指數跌 {abs(ch):,.0f} 點（跌逾 500 點）'
    if ch > TAIEX_THRESHOLD_PTS:
        return SCORE_BEAR, f'加權指數漲 {ch:,.0f} 點（漲逾 500 點）'
    return SCORE_NEUTRAL, f'加權指數 {ch:+,.0f} 點（未達 ±500 點）'


# ── 6. NVDA 收盤表現（單日漲跌幅 ±3%，2026-11-20 新增）────────────
def fetch_nvda() -> Dict:
    """NVDA 最新收盤與前一交易日漲跌幅（Yahoo NVDA 日線）"""
    out = {'symbol': NVDA_SYMBOL, 'label': 'NVDA 輝達', 'date': None,
           'last': None, 'prev': None, 'pct': None, 'source': None, 'error': None}
    try:
        d = _spark_response([NVDA_SYMBOL], '1mo').get(NVDA_SYMBOL) or {}
    except Exception as e:
        out['error'] = f'Yahoo NVDA {type(e).__name__}: {e}'
        return out

    seq = [(t, c) for t, c in zip(d.get('timestamp') or [], d.get('closes') or []) if c]
    if len(seq) >= 2:
        _, prev = seq[-2]
        ct, last = seq[-1]
    else:
        # 備援：以 meta 的現價與前收計算
        meta = d.get('meta') or {}
        last = meta.get('regularMarketPrice')
        prev = meta.get('chartPreviousClose') or meta.get('previousClose')
        ct = meta.get('regularMarketTime')
    if not last or not prev:
        out['error'] = 'Yahoo NVDA 日線資料不足（<2 筆）'
        return out
    dt = _ts_to_dt(ct) if ct else None
    out.update({'prev': float(prev), 'last': float(last),
                'pct': (float(last) / float(prev) - 1) * 100,
                'date': dt.astimezone(TPE).strftime('%Y-%m-%d') if dt else None,
                'source': 'Yahoo Finance NVDA（輝達）'})
    return out


def score_nvda(data: Dict) -> Tuple[int, str]:
    """NVDA 單日漲跌幅計分（[2026-11-20] 使用者指定規格）：
       漲 > 3% → 15 分；跌 > 3% → 5 分；±3% 之間（含無資料）→ 10 分
    """
    pct = (data or {}).get('pct')
    if pct is None:
        return SCORE_NEUTRAL, '無法取得 NVDA 資料（視為無最新數據）'
    if pct > NVDA_MOVEMENT_THRESHOLD_PCT:
        return SCORE_BULL, f'NVDA 漲 {pct:+.2f}%（漲逾 3%）'
    if pct < -NVDA_MOVEMENT_THRESHOLD_PCT:
        return SCORE_BEAR, f'NVDA 跌 {pct:+.2f}%（跌逾 3%）'
    return SCORE_NEUTRAL, f'NVDA 漲跌 {pct:+.2f}%（±3% 之間）'


# ── 7. 費半盤後交易（^SOX 盤後漲跌幅，2026-12-01 新增）────────────
def fetch_sox_afterhours() -> Dict:
    """費城半導體指數最新盤後交易價與漲跌幅

    Yahoo chart v8：^SOX 5 分 K＋includePrePost。
    08:00 台北時（＝美東 19:00，冬令）美股盤後交易（16:00~20:00 ET）進行中，
    以「盤後最後成交價 vs 當日常規收盤（16:00 前）」計算盤後漲跌幅。
    """
    out = {'symbol': SOX_INDEX_SYMBOL, 'label': '費半盤後交易', 'date': None,
           'post_price': None, 'reg_close': None, 'pct': None,
           'post_time': None, 'source': None, 'error': None}
    try:
        resp = requests.get(YAHOO_CHART_URL,
                            params={'range': '1d', 'interval': '5m',
                                    'includePrePost': 'true'},
                            headers={'User-Agent': _UA}, timeout=25)
        resp.raise_for_status()
        res = (resp.json().get('chart') or {}).get('result') or []
        d = res[0] if res else {}
    except Exception as e:
        out['error'] = f'Yahoo ^SOX chart {type(e).__name__}: {e}'
        return out

    meta = d.get('meta') or {}
    if not meta.get('hasPrePostMarketData', True):
        pass  # 欄位僅供參考，仍嘗試解析
    ts = d.get('timestamp') or []
    closes = (((d.get('indicators') or {}).get('quote') or [{}])[0].get('close')) or []
    off = float(meta.get('gmtoffset') or -18000)
    reg_close, post_price, post_ts = None, None, None
    for t, c in zip(ts, closes):
        if not c:
            continue
        et = _ts_to_dt(t)
        if et is None:
            continue
        hms = (et + timedelta(seconds=off)).strftime('%H:%M')
        if hms >= '16:00':
            if post_ts is None or t > post_ts:
                post_price, post_ts, post_time_hm = float(c), t, hms
        else:
            reg_close = float(c)
    if reg_close is None:
        # 常規收盤備援：meta.regularMarketPrice（即常規時段最後價）
        reg_close = meta.get('regularMarketPrice')
        reg_close = float(reg_close) if reg_close else None
    if reg_close is None or post_price is None:
        out['error'] = '無盤後資料（Yahoo 未回應盤後成交或常規收盤缺漏）'
        return out
    if post_price <= 0 or reg_close <= 0:
        out['error'] = '盤後價或常規收盤無效（≤0）'
        return out
    dt = _ts_to_dt(post_ts) if post_ts else None
    out.update({
        'post_price': post_price, 'reg_close': reg_close,
        'pct': (post_price / reg_close - 1) * 100,
        'date': dt.astimezone(TPE).strftime('%Y-%m-%d') if dt else None,
        'post_time': f"{post_time_hm} ET",
        'source': 'Yahoo Finance ^SOX 盤後交易（5 分 K）',
    })
    return out


def score_sox_afterhours(data: Dict) -> Tuple[int, str]:
    """費半盤後交易漲跌幅計分（[2026-12-02] 使用者指定規格）：
       漲 > 3% → +10 分；跌 > 3% → −10 分；其餘（含平盤、無資料）→ 0 分
    """
    pct = (data or {}).get('pct')
    if pct is None:
        return (SOX_POST_OTHER_SCORE,
                '無法取得費半盤後資料（歸為「其餘」，0 分）')
    if pct > SOX_POST_THRESHOLD_PCT:
        return SOX_POST_BULL_SCORE, (f'費半盤後漲 {pct:+.2f}%'
                                     f'（漲逾 {SOX_POST_THRESHOLD_PCT:g}%，+10 分）')
    if pct < -SOX_POST_THRESHOLD_PCT:
        return SOX_POST_BEAR_SCORE, (f'費半盤後跌 {pct:+.2f}%'
                                     f'（跌逾 {SOX_POST_THRESHOLD_PCT:g}%，−10 分）')
    return (SOX_POST_OTHER_SCORE,
            f'費半盤後漲跌 {pct:+.2f}%'
            f'（±{SOX_POST_THRESHOLD_PCT:g}% 之間，0 分）')



# ── 4. 國際油價（Brent 布蘭特，單日漲跌幅 ±3%）───────────────────
def _ts_to_dt(ts) -> Optional[datetime]:
    """Yahoo spark 時間戳（秒或毫秒）→ UTC datetime"""
    try:
        t = float(ts)
    except (TypeError, ValueError):
        return None
    if t > 1e11:                      # 毫秒
        t /= 1000.0
    try:
        return datetime.fromtimestamp(t, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def fetch_brent_oil() -> Dict:
    """Brent 布蘭特原油最新收盤與相對前一交易日漲跌幅（Yahoo BZ=F 日線）"""
    out = {'symbol': 'BZ=F', 'label': 'Brent 布蘭特', 'date': None,
           'last': None, 'prev': None, 'pct': None, 'source': None, 'error': None}
    try:
        d = _spark_response(['BZ=F'], '1mo').get('BZ=F') or {}
    except Exception as e:
        out['error'] = f'Yahoo BZ=F {type(e).__name__}: {e}'
        return out

    seq = [(t, c) for t, c in zip(d.get('timestamp') or [], d.get('closes') or []) if c]
    if len(seq) >= 2:
        _, prev = seq[-2]
        ct, last = seq[-1]
    else:
        # 備援：以 meta 的現價與前收計算
        meta = d.get('meta') or {}
        last = meta.get('regularMarketPrice')
        prev = meta.get('chartPreviousClose') or meta.get('previousClose')
        ct = meta.get('regularMarketTime')
    if not last or not prev:
        out['error'] = 'Yahoo BZ=F 日線資料不足（<2 筆）'
        return out
    dt = _ts_to_dt(ct) if ct else None
    out.update({'prev': float(prev), 'last': float(last),
                'pct': (float(last) / float(prev) - 1) * 100,
                'date': dt.astimezone(TPE).strftime('%Y-%m-%d') if dt else None,
                'source': 'Yahoo Finance BZ=F（Brent 布蘭特原油期貨）'})
    return out


def score_brent_oil(data: Dict) -> Tuple[int, str]:
    """Brent 布蘭特油價單日漲跌幅：
       漲逾 3% → 5 分（超出預期，通膨壓力，偏空）
       跌逾 3% → 15 分（低於預期，偏多）；其他（含未達 ±3%）→ 10 分
    """
    pct = (data or {}).get('pct')
    if pct is None:
        return SCORE_NEUTRAL, '無法取得 Brent 布蘭特油價（視為無最新數據）'
    if pct > OIL_MOVEMENT_THRESHOLD_PCT:
        return SCORE_BEAR, f'Brent 布蘭特單日漲 {pct:+.2f}%（漲逾 3%，通膨壓力）'
    if pct < -OIL_MOVEMENT_THRESHOLD_PCT:
        return SCORE_BULL, f'Brent 布蘭特單日跌 {pct:+.2f}%（跌逾 3%）'
    return SCORE_NEUTRAL, f'Brent 布蘭特單日漲跌 {pct:+.2f}%（未達 ±3%）'


# ── WTI 油價現貨（僅顯示，不計分）─────────────────────────────────
def fetch_oil_spot() -> List[Dict]:
    try:
        quotes = _spark_response(['CL=F'], '5d')
    except Exception as e:
        logger.info('[sentiment] 油價現貨取得失敗：%s', e)
        return []
    labels = {'CL=F': 'WTI 西德州'}
    rows = []
    for sym, label in labels.items():
        d = quotes.get(sym) or {}
        closes = [c for c in (d.get('closes') or []) if c]
        meta = d.get('meta') or {}
        last = closes[-1] if closes else meta.get('regularMarketPrice')
        if not last:
            continue
        if len(closes) >= 2 and closes[-2]:
            pct = (closes[-1] / closes[-2] - 1) * 100
        else:
            pct = meta.get('regularMarketChangePercent')
        rows.append({'label': label, 'last': last, 'pct': pct})
    return rows


# ── 主流程 ──────────────────────────────────────────────────────────
def decide_direction(total: Optional[int]) -> Optional[str]:
    """依合計分數決定建議方向：> 75 → 做多；< 65 → 做空；65 ~ 75 → 觀望

    [2026-11-20] 項數 5→6 使中性合計 50→60，門檻同步 +10。
    [2026-12-01] 項數 6→7（費半盤後，中性值 5）使中性合計 60→65，門檻同步調整。
    """
    if total is None:
        return None
    if total > BULL_THRESHOLD:
        return '做多'
    if total < BEAR_THRESHOLD:
        return '做空'
    return '觀望'


def fetch_sentiment_index(run_time: Optional[datetime] = None) -> Dict:
    """計算自訂多空評分指標（七項，[2026-12-01] 新增費半盤後）"""
    run_time = run_time or now_tpe()
    idx = {'run_time': run_time.strftime('%Y-%m-%d %H:%M'),
           'date': run_time.strftime('%Y-%m-%d'),
           'items': [], 'total': None, 'direction': None,
           'error': None, 'debug': {}}

    # 1. 最新費半表現（[2026-12-02] 門檻 ±3%；2026-11-06 自美股前 20 大改為費半指數）
    sox = fetch_sox_index()
    s, why = score_sox_index(sox)
    idx['items'].append({'key': 'us', 'name': '最新費半表現', 'score': s, 'why': why,
                         'data': sox})

    # 2/3. CPI / 非農（實際 vs 市場預期）
    econ = fetch_econ_events()
    idx['debug']['econ_source'] = econ.get('source')
    idx['debug']['econ_error'] = econ.get('error')
    events = econ['events']
    for key, name, titles in (
            ('cpi', '最新美國 CPI', CPI_TITLES),
            ('nfp', '最新美國非農就業', NFP_TITLES)):
        ev = _pick_event(events, titles, SENTI_MAX_AGE_DAYS) if events else None
        s, why = _score_surprise(ev)
        idx['items'].append({'key': key, 'name': name, 'score': s, 'why': why, 'data': ev})

    # 4. 國際油價（Brent 布蘭特單日漲跌幅 ±3%）
    oil = fetch_brent_oil()
    s, why = score_brent_oil(oil)
    idx['items'].append({'key': 'oil', 'name': '最新國際油價（Brent 布蘭特）',
                         'score': s, 'why': why, 'data': oil})

    # 5. 前一日台股表現
    tw = fetch_prev_taiex()
    s, why = score_prev_taiex(tw)
    idx['items'].append({'key': 'tw', 'name': '前一日台股表現', 'score': s, 'why': why,
                         'data': tw})

    # 6. 最新 NVDA 收盤表現（[2026-11-20] 新增，單日漲跌幅 ±3%）
    nvda = fetch_nvda()
    s, why = score_nvda(nvda)
    idx['items'].append({'key': 'nvda', 'name': '最新 NVDA 收盤表現',
                         'score': s, 'why': why, 'data': nvda})

    # 7. 最新費半盤後交易（[2026-12-02] 漲 > 3% → +10 分／跌 > 3% → −10 分／其餘 0 分）
    sox_post = fetch_sox_afterhours()
    s, why = score_sox_afterhours(sox_post)
    idx['items'].append({'key': 'sox_post', 'name': '最新費半盤後交易',
                         'score': s, 'why': why, 'data': sox_post})

    idx['oil_spot'] = fetch_oil_spot()

    idx['total'] = sum(i['score'] for i in idx['items'])
    idx['direction'] = decide_direction(idx['total'])
    return idx


# ── 狀態檔（08:00 寫入 / 11:30 比對）──────────────────────────────
def _state_path(path: Optional[str] = None) -> str:
    if path:
        return path
    return STATE_FILE


def _persist_push(reason: str, path: Optional[str] = None) -> None:
    """[2026-10-22] 狀態檔背景備份到 GitHub（Render 重新部署不遺失月度統計）

    失敗一律靜默，不影響推播；本機未設 GITHUB_PAT 時自動略過。
    """
    try:
        import state_persist
        state_persist.push_async(_state_path(path), reason=reason)
    except Exception as e:                      # 絕不讓備份影響主流程
        logger.debug('[sentiment] 狀態持久化略過：%s', e)


def load_state(path: Optional[str] = None) -> Dict:
    try:
        with open(_state_path(path), 'r', encoding='utf-8') as f:
            st = json.load(f)
        if not isinstance(st, dict):
            return {'signals': {}, 'history': []}
        st.setdefault('signals', {})
        st.setdefault('history', [])
        return st
    except Exception:
        return {'signals': {}, 'history': []}


def save_state(state: Dict, path: Optional[str] = None) -> None:
    try:
        st = dict(state)
        st['history'] = list(st.get('history', []))[-HISTORY_MAX:]
        # signals 僅保留最近 30 天，避免無限成長
        sigs = st.get('signals', {})
        if len(sigs) > 30:
            for k in sorted(sigs.keys())[:-30]:
                sigs.pop(k, None)
        with open(_state_path(path), 'w', encoding='utf-8', newline='') as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning('[sentiment] 狀態檔寫入失敗：%s', e)


def save_signal(idx: Dict, path: Optional[str] = None,
                force: bool = False) -> None:
    """08:00 記錄當日評分與建議方向。

    [2026-10-20] 同日已有紀錄時預設不覆寫——避免補發/重跑/測試把
    11:30 命中比對所依據的原始 08:00 訊號蓋掉（需覆寫請傳 force=True）。
    """
    if not idx or idx.get('total') is None:
        return
    st = load_state(path)
    existing = (st.get('signals') or {}).get(idx['date'])
    if existing and existing.get('total') is not None and not force:
        logger.info('[sentiment] %s 已有評分紀錄（%s 分），保留原紀錄不覆寫',
                    idx['date'], existing.get('total'))
        return
    st['signals'][idx['date']] = {
        'date': idx['date'], 'run_time': idx.get('run_time'),
        'total': idx['total'], 'direction': idx['direction'],
        'items': [{'key': i['key'], 'name': i['name'], 'score': i['score'], 'why': i['why']}
                  for i in idx['items']],
    }
    save_state(st, path)
    _persist_push('08:00 signal', path)


def get_signal(date_str: str, path: Optional[str] = None) -> Optional[Dict]:
    return (load_state(path).get('signals') or {}).get(date_str)


def evaluate_signal(date_str: str, ref: float, last: float,
                    path: Optional[str] = None,
                    sim: Optional[Dict] = None) -> Optional[Dict]:
    """依 08:00 建議方向計算當日命中結果（不寫檔）

    命中定義：建議做多且台指期上漲，或建議做空且台指期下跌；
    觀望不列入命中率。

    [2026-10-22] 模擬損益改為使用者指定規格（由 stock_monitor 傳入 sim）：
      多單 5 口、停損 20 點；空單 2 口、停損 50 點；單向最大虧損 5,000 元
      （小台每點 50 元）。sim 為 stock_monitor._simulate_fut_pnl() 的結果。
      未傳 sim 時沿用舊制（昨結算基準、小台×5＋微台×5）。
    """
    sig = get_signal(date_str, path)
    if not sig:
        return None
    direction = sig.get('direction')
    diff = last - ref
    hit = None
    if direction == '做多':
        hit = diff > 0
    elif direction == '做空':
        hit = diff < 0
    pnl = None
    sim_side = None
    if hit is not None:
        if sim:
            sim_side = sim.get('long' if direction == '做多' else 'short') or {}
            pnl = sim_side.get('pnl')
        else:
            pnl = diff * 50 * 5 + diff * 10 * 5   # 舊制：小台每點 50 元、微台每點 10 元，各 5 口
            if direction == '做空':
                pnl = -pnl
    rec = {'date': date_str, 'total': sig.get('total'), 'direction': direction,
           'ref': ref, 'last': last, 'diff': diff, 'hit': hit, 'pnl': pnl}
    if sim:
        rec.update({
            'entry': sim.get('entry'), 'entry_time': sim.get('entry_time'),
            'hi': sim.get('hi'), 'lo': sim.get('lo'),
            'stop': (sim_side or {}).get('stop'),
            'stop_pts': (sim_side or {}).get('stop_pts'),
            'qty': (sim_side or {}).get('qty'),
            'stopped': (sim_side or {}).get('stopped'),
            'sim_mode': 'stop_loss',
        })
    return rec


def record_hit(date_str: str, ref: float, last: float,
               path: Optional[str] = None,
               sim: Optional[Dict] = None,
               quote_meta: Optional[Dict] = None) -> Optional[Dict]:
    """11:30 比對並寫入命中歷史（同一日僅記錄第一次，回傳本次計算結果）

    [2026-12-31] quote_meta 記錄當次比對的報價來源（taifex/cache/yahoo_twii）、
    是否為快照、快取時間與補比對時間。過去 history 只存數字，事後無法判斷
    某天究竟用即時價還是降級來源，查「比對是否失效」只能靠間接推論。
    """
    rec = evaluate_signal(date_str, ref, last, path, sim=sim)
    if rec is None:
        return None
    st = load_state(path)
    existing = next((h for h in st['history'] if h.get('date') == date_str), None)
    # [2026-12-24] 同日已有紀錄時回傳「既有紀錄」，避免 11:30 後的補比對
    # 用不同時點報價重算出與歷史不一致的命中結果。
    if existing:
        return existing
    rec = dict(rec)
    if quote_meta:
        rec.update({k: v for k, v in quote_meta.items() if v is not None})
    rec['recorded_at'] = now_tpe().strftime('%Y-%m-%d %H:%M')
    st['history'].append(rec)
    save_state(st, path)
    _persist_push('11:30 hit', path)
    return rec


def hit_pending(date_str: str, path: Optional[str] = None) -> bool:
    """[2026-12-24] 當日是否仍需要（補）命中比對。

    條件：有 08:00 訊號、且 history 尚無當日紀錄。供 11:30 之後的排程
    判斷是否補做比對，避免 11:30 取不到報價就永久漏掉一天統計。
    """
    st = load_state(path)
    if not (st.get('signals') or {}).get(date_str):
        return False
    return not any(h.get('date') == date_str for h in (st.get('history') or []))


def hit_stats(n: int = HIT_STATS_N, path: Optional[str] = None) -> Dict:
    """近期命中率（僅計入方向非中性者）"""
    hist = [h for h in (load_state(path).get('history') or []) if h.get('hit') is not None]
    hist = hist[-n:]
    hits = sum(1 for h in hist if h.get('hit'))
    total = len(hist)
    return {'hits': hits, 'total': total,
            'rate': (hits / total * 100) if total else None,
            'records': hist}


# ── Telegram 區塊（08:00）──────────────────────────────────────────
def format_section(idx: Dict) -> str:
    section = f"\n{'='*40}\n"
    section += "🧭 <b>自訂多空評分指標</b>（每日 08:00）\n"
    section += f"{'='*40}\n\n"
    if not idx or not idx.get('items'):
        section += "📭 目前無法計算評分\n"
        section += f"{'='*40}\n"
        return section

    section += f"🗓 資料截止：{idx.get('run_time', '—')}（台灣時間）\n\n"
    emoji = {'us': '1️⃣', 'cpi': '2️⃣', 'nfp': '3️⃣', 'oil': '4️⃣', 'tw': '5️⃣',
             'nvda': '6️⃣', 'sox_post': '7️⃣'}
    for it in idx['items']:
        key, data = it['key'], it.get('data') or {}
        section += f"{emoji.get(key, '▪️')} <b>{it['name']}</b>\n"
        if key == 'us':
            if data.get('pct') is not None:
                date_disp = data.get('date') or '最新交易日'
                close_txt = (f"　收盤 <b>{data['last']:,.2f}</b>"
                             if data.get('last') is not None else '')
                section += (f"   {date_disp} 漲跌幅 <b>{data['pct']:+.2f}%</b>"
                            f"{close_txt}\n")
                if data.get('source'):
                    section += f"   來源：{html.escape(str(data['source']))}\n"
            else:
                section += (f"   ⚠️ {html.escape(str(data.get('error') or '無費半資料'))[:120]}"
                            f"（視為 10 分）\n")
        elif key in ('cpi', 'nfp'):
            if data:
                pub = data['dt'].astimezone(TPE).strftime('%Y/%m/%d %H:%M')
                section += (f"   公布：{pub}（台灣時間）· 實際 "
                            f"<b>{_fmt_num(data.get('actual'))}</b> vs 預期 "
                            f"{_fmt_num(data.get('forecast'))}"
                            f"（前值 {_fmt_num(data.get('previous'))}）\n")
                if data.get('source'):
                    section += f"   來源：{html.escape(str(data['source']))}\n"
            else:
                section += "   📭 無最新數據（視為 10 分）\n"
        elif key == 'oil':
            if data.get('pct') is not None:
                date_disp = data.get('date') or '最新交易日'
                section += (f"   {date_disp} 收盤 <b>{data['last']:,.2f}</b> 美元"
                            f"（{data['pct']:+.2f}%；前一日 {data['prev']:,.2f}）\n")
                if data.get('source'):
                    section += f"   來源：{html.escape(str(data['source']))}\n"
            else:
                section += (f"   ⚠️ {html.escape(str(data.get('error') or '無油價資料'))[:120]}"
                            f"（視為 10 分）\n")
        elif key == 'tw':
            if data.get('change') is not None:
                date_disp = data.get('date') or '前一日'
                section += (f"   {date_disp} 加權指數 "
                            f"<b>{data['close']:,.2f}</b>（{data['change']:+,.2f} 點）\n")
            else:
                section += f"   ⚠️ {html.escape(str(data.get('error') or '無前一日資料'))[:120]}\n"
        elif key == 'nvda':
            if data.get('pct') is not None:
                date_disp = data.get('date') or '最新交易日'
                section += (f"   {date_disp} 收盤 <b>{data['last']:,.2f}</b> 美元"
                            f"（{data['pct']:+.2f}%；前一日 {data['prev']:,.2f}）\n")
                if data.get('source'):
                    section += f"   來源：{html.escape(str(data['source']))}\n"
            else:
                section += (f"   ⚠️ {html.escape(str(data.get('error') or '無 NVDA 資料'))[:120]}"
                            f"（視為 10 分）\n")
        elif key == 'sox_post':
            if data.get('pct') is not None:
                date_disp = data.get('date') or '最新交易日'
                pt = data.get('post_time') or ''
                section += (f"   {date_disp} 盤後 <b>{data['post_price']:,.2f}</b>"
                            f"（{pt}；漲跌幅 <b>{data['pct']:+.2f}%</b>，"
                            f"常規收盤 {data['reg_close']:,.2f}）\n")
                if data.get('source'):
                    section += f"   來源：{html.escape(str(data['source']))}\n"
            else:
                section += (f"   ⚠️ {html.escape(str(data.get('error') or '無費半盤後資料'))[:120]}"
                            f"（視為 0 分）\n")
        section += f"   → 判定：{html.escape(it['why'])} → <b>{_score_label(it['score'])}</b>\n\n"

    spot = idx.get('oil_spot') or []
    if spot:
        txt = ' · '.join(
            f"{r['label']} {r['last']:,.2f}"
            + (f"（{r['pct']:+.2f}%）" if r.get('pct') is not None else '')
            for r in spot)
        section += f"🛢 WTI 西德州原油參考（不計分）：{html.escape(txt)}\n\n"

    icon = {'做多': '🔴', '做空': '🟢', '觀望': '⚪', '中性觀望': '⚪'}
    section += "────────────\n"
    section += (f"📊 合計：<b>{idx['total']} 分</b>"
                f"（基準 {BASE_TOTAL} 分／滿分 {TOTAL_MAX} 分）\n")
    section += (f"🎯 建議：<b>{idx['direction']}</b> "
                f"{icon.get(idx['direction'], '')}"
                f"（&gt;{BULL_THRESHOLD} 做多／&lt;{BEAR_THRESHOLD} 做空／其餘觀望）\n")

    st = hit_stats()
    if st['total']:
        section += f"📈 近 {st['total']} 次命中率：<b>{st['rate']:.0f}%</b>"
        section += f"（{st['hits']}/{st['total']}）\n"
    section += "🕦 11:30 台股推播將以台指期比對方向命中率\n"
    section += f"{'='*40}\n"
    section += ("📐 評分：費半指數漲跌 ±3%｜CPI｜非農｜Brent 布蘭特油價｜前一日台股｜NVDA 漲跌 ±3%｜"
                "費半盤後漲 &gt;3%→+10 分／跌 &gt;3%→−10 分／其餘 0 分（合計 20~100）\n")
    section += ("📋 來源: Yahoo Finance（^SOX / ^SOX 盤後 / NVDA / BZ=F） / "
                "TradingView 經濟行事曆 / 台灣證交所\n")
    section += "🔴 偏多 ／ 🟢 偏空（台股慣例）\n"
    return section


# ── 11:30 命中率比對區塊（由 stock_monitor 呼叫）──────────────────
def _hit_stats_lines() -> List[str]:
    """[2026-12-18] 即使當日無法比對，仍顯示既有近 10 次命中率。"""
    st = hit_stats()
    if not st['total']:
        return []
    return [f"　📈 近 {st['total']} 次命中率：<b>{st['rate']:.0f}%</b>"
            f"（{st['hits']}/{st['total']}）"]


def format_hitrate_section(taifex: Dict, run_time: Optional[datetime] = None,
                           sim: Optional[Dict] = None,
                           stale: bool = False, quote_time: str = '',
                           catchup_time: str = '',
                           proxy_final: bool = False) -> str:
    """以台指期（TXF）漲跌比對 08:00 建議方向

    Args:
        taifex: stock_monitor.get_taiex_quotes() 取得的 TXF 報價
                {symbol,name,last,diff,diff_rate,ref,volume,date,time}；
                [2026-12-24] 可能為 Yahoo ^TWII 替代報價（proxy=True）
        sim:    stock_monitor._simulate_fut_pnl() 的模擬結果（含停損規格）；
                [2026-10-22] 有傳入時，模擬損益改以 09:00 進場價與停損計算
        stale:  [2026-12-18] 台指期是否改用當日最近成功快照（非即時）
        quote_time: 快取時間（HH:MM），stale=True 時用於誠實標示比對基準
        catchup_time: [2026-12-24] 非空表示 11:30 當次未取得報價、於 HH:MM 補比對
        proxy_final:  [2026-12-24] 替代來源是否可寫入正式命中紀錄。False 時只顯示
                      方向參考、不鎖死統計，保留後續真實台指期報價補比對的機會
    """
    run_time = run_time or now_tpe()
    date_str = run_time.strftime('%Y-%m-%d')
    lines = ["", "🎯 <b>08:00 多空評分命中比對</b>"]
    sig = get_signal(date_str)
    if not sig:
        lines.append("　📭 今日無 08:00 評分紀錄（無法比對）")
        lines.extend(_hit_stats_lines())
        return "\n".join(lines) + "\n"

    if not taifex or taifex.get('last') is None:
        lines.append(f"　📊 08:00 評分 {sig.get('total')} 分 → 建議 {sig.get('direction')}")
        lines.append("　📡 比對來源：期交所 TAIFEX／當日快取／替代來源皆無有效報價")
        lines.append("　⚠️ 無法取得台指期報價，暫不比對（不列入今日命中率）")
        lines.extend(_hit_stats_lines())
        return "\n".join(lines) + "\n"

    proxy = bool(taifex.get('proxy'))
    ref = taifex.get('ref') or 0
    last = taifex.get('last')
    if ref <= 0:
        ref = last - (taifex.get('diff') or 0)
    # 替代來源無期貨報價 → 傳入空 side 讓 evaluate_signal 不計算模擬損益，
    # 避免把加權指數點數誤當成期貨點數換算金額。
    sim_for_hit = {"entry": None, "long": {}, "short": {}} if proxy else sim
    # [2026-12-31] 記錄當次比對來源，並在推播中明確標示，避免與
    # 「證交所 MIS 即時來源失效」（個股／ETF 排行）的警示混淆。
    src = taifex.get('source') or '加權指數替代來源'
    quote_meta = {
        'quote_source': 'yahoo_twii' if proxy else ('cache' if stale else 'taifex'),
        'quote_stale': bool(stale),
        'quote_time': quote_time or '',
        'catchup_time': catchup_time or '',
    }
    if proxy and not proxy_final:
        rec = evaluate_signal(date_str, ref, last, sim=sim_for_hit)
    else:
        rec = record_hit(date_str, ref, last, sim=sim_for_hit, quote_meta=quote_meta)
    direction = sig.get('direction')
    if stale:
        stamp = f"{quote_time or '今日'} 快照"
    elif catchup_time:
        stamp = f"{catchup_time} 補比對"
    else:
        stamp = "11:30"
    if proxy:
        source_line = f"{src}（加權指數替代，非台指期）"
    elif stale:
        source_line = f"期交所 TAIFEX 當日 {quote_time or '今日'} 快照"
    elif catchup_time:
        source_line = f"期交所 TAIFEX 即時（{catchup_time} 補比對）"
    else:
        source_line = "期交所 TAIFEX MIS 即時（11:30）"
    lines.append(f"　📊 08:00 評分 <b>{sig.get('total')} 分</b> → 建議 <b>{direction}</b>")
    lines.append(f"　📡 比對來源：{source_line}")
    if catchup_time:
        lines.append(f"　🕐 11:30 未取得報價，本則於 {catchup_time} <b>補比對</b>（非 11:30 時點）")
    if stale:
        lines.append(f"　⚠️ 期交所即時來源失效，本則以 {stamp}比對（非 11:30 即時價）")
    if proxy:
        lines.append(f"　⚠️ 期交所無有效報價，本則以 {src} 判定方向；"
                     "現貨指數非台指期，僅供命中統計、不計模擬損益")
        if not proxy_final:
            lines.append("　📌 替代來源僅供參考，暫不列入命中率；後續排程取得台指期報價將補比對")
    lines.append(f"　基準：昨結算 {ref:,.0f} → {stamp} <b>{last:,.0f}</b>"
                 f"（{last - ref:+,.0f} 點）")
    if rec and rec.get('hit') is True:
        lines.append("　✅ <b>命中</b>（方向一致）")
    elif rec and rec.get('hit') is False:
        lines.append("　❌ <b>未命中</b>（方向相反）")
    else:
        lines.append(f"　⚪ 觀望（{BEAR_THRESHOLD} ~ {BULL_THRESHOLD} 分），不列入命中率")
    if rec and rec.get('pnl') is not None:
        pnl = rec['pnl']
        side = (sim or {}).get('long' if direction == '做多' else 'short') or {}
        if side:
            spec = (f"{rec.get('entry_time') or '09:00'} 進場 小台×{side.get('qty')}、"
                    f"停損 {side.get('stop_pts')} 點")
        else:
            spec = "無進場基準，舊制小台×5＋微台×5"
        if rec.get('stopped'):
            lines.append(f"　⛔ <b>已觸及停損</b>（{spec}，停損價 {rec.get('stop'):,.0f}）")
        lines.append(f"　💰 依建議方向模擬損益（{spec}）："
                     f"<b>{'+' if pnl >= 0 else '−'}{abs(pnl):,.0f} 元</b>")
    elif rec and rec.get('hit') is None:
        lines.append("　💰 觀望不下單（模擬損益 0 元）")
    lines.extend(_hit_stats_lines())
    return "\n".join(lines) + "\n"


# ── CLI（除錯用）──────────────────────────────────────────────────
def _cli():
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s [%(levelname)s] %(message)s')
    import re as _re
    idx = fetch_sentiment_index()
    txt = _re.sub(r'<[^>]+>', '', format_section(idx))
    print(txt)
    print('─' * 50)
    print(json.dumps(idx['debug'], ensure_ascii=False, indent=2))
    print('總分 =', idx['total'], '/ 建議 =', idx['direction'])


if __name__ == '__main__':
    _cli()

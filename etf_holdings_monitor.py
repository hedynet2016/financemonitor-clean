#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""etf_holdings_monitor.py — 台股／美股規模前三大 ETF 換股與前十大持股異動

[2026-12-29] 每日 07:00 早鳥推播新增區塊。

追蹤對象：
  台股：Yahoo 奇摩股市「ETF 資產規模排名」前三大（每日更新，動態取前 3）
  美股：依資產規模（AUM）前三大 S&P 500 ETF — SPY / VOO / IVV

資料來源（皆免 key、可於 Render 環境使用）：
  台股規模  https://tw.stock.yahoo.com/tw-etf/total-assets   （內嵌 JSON list.totalAssets）
  台股持股  https://tw.stock.yahoo.com/quote/{symbol}/holding （前十大持股＋資料時間）
  美股持股  https://stockanalysis.com/etf/{symbol}/holdings/  （前 25 大持股，含權重）

比對方式：以「每日快照 vs 上次快照」判定異動
  - 換股：成分股新進／退出（美股以前 25 大、台股以前十大持股清單為範圍）
  - 前十大持股異動：權重變動達 WEIGHT_CHANGE_MIN 百分點以上者
  台股前十大持股為投信定期揭露資料（資料時間多為月更），美股持股每日更新；
  資料未更新時如實顯示「本次無異動」，不重複推播同一次調整。

狀態檔 etf_holdings_state.json 透過 state_persist 同步到 GitHub，
避免 Render 重新部署後快照歸零；僅在 fund 內容真正變動時才更新，
因此補發／重跑不會把當次異動洗掉。
"""
import html
import json
import logging
import re
import time
from datetime import datetime
from typing import Dict, List, Optional

import pytz
import requests

logger = logging.getLogger(__name__)

# ── 設定 ──────────────────────────────────────────────────────────────
US_TOP_ETFS = [
    {"symbol": "SPY", "name": "State Street SPDR S&P 500 ETF"},
    {"symbol": "VOO", "name": "Vanguard S&P 500 ETF"},
    {"symbol": "IVV", "name": "iShares Core S&P 500 ETF"},
]
# 台股規模排名失效時的備援（2026-12-29 實測：0050 / 0056 / 00878）
TW_TOP_ETF_FALLBACK = [
    {"symbol": "0050.TW", "name": "元大台灣50", "assets": ""},
    {"symbol": "0056.TW", "name": "元大高股息", "assets": ""},
    {"symbol": "00878.TW", "name": "國泰永續高股息", "assets": ""},
]

TW_ETF_RANK_URL = "https://tw.stock.yahoo.com/tw-etf/total-assets"
TW_HOLDING_URL = "https://tw.stock.yahoo.com/quote/{symbol}/holding"
US_HOLDINGS_URL = "https://stockanalysis.com/etf/{symbol}/holdings/"

TW_TOP_N = 3
TOP_HOLDINGS_N = 10          # 使用者指定「投資佔比前十名」
US_SNAPSHOT_N = 25           # stockanalysis 每頁 25 檔，換股比對範圍
WEIGHT_CHANGE_MIN = 0.05     # 權重異動門檻（百分點）
REQUEST_TIMEOUT = 20
REQUEST_RETRY = 2
STATE_FILE = "etf_holdings_state.json"
SOURCE_LABEL = "Yahoo 奇摩股市（台股資產規模／前十大持股）・StockAnalysis（美股持倉）"

_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/json,text/csv,*/*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}
# 台股「持股分析」頁最前面是資產配置（股票／債券／現金／其他），須排除
_TW_ASSET_CLASSES = {"股票", "債券", "現金", "其他"}


def _get(url: str) -> Optional[str]:
    """帶簡易重試的 GET；失敗回 None（單一來源不影響其它 ETF）。"""
    for attempt in range(REQUEST_RETRY):
        try:
            s = requests.Session()
            s.headers.update(_HEADERS)
            r = s.get(url, timeout=REQUEST_TIMEOUT)
            if r.status_code == 200 and r.text:
                return r.text
            logger.warning("[ETF] HTTP %d %s", r.status_code, url)
        except Exception as e:
            logger.warning("[ETF] 取得失敗 %s：%s", url, e)
        if attempt < REQUEST_RETRY - 1:
            time.sleep(1.5)
    return None


def _today() -> str:
    return datetime.now(pytz.timezone('Asia/Taipei')).strftime('%Y-%m-%d')


# ── 台股：規模前三大 ──────────────────────────────────────────────────
def fetch_tw_top_etfs() -> List[Dict]:
    """從 Yahoo 奇摩 ETF 資產規模排名頁取前三大（失敗用固定備援）。"""
    text = _get(TW_ETF_RANK_URL)
    if not text:
        logger.warning("[ETF] 台股資產規模排名失效，改用備援前三名")
        return [dict(x) for x in TW_TOP_ETF_FALLBACK]
    try:
        i = text.find('"list":[{"symbol"')
        if i < 0:
            raise ValueError("找不到內嵌 list")
        seg = text[i + 8:i + 30000]
        items = re.findall(
            r'\{"symbol":"([^"]+)","symbolName":"([^"]+)".*?"totalAssets":"([^"]+)"',
            seg)
        out = []
        for sym, name, assets in items[:TW_TOP_N * 2]:
            if not sym.endswith('.TW') or any(x['symbol'] == sym for x in out):
                continue
            out.append({"symbol": sym, "name": name, "assets": assets})
            if len(out) >= TW_TOP_N:
                break
        if len(out) >= TW_TOP_N:
            return out
        raise ValueError(f"排名資料不足（{len(out)} 筆）")
    except Exception as e:
        logger.warning("[ETF] 台股規模排名解析失敗（%s），改用備援前三名", e)
        return [dict(x) for x in TW_TOP_ETF_FALLBACK]


def fetch_tw_holdings(fund: Dict) -> Optional[Dict]:
    """解析 Yahoo 持股分析頁的前十大持股與資料時間。"""
    url = TW_HOLDING_URL.format(symbol=fund['symbol'])
    text = _get(url)
    if not text:
        return None
    pairs = re.findall(
        r'<div class="Fx\(n\) W\(28px\) H\(28px\)[^>]*>(\d+)\.</div>'
        r'([^<]+)</div><div class="Fx\(n\) Pstart\(16px\)">([\d.]+%)</div>',
        text)
    holdings = []
    for rank, name, w in pairs:
        name = html.unescape(name).strip()
        weight = float(w.rstrip('%'))
        if name in _TW_ASSET_CLASSES or weight <= 0:
            continue
        holdings.append({"symbol": name, "name": name, "weight": weight})
        if len(holdings) >= TOP_HOLDINGS_N:
            break
    if not holdings:
        logger.warning("[ETF] %s 前十大持股解析為空", fund['symbol'])
        return None
    m = re.search(r'datatime="(\d{4}/\d{2}/\d{2})"', text)
    return {
        "market": "TW",
        "symbol": fund['symbol'],
        "name": fund['name'],
        "assets": fund.get('assets', ''),
        "data_date": m.group(1) if m else '',
        "total_holdings": None,
        "holdings": holdings,
        "scope": f"前 {len(holdings)} 大持股",
        "source": "Yahoo 奇摩股市・持股分析",
    }


# ── 美股：AUM 前三大的持倉 ────────────────────────────────────────────
def fetch_us_holdings(fund: Dict) -> Optional[Dict]:
    """解析 stockanalysis.com ETF holdings 頁（每頁 25 檔，含權重）。"""
    url = US_HOLDINGS_URL.format(symbol=fund['symbol'].lower())
    text = _get(url)
    if not text:
        return None
    rows = []
    for seg in text.split('<tr ')[1:]:
        m = re.search(r'<a href="/stocks/[^"]*/">([A-Z0-9.\-]+)</a>', seg)
        n = re.search(r'<td class="slw svelte-[^"]*">([^<]+)</td>', seg)
        w = re.search(r'<td class="svelte-[^"]*">([\d.]+)%</td>', seg)
        if not (m and w):
            continue
        rows.append({
            "symbol": m.group(1),
            "name": html.unescape(n.group(1)) if n else m.group(1),
            "weight": float(w.group(1)),
        })
        if len(rows) >= US_SNAPSHOT_N:
            break
    if not rows:
        logger.warning("[ETF] %s 美股持倉解析為空", fund['symbol'])
        return None
    m = re.search(r'with a total of ([\d,]+) individual holdings', text)
    return {
        "market": "US",
        "symbol": fund['symbol'],
        "name": fund['name'],
        "assets": "",
        "data_date": _today(),
        "total_holdings": int(m.group(1).replace(',', '')) if m else None,
        "holdings": rows,
        "scope": f"比對範圍前 {len(rows)} 大持倉",
        "source": "StockAnalysis.com",
    }


# ── 快照比對 ──────────────────────────────────────────────────────────
def _fund_key(fund: Dict) -> str:
    return f"{fund['market']}:{fund['symbol']}"


def _signature(fund: Dict) -> Dict:
    """比對用的精簡指紋（資料時間＋成分股權重）。"""
    return {
        "data_date": fund.get('data_date') or '',
        "holdings": {h['symbol']: round(float(h['weight']), 2)
                     for h in fund.get('holdings') or []},
    }


def _diff_fund(prev: Optional[Dict], cur: Dict) -> Dict:
    """比較兩次快照，回傳換股（進／出）與前十大權重異動。

    prev 為狀態檔內的精簡指紋（holdings 為 symbol→weight dict）；
    cur 為本次抓取的 fund（holdings 為 list）。
    """
    if not prev:
        return {"first": True, "added": [], "removed": [], "weight_changes": []}
    p = prev.get('holdings') or {}
    c = {h['symbol']: h for h in cur.get('holdings') or []}
    prev_names = prev.get('names') or {}
    added = [{"symbol": k, "name": c[k].get('name', k), "weight": c[k]['weight']}
             for k in c if k not in p]
    removed = [{"symbol": k, "name": prev_names.get(k, k), "weight": p[k]}
               for k in p if k not in c]
    changes = []
    for k in c:
        if k in p and abs(c[k]['weight'] - p[k]) >= WEIGHT_CHANGE_MIN:
            delta = round(c[k]['weight'] - p[k], 2)
            changes.append({"symbol": k, "name": c[k].get('name', k),
                            "weight": c[k]['weight'], "delta": delta})
    changes.sort(key=lambda x: -abs(x['delta']))
    # 只呈現前十大持股範圍內的異動（避免美股 25 檔快照產生過多雜訊）；
    # 退出名單須包含「上次前十大」，否則被擠出榜外的個股永遠不會顯示。
    top_keys = ({h['symbol'] for h in (cur.get('holdings') or [])[:TOP_HOLDINGS_N]}
                | set(list(p.keys())[:TOP_HOLDINGS_N]))
    return {"first": False,
            "added": [x for x in added if x['symbol'] in top_keys],
            "removed": [x for x in removed if x['symbol'] in top_keys],
            "weight_changes": [x for x in changes if x['symbol'] in top_keys]}


def _load_state() -> Dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except Exception:
        return {}


def _save_state(state: Dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8", newline="") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        import state_persist
        state_persist.push_async(STATE_FILE, reason='07:00 etf holdings')
    except Exception as e:
        logger.warning("[ETF] 快照寫入失敗：%s", e)


def build_etf_report(write_state: bool = True) -> Dict:
    """抓取六檔 ETF、與上次快照比對，回傳可格式化／診斷的 report。

    write_state=False 供診斷端點使用：只比對不更新快照，避免白天打診斷
    就把當日異動洗掉（07:00 推播就看不到了）。
    """
    debug: Dict = {"tw_rank": [], "errors": []}
    funds: List[Dict] = []

    tw_top = fetch_tw_top_etfs()
    debug['tw_rank'] = [f"{x['symbol']} {x['name']}（{x.get('assets') or '—'}）"
                        for x in tw_top]
    for f in tw_top:
        try:
            got = fetch_tw_holdings(f)
            if got:
                funds.append(got)
            else:
                debug['errors'].append(f"TW:{f['symbol']} holdings empty")
        except Exception as e:
            logger.warning("[ETF] %s 台股持股失敗：%s", f['symbol'], e)
            debug['errors'].append(f"TW:{f['symbol']} {type(e).__name__}: {e}")
    for f in US_TOP_ETFS:
        try:
            got = fetch_us_holdings(f)
            if got:
                funds.append(got)
            else:
                debug['errors'].append(f"US:{f['symbol']} holdings empty")
        except Exception as e:
            logger.warning("[ETF] %s 美股持倉失敗：%s", f['symbol'], e)
            debug['errors'].append(f"US:{f['symbol']} {type(e).__name__}: {e}")

    state = _load_state()
    store = state.get('funds') or {}
    changed = False
    for fund in funds:
        key = _fund_key(fund)
        sig = _signature(fund)
        old = store.get(key)
        fund['diff'] = _diff_fund(old, fund)
        if old is None or {k: old.get(k) for k in ('data_date', 'holdings')} != sig:
            store[key] = {
                "data_date": sig['data_date'],
                "holdings": sig['holdings'],
                "names": {h['symbol']: h.get('name', h['symbol'])
                          for h in fund['holdings']},
                "updated_at": datetime.now(pytz.timezone('Asia/Taipei')).strftime('%Y-%m-%d %H:%M'),
            }
            changed = True
    if changed and write_state:
        _save_state({"funds": store})
    debug['state_funds'] = len(store)
    debug['state_changed'] = changed
    debug['state_updated'] = bool(changed and write_state)

    report = {
        "date": _today(),
        "generated_at": datetime.now(pytz.timezone('Asia/Taipei')).strftime('%Y-%m-%d %H:%M'),
        "funds": funds,
        "tw": [f for f in funds if f['market'] == 'TW'],
        "us": [f for f in funds if f['market'] == 'US'],
        "debug": debug,
    }
    logger.info("[ETF] 快照完成：%d 檔（台股 %d／美股 %d），狀態 %d 筆",
                len(funds), len(report['tw']), len(report['us']), len(store))
    return report


def has_etf_content(report: Optional[Dict]) -> bool:
    return bool(report and report.get('funds'))


# ── Telegram 區塊 ─────────────────────────────────────────────────────
def format_etf_holdings_section(report: Optional[Dict]) -> str:
    """07:00 早鳥推播區塊：規模前三大 ETF 換股＋前十大持股異動。"""
    if not has_etf_content(report):
        return ""
    lines = ["", "=" * 40,
             "🔄 <b>台股與美股規模前三大 ETF｜換股與前十大持股異動</b>",
             f"🗓 快照日期：{report.get('date')}（與上次揭露資料比對）",
             "=" * 40, ""]

    for label, emoji, group in (("台股 ETF（依資產規模排名前三大）", "🇹🇼", report.get('tw') or []),
                                ("美股 ETF（AUM 前三大）", "🇺🇸", report.get('us') or [])):
        if not group:
            continue
        lines.append(f"{emoji} <b>{label}</b>")
        for fund in group:
            code = html.escape(fund['symbol'].replace('.TW', ''))
            name = html.escape(fund['name'])
            extra = f"・規模 {html.escape(str(fund['assets']))} 百萬" if fund.get('assets') else ""
            lines.append(f"\n▸ <b>{code} {name}</b>{extra}")
            meta = []
            if fund.get('data_date'):
                meta.append(f"資料時間 {html.escape(str(fund['data_date']))}")
            if fund.get('total_holdings'):
                meta.append(f"共 {fund['total_holdings']} 檔成分股")
            if fund.get('scope'):
                meta.append(html.escape(fund['scope']))
            if meta:
                lines.append("　" + "｜".join(meta))
            diff = fund.get('diff') or {}
            changes = {x['symbol']: x['delta'] for x in diff.get('weight_changes') or []}
            added = {x['symbol'] for x in diff.get('added') or []}
            for i, h in enumerate(fund['holdings'][:TOP_HOLDINGS_N], 1):
                mark = ""
                if h['symbol'] in added:
                    mark = " 🆕"
                elif h['symbol'] in changes:
                    d = changes[h['symbol']]
                    mark = f" {'▲' if d > 0 else '▼'}{d:+.2f}"
                lines.append(f"　{i:2d}. {html.escape(h['name'])} "
                             f"<b>{h['weight']:.2f}%</b>{mark}")
            removed = diff.get('removed') or []
            if diff.get('first'):
                lines.append("　📌 首次建立快照，下次揭露更新起比對換股與權重異動")
            elif added or removed or changes:
                parts = []
                if added:
                    parts.append("🆕 新進 " + "、".join(html.escape(x['symbol'])
                                                   for x in diff['added']))
                if removed:
                    parts.append("⏏ 退出 " + "、".join(html.escape(x['symbol'])
                                                   for x in removed))
                if parts:
                    lines.append("　🔁 換股：" + "／".join(parts))
                if changes:
                    top = sorted(changes.items(), key=lambda kv: -abs(kv[1]))[:3]
                    lines.append("　📊 權重異動（百分點）：" + "、".join(
                        f"{html.escape(k)} {'+' if v > 0 else ''}{v:.2f}" for k, v in top))
            else:
                lines.append("　✅ 本次揭露無換股／前十大權重異動")
        lines.append("")
    lines.append(f"📋 來源：{html.escape(SOURCE_LABEL)}")
    lines.append("=" * 40)
    return "\n".join(lines) + "\n"


# ── CLI（除錯用） ────────────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s [%(levelname)s] %(message)s')
    r = build_etf_report()
    print(re.sub(r'<[^>]+>', '', format_etf_holdings_section(r)))
    print('─' * 50)
    print(json.dumps(r['debug'], ensure_ascii=False, indent=2))

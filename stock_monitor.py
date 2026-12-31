#!/usr/bin/env python3
"""
股票監控工具 - 每半小時交易量監控
Stock Monitor - Half-Hourly Volume Monitor (US + TW)
"""

# ── Patch yfinance cache directory ──
import os as _os
import tempfile as _tempfile
_YF_SAFE_CACHE = _os.path.join(_tempfile.gettempdir(), 'yfinance_sandbox')
_os.makedirs(_YF_SAFE_CACHE, exist_ok=True)
_os.environ['YF_CACHE_DIR'] = _YF_SAFE_CACHE

# Monkey-patch appdirs BEFORE yfinance is first imported
try:
    import appdirs as _ad
    _ad.user_cache_dir = lambda: _YF_SAFE_CACHE
except ImportError:
    pass

import yfinance as yf
import pandas as pd
import requests
import os
import re
from datetime import datetime, timedelta
import time
import json
import logging
from typing import List, Dict, Optional
import pytz
import urllib3
from notification_sender import NotificationSender

# Directly override yfinance cache class attributes (belt-and-suspenders)
import yfinance.cache as _yf_cache
_yf_cache._CookieDBManager._cache_dir = _YF_SAFE_CACHE

# Suppress yfinance ERROR logs (404 for delisted/renamed tickers is expected)
logging.getLogger('yfinance').setLevel(logging.WARNING)
_yf_cache._TzDBManager._cache_dir = _YF_SAFE_CACHE
_yf_cache._ISINDBManager._cache_dir = _YF_SAFE_CACHE

# 禁用SSL警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 配置日誌
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('stock_monitor.log', encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# ── 台指期監控設定（2026-09-23 新增）─────────────────────────────────
# 期交所 MIS API（免 key）：POST getQuoteList，取成交量最大的近月契約
TAIFEX_QUOTE_URL = "https://mis.taifex.com.tw/futures/api/getQuoteList"
TAIFEX_HOME_URL = "https://mis.taifex.com.tw/futures/"  # [2026-12-18] cookie 預熱，降低排程子程式被擋
TAIFEX_RETRY = 3                              # [2026-12-18] 每個商品最多嘗試次數
TAIFEX_RETRY_WAIT = (1, 3)                    # 第 2/3 次前等待秒數
# [2026-12-24] 實測 12/15、12/17、12/18、12/24 上午整段排程子程式取不到報價，
# 但同容器 Web 診斷（不同 process／新 session）可一次成功；改為整輪重建 session 重試。
TAIFEX_ROUND_RETRY = 2                        # 整輪重試次數（每輪一個全新 session）
TAIFEX_ROUND_WAIT = (2, 5)                    # 第 2 輪前等待秒數
TAIFEX_QUOTE_CACHE_FILE = "taiex_quote_cache.json"  # 當日最後成功報價（Render 重啟前有效）
TAIFEX_CACHE_MAX_MINUTES = 240               # [2026-12-24] 180 → 240，涵蓋 09:00~13:00 補比對窗口
# 最終備援：Yahoo 加權指數（不同主機、不需 cookie），只提供「方向」供命中比對，
# 絕不寫入期貨快取或 09:00 進場基準，且推播須明確標示為替代來源。
YAHOO_TWII_CHART_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/"
                        "%5ETWII?interval=1d&range=5d")
TAIFEX_PROXY_SOURCE = "Yahoo ^TWII 加權指數（替代）"
FUT_CIDS = ["TXF", "MXF", "TMF"]            # 大台／小台／微台
FUT_CONTRACT_SIZE = {"TXF": 200, "MXF": 50, "TMF": 10}  # 每點新台幣（期交所規格）
# [2026-10-22] 使用者指定模擬單規格：一律小台（每點 50 元）
#   多單：一日兩口，停損 30 點 → 2 × 30 × 50 = 3,000 元
#   空單：一日一口，停損 60 點 → 1 × 60 × 50 = 3,000 元
FUT_PNL_CID = "MXF"                          # 模擬單商品：小台
FUT_PNL_QTY = 2                              # 多單兩口
FUT_PNL_SHORT_QTY = 1                        # 空單一口（[2026-10-22] 使用者調整）
FUT_STOP_PTS_LONG = 30                       # 多單停損點數
FUT_STOP_PTS_SHORT = 60                      # 空單停損點數
FUT_MAX_LOSS_LONG = FUT_PNL_QTY * FUT_STOP_PTS_LONG * FUT_CONTRACT_SIZE[FUT_PNL_CID]      # 3,000 元
FUT_MAX_LOSS_SHORT = FUT_PNL_SHORT_QTY * FUT_STOP_PTS_SHORT * FUT_CONTRACT_SIZE[FUT_PNL_CID]  # 3,000 元
# 09:00 下單（進場價 = 當日 09:00 後第一次抓到的報價；多單與空單同進場價）
FUT_ENTRY_MINUTES = 9 * 60
# 損益試算顯示時段：09:30 ~ 11:30（以半小時 block 計：block = hour*2 + minute//30）
# block 19=09:30, 20=10:00, 21=10:30, 22=11:00, 23=11:30
FUT_PNL_BLOCKS = range(19, 24)
# [2026-10-16] 08:00 自訂多空評分指標的命中比對時點：11:30（block 23）
FUT_HIT_BLOCK = 23
# [2026-12-24] 11:30 取不到報價時的補比對窗口（台股交易至 13:30，最後排程為 13:00）
FUT_HIT_CATCHUP_LAST_BLOCK = 26
FUT_STATE_FILE = "taiex_state.json"

# ── 台股即時排行設定（範圍固定為 config 監控清單：7 檔個股＋7 檔 ETF）──
# 2026-10-15 修正：2026-10-14 曾改為 TWSE/TPEx 全市場股池（前一日量前 260+90），
# 經使用者要求收回範圍至監控清單；資料來源維持證交所 MIS 即時行情 API
# 批次查詢，量價即時、每半小時重排（解決舊版 Yahoo 資料不動態的問題）。
TW_MIS_BATCH = 80                         # MIS API 每批查詢檔數
TW_MIS_RETRY = 4                          # [2026-12-02] 每批最多嘗試次數（11/25 為 3 次）
TW_MIS_RETRY_WAIT = (5, 15, 30)           # [2026-12-02] 第 2/3/4 次嘗試前等待秒數
TW_MIS_COVERAGE = 0.5                     # [2026-11-25] msgArray 覆蓋率低於此值視為限流失效（重試）
TW_MIS_HOME_URL = "https://mis.twse.com.tw/stock/index.jsp"  # [2026-12-02] 先取 cookie 降低被擋機率
# ── [2026-11-25] 富果行情 API（免費基本方案）：MIS 被限流時的第二層即時來源 ──
FUGLE_QUOTE_URL = "https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/{code}"
FUGLE_TIMEOUT = 15                        # 單一請求逾時（秒）
FUGLE_INTERVAL = 0.3                      # 逐檔請求間隔（秒，免費方案上限 60 req/min）
FUGLE_RETRY_429 = 2                       # [2026-12-02] HTTP 429 時最多重試次數
FUGLE_RETRY_WAIT = 5                      # [2026-12-02] HTTP 429 退避秒數
TW_MIS_ACCEPT_COVERAGE = 0.9              # MIS 覆蓋率達 9 成才直接採用，否則試富果
TW_FUGLE_COVERAGE = 0.6                   # 富果覆蓋率達 6 成才作為 MIS 替代
TW_CACHE_MAX_MINUTES = 120                # [2026-12-02] 兩來源皆失效時，當日快取最長可沿用分鐘數
_TW_QUOTE_CACHE = {}                      # {'date', 'ts', 'quotes', 'source'} 同日成功快照
TW_VOL_TOP_N = 10                         # 成交量排行取前 N 名
TW_DROP_POOL = 50                         # 跌幅排行母體（成交量前 N 名）
TW_DROP_MIN = -3.0                        # 跌幅門檻（%）
TW_MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"


def _save_tw_quote_cache(quotes: List[Dict], source: str) -> None:
    """保存當日最近一次成功的即時快照（僅供兩來源皆失效時降級使用）。"""
    if not quotes:
        return
    now = datetime.now(pytz.timezone('Asia/Taipei'))
    _TW_QUOTE_CACHE.update({
        'date': now.strftime('%Y-%m-%d'),
        'ts': now.isoformat(),
        'source': source,
        'quotes': [dict(q) for q in quotes],
    })


def _load_tw_quote_cache(expected_count: int) -> List[Dict]:
    """讀取當日快取；逾時、跨日或覆蓋不足則不採用。"""
    if not _TW_QUOTE_CACHE:
        return []
    try:
        now = datetime.now(pytz.timezone('Asia/Taipei'))
        cached_at = datetime.fromisoformat(_TW_QUOTE_CACHE['ts'])
        if (_TW_QUOTE_CACHE.get('date') != now.strftime('%Y-%m-%d')
                or now - cached_at > timedelta(minutes=TW_CACHE_MAX_MINUTES)):
            return []
        quotes = _TW_QUOTE_CACHE.get('quotes') or []
        if len(quotes) < max(1, int(expected_count * TW_FUGLE_COVERAGE)):
            return []
        return [dict(q) for q in quotes]
    except Exception as e:
        logger.debug(f"TW quote cache load failed: {e}")
        return []


class StockMonitor:
    """股票監控類"""

    # 美股 ETF 廣泛監控池（動態依交易量排序取前 N 名）
    US_ETF_UNIVERSE = [
        # 大盤指數
        "SPY", "QQQ", "IWM", "DIA", "VTI", "VOO", "IVV",
        # 板塊 ETF
        "XLF", "XLK", "XLE", "XLV", "XLI", "XLU", "XLRE", "XLP", "XLB", "XLC", "XLY",
        # 槓桿/反向
        "SOXL", "TQQQ", "SQQQ", "SPXS", "SPXL", "UPRO", "SDS",
        # 波動率
        "UVXY", "VIXY",
        # 債券
        "TLT", "HYG", "LQD", "EMB", "AGG", "BND", "SHV", "IEF", "BIL",
        # 新興市場/國際
        "EEM", "EFA", "VEA", "VWO", "FXI", "KWEB", "ASHR", "INDA",
        "EWZ", "EWJ", "EWW", "RSX", "EWG", "EWQ", "EWU", "EEMS", "SCZ",
        # 半導體/科技
        "SMH", "XHB", "XSD", "FINX", "CLOU", "BOTZ", "ROBO", "AIQ",
        # 原物料/貴金屬/能源
        "XME", "XOP", "GDX", "GDXJ", "SLV", "USO", "UNG", "UCO",
        "DBC", "WEAT", "CORN", "SOYB",
        # ARK 系列
        "ARKK", "ARKG", "ARKW", "ARKF", "ARKQ",
        # 清潔能源
        "ICLN", "TAN", "PBW", "QCLN",
        # 生技/醫療
        "XBI", "IBB", "PJP",
        # 金融
        "FNCL", "KRE", "KBE", "IAI",
        # 航空/國防/運輸
        "JETS", "PPA", "ITA",
        # 主題
        "BITQ", "BETZ", "ESPO", "CIBR",
    ]

    # 台股中文名稱映射
    TW_STOCK_NAMES = {
        "2330.TW": "台積電",
        "2454.TW": "聯發科",
        "2308.TW": "台達電",
        "2891.TW": "中信金",
        "2882.TW": "國泰金",
        "2881.TW": "富邦金",
        "3293.TWO": "鈊象電子",
    }

    # 台股 ETF 中文名稱映射
    TW_ETF_NAMES = {
        "00403A.TW": "主動統一升級50",
        "00981A.TW": "主動統一台股增長",
        "0050.TW": "元大台灣50",
        "00830.TW": "國泰費城半導體",
        "00919.TW": "群益台灣精選高息",
        "00878.TW": "國泰永續高股息",
        "0056.TW": "元大高股息",
    }

    def _strip_tw_suffix(self, ticker: str) -> str:
        """移除台股代碼的 .TW 或 .TWO 後綴"""
        if ticker.endswith('.TWO'):
            return ticker[:-4]
        if ticker.endswith('.TW'):
            return ticker[:-3]
        return ticker

    def get_tw_etf_name(self, ticker: str) -> str:
        """取得台股 ETF 中文名稱"""
        return self.TW_ETF_NAMES.get(ticker, self._strip_tw_suffix(ticker))

    def __init__(self, config_file: str = 'config.json'):
        """初始化監控器"""
        self.config = self.load_config(config_file)
        self.notification_sender = NotificationSender(self.config)
        self.trading_hours = self.config.get('trading_hours', {})

        # 監控的股票列表
        tickers_config = self.config.get('tickers', {})
        self.us_tickers = tickers_config.get('us_stocks', [])
        self.us_etfs = tickers_config.get('us_etfs', [])
        self.tw_tickers = tickers_config.get('tw_stocks', [])
        self.tw_etfs = tickers_config.get('tw_etfs', [])
        self.all_tickers = self.us_tickers + self.us_etfs + self.tw_tickers + self.tw_etfs

        logger.info(f"StockMonitor initialized with {len(self.us_tickers)} US stocks and {len(self.tw_tickers)} TW stocks")

        # 台股數據來源追蹤（Yahoo Finance / TWSE OpenAPI）
        self._tw_data_source = "Yahoo Finance"

    def load_config(self, config_file: str) -> Dict:
        """加載配置文件"""
        try:
            with open(config_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            logger.warning(f"Config file {config_file} not found, using defaults")
            return {}
        except Exception as e:
            logger.error(f"Error loading config: {e}")
            return {}

    def get_tw_stock_name(self, ticker: str) -> str:
        """獲取台股中文名稱"""
        return self.TW_STOCK_NAMES.get(ticker, self._strip_tw_suffix(ticker))

    def is_trading_time(self, market: str = 'all') -> Dict[str, bool]:
        """檢查是否為交易時間"""
        result = {}
        
        if market in ['all', 'us']:
            us_config = self.trading_hours.get('us_market', {})
            if us_config.get('enabled', True):
                us_timezone = pytz.timezone(us_config.get('timezone', 'US/Eastern'))
                now = datetime.now(us_timezone)
                hour = now.hour
                minute = now.minute
                weekday = now.weekday()  # 0=Monday, 6=Sunday
                
                start_time = us_config.get('start_hour', 9) * 60 + us_config.get('start_minute', 30)
                end_time = us_config.get('end_hour', 16) * 60 + us_config.get('end_minute', 0)
                current_time = hour * 60 + minute
                
                is_weekday = weekday < 5 if us_config.get('weekdays_only', True) else True
                is_trading_hours = start_time <= current_time < end_time
                
                result['us'] = is_weekday and is_trading_hours
                logger.debug(f"US Market - Weekday: {is_weekday}, Time in range: {is_trading_hours}, Trading: {result['us']}")
        
        if market in ['all', 'tw']:
            tw_config = self.trading_hours.get('tw_market', {})
            if tw_config.get('enabled', True):
                tw_timezone = pytz.timezone(tw_config.get('timezone', 'Asia/Taipei'))
                now = datetime.now(tw_timezone)
                hour = now.hour
                minute = now.minute
                weekday = now.weekday()
                
                start_time = tw_config.get('start_hour', 9) * 60 + tw_config.get('start_minute', 0)
                end_time = tw_config.get('end_hour', 13) * 60 + tw_config.get('end_minute', 30)
                current_time = hour * 60 + minute
                
                is_weekday = weekday < 5 if tw_config.get('weekdays_only', True) else True
                is_trading_hours = start_time <= current_time < end_time
                
                result['tw'] = is_weekday and is_trading_hours
                logger.debug(f"TW Market - Weekday: {is_weekday}, Time in range: {is_trading_hours}, Trading: {result['tw']}")
        
        return result
    
    def get_tw_realtime_data(self) -> List[Dict]:
        """從 Yahoo Finance 獲取台股數據"""
        try:
            logger.info("Fetching TW stocks from Yahoo Finance...")

            # 從 config.json 讀取監控的台股個股清單
            tw_tickers = self.tw_tickers
            if not tw_tickers:
                logger.info("No TW stocks configured")
                return []

            logger.info(f"Fetching data for {len(tw_tickers)} TW stocks from Yahoo Finance...")
            tickers_obj = yf.Tickers(tw_tickers)

            stock_data = []
            for ticker in tw_tickers:
                try:
                    info = tickers_obj.tickers.get(ticker)
                    if not info:
                        continue
                    info = info.info

                    volume = info.get('regularMarketVolume', 0) or 0
                    price = info.get('regularMarketPrice', 0) or 0
                    previous_close = info.get('previousClose', 0) or 0
                    market_cap = info.get('marketCap', 0) or 0

                    if volume > 0:
                        change = price - previous_close if previous_close > 0 else 0
                        change_percent = (change / previous_close * 100) if previous_close > 0 else 0

                        # 获取中文名称
                        name = self.get_tw_stock_name(ticker)

                        stock_data.append({
                            'ticker': ticker,
                            'name': name,
                            'volume': volume,
                            'price': price,
                            'change': change,
                            'change_percent': change_percent,
                            'market_cap': market_cap,
                            'market': 'TW',
                            'timestamp': datetime.now(pytz.timezone('Asia/Taipei')).isoformat()
                        })
                        logger.debug(f"{ticker} ({name}): Volume={volume:,}, Price=NT${price:.2f}")
                    time.sleep(1)  # 降低 Yahoo Finance 限流風險
                except Exception as e:
                    logger.warning(f"Skip {ticker}: {e}")
                    time.sleep(1)
                    continue

            logger.info(f"Fetched {len(stock_data)} TW stocks from Yahoo Finance")

            # yfinance 限流或失敗時，自動切換到 TWSE OpenAPI
            if not stock_data and tw_tickers:
                logger.warning("Yahoo Finance returned no TW stock data (likely rate limited), falling back to TWSE OpenAPI...")
                self._tw_data_source = "TWSE OpenAPI"
                return self._fetch_tw_from_twse(tw_tickers)

            self._tw_data_source = "Yahoo Finance"
            return stock_data

        except Exception as e:
            logger.error(f"Error fetching TW stocks from Yahoo Finance: {e}")
            logger.warning("Trying TWSE OpenAPI as fallback...")
            self._tw_data_source = "TWSE OpenAPI"
            return self._fetch_tw_from_twse(self.tw_tickers)

    def get_tw_etf_data(self) -> List[Dict]:
        """從 Yahoo Finance 獲取台股 ETF 即時數據"""
        try:
            logger.info("Fetching TW ETFs data...")

            tw_etfs = self.tw_etfs
            if not tw_etfs:
                logger.info("No TW ETFs configured")
                return []

            logger.info(f"Fetching data for {len(tw_etfs)} TW ETFs...")
            tickers_obj = yf.Tickers(tw_etfs)

            etf_data = []
            for ticker in tw_etfs:
                try:
                    info = tickers_obj.tickers.get(ticker)
                    if not info:
                        continue
                    info = info.info

                    volume = info.get('regularMarketVolume', 0) or 0
                    price = info.get('regularMarketPrice', 0) or 0
                    previous_close = info.get('previousClose', 0) or 0
                    market_cap = info.get('marketCap', 0) or 0

                    if previous_close > 0:
                        change_percent = ((price - previous_close) / previous_close) * 100
                    else:
                        change_percent = 0

                    if volume > 0:
                        etf_data.append({
                            'ticker': ticker,
                            'name': self.get_tw_etf_name(ticker),
                            'volume': volume,
                            'price': price,
                            'change_percent': change_percent,
                            'market_cap': market_cap,
                            'market': 'TW',
                            'type': 'etf',
                            'timestamp': datetime.now(pytz.timezone('Asia/Taipei')).isoformat()
                        })
                        logger.debug(f"{ticker} (ETF): Volume={volume:,}, Price=NT${price:.2f}")
                    time.sleep(1)  # 降低 Yahoo Finance 限流風險
                except Exception as e:
                    logger.warning(f"Skip ETF {ticker}: {e}")
                    time.sleep(1)
                    continue

            logger.info(f"Fetched {len(etf_data)} TW ETFs from Yahoo Finance")

            # yfinance 限流或失敗時，自動切換到 TWSE OpenAPI
            if not etf_data and tw_etfs:
                logger.warning("Yahoo Finance returned no TW ETF data (likely rate limited), falling back to TWSE OpenAPI...")
                self._tw_data_source = "TWSE OpenAPI"
                return self._fetch_tw_from_twse(tw_etfs)

            self._tw_data_source = "Yahoo Finance"
            return etf_data

        except Exception as e:
            logger.error(f"Error fetching TW ETFs: {e}")
            logger.warning("Trying TWSE OpenAPI as fallback for TW ETFs...")
            self._tw_data_source = "TWSE OpenAPI"
            return self._fetch_tw_from_twse(self.tw_etfs)

    def _fetch_tw_from_twse(self, tickers: List[str]) -> List[Dict]:
        """從 TWSE/TPEx API 取得台股數據（yfinance 限流時的 fallback）

        上市(.TW) → TWSE STOCK_DAY API（最近交易日收盤數據）
        上櫃(.TWO) → TPEx 日收盤行情 API
        回傳格式與 yfinance 相同，volume 單位為股
        """
        try:
            logger.info(f"TWSE Fallback: fetching {len(tickers)} TW tickers...")
            taipei_tz = pytz.timezone('Asia/Taipei')
            ts = datetime.now(taipei_tz).isoformat()
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "application/json",
            }

            now = datetime.now(taipei_tz)
            date_yyyymmdd = now.strftime('%Y%m%d')
            roc_date = f"{now.year - 1911}/{now.month:02d}/{now.day:02d}"

            # 先取得所有上櫃(OTC)股票資料（一次性，供 .TWO 股票查詢）
            tpex_rows = None
            otc_tickers = [t for t in tickers if t.endswith('.TWO')]
            if otc_tickers:
                tpex_rows = self._fetch_tpex_daily(roc_date, headers)

            stock_data = []
            for ticker in tickers:
                try:
                    code = self._strip_tw_suffix(ticker)

                    if ticker.endswith('.TWO'):
                        # 上櫃：從 TPEx 資料中查找
                        if not tpex_rows:
                            logger.warning(f"TWSE: no TPEx data for {ticker}")
                            continue
                        row = None
                        for r in tpex_rows:
                            if r[0].strip() == code:
                                row = r
                                break
                        if not row:
                            logger.warning(f"TWSE: {ticker} not found in TPEx data")
                            continue
                        # TPEx fields: 代號, 名稱, 收盤, 漲跌, 開盤, 最高, 最低, 均價, 成交股數, 成交金額
                        name = row[1].strip()
                        price = float(row[2].replace(',', '').strip())
                        change_str = row[3].replace(',', '').strip()
                        change = float(change_str) if change_str else 0.0
                        vol_str = row[8].replace(',', '').strip()
                        volume = int(vol_str) if vol_str else 0
                    else:
                        # 上市：使用 TWSE STOCK_DAY API
                        url = f"https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&stockNo={code}&date={date_yyyymmdd}"
                        resp = requests.get(url, headers=headers, timeout=10)
                        resp.raise_for_status()
                        data = resp.json()
                        if data.get("stat") != "OK" or not data.get("data"):
                            logger.warning(f"TWSE: no STOCK_DAY data for {ticker}")
                            time.sleep(0.3)
                            continue
                        # 取最後一筆（最近交易日）
                        record = data["data"][-1]
                        # Fields: 日期, 成交股數, 成交金額, 開盤價, 最高價, 最低價, 收盤價, 漲跌價差, 成交筆數, 註記
                        vol_str = record[1].replace(',', '').strip()
                        volume = int(vol_str) if vol_str else 0
                        price = float(record[6].replace(',', '').strip())
                        change_str = record[7].replace(',', '').strip()
                        change = float(change_str) if change_str else 0.0
                        name = self.get_tw_stock_name(ticker) if ticker in self.TW_STOCK_NAMES else self.get_tw_etf_name(ticker)

                    if volume > 0 and price > 0:
                        previous_close = price - change if change != 0 else price
                        change_percent = (change / previous_close * 100) if previous_close > 0 else 0

                        stock_data.append({
                            'ticker': ticker,
                            'name': name,
                            'volume': volume,
                            'price': price,
                            'change': change,
                            'change_percent': change_percent,
                            'market_cap': 0,
                            'market': 'TW',
                            'timestamp': ts,
                        })
                        logger.info(f"TWSE: {ticker} ({name}) vol={volume:,} price={price:.2f} change={change_percent:+.2f}%")

                    time.sleep(0.3)

                except Exception as e:
                    logger.warning(f"TWSE: skip {ticker}: {e}")
                    time.sleep(0.3)
                    continue

            logger.info(f"TWSE Fallback: fetched {len(stock_data)}/{len(tickers)} tickers")
            return stock_data

        except Exception as e:
            logger.error(f"TWSE API error: {e}")
            return []

    def _fetch_tpex_daily(self, roc_date: str, headers: dict) -> list:
        """取得 TPEx 上櫃股票日收盤行情（一次性取得全部，再由呼叫端篩選）"""
        try:
            url = f"https://www.tpex.org.tw/web/stock/aftertrading/daily_close_quotes/stk_quote_result.php?l=zh-tw&d={roc_date}"
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            if data.get("stat") != "ok":
                logger.warning(f"TPEx: stat={data.get('stat')}")
                return []
            tables = data.get("tables", [])
            if not tables:
                return []
            rows = tables[0].get("data", [])
            logger.info(f"TPEx: fetched {len(rows)} OTC stocks for {roc_date}")
            return rows
        except Exception as e:
            logger.error(f"TPEx API error: {e}")
            return []

    # ── 台股即時排行（範圍固定為監控清單 7 檔個股＋7 檔 ETF）────────────
    # 2026-10-15 修正：範圍收回為 config 監控清單（原全市場股池已移除），
    # 資料來源維持證交所 MIS 即時行情 API 批次查詢。

    TW_ETF_CODE_RE = re.compile(r'^00\d{2,4}[A-Z]?$')

    @classmethod
    def _is_tw_etf_code(cls, code: str) -> bool:
        """台股 ETF/ETN 代碼：00 開頭 4~6 碼（0050、00878、00631L、00981A）"""
        return bool(cls.TW_ETF_CODE_RE.match(str(code or '').strip().upper()))

    def _load_tw_universe(self) -> List[Dict]:
        """即時查詢標的：固定為 config 監控清單（個股＋ETF）。"""
        items, seen = [], set()
        for t in (self.tw_tickers + self.tw_etfs):
            code = self._strip_tw_suffix(t)
            if not code or code in seen:
                continue
            seen.add(code)
            is_otc = t.endswith('.TWO')
            nm = (self.get_tw_stock_name(t) if t in self.TW_STOCK_NAMES
                  else self.get_tw_etf_name(t))
            items.append({'code': code, 'name': nm,
                          'ex': 'otc' if is_otc else 'tse'})
        logger.info(f"TW watchlist universe: {len(items)} securities")
        return items

    def _fetch_tw_mis_quotes(self, items: List[Dict]) -> List[Dict]:
        """以證交所 MIS 即時行情 API 批次查詢股池，回傳即時量價清單。"""
        if not items:
            return []
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": TW_MIS_HOME_URL,
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }
        # [2026-12-02] MIS 對無 cookie 的雲端 IP 間歇回空；先建立 session 讀首頁取 cookie。
        sess = requests.Session()
        sess.headers.update(headers)
        try:
            sess.get(TW_MIS_HOME_URL, timeout=10)
        except Exception as e:
            logger.debug(f"MIS home page warm-up failed (continue anyway): {e}")
        taipei_tz = pytz.timezone('Asia/Taipei')
        now = datetime.now(taipei_tz)
        ts = now.isoformat()
        ex_map = {it['code']: it['ex'] for it in items}
        if not hasattr(self, '_tw_mis_diag'):
            self._tw_mis_diag = []
        diag = self._tw_mis_diag
        diag.clear()
        diag.append(f"session_warmup cookies={len(sess.cookies)}")

        quotes, failed_batches = [], 0
        for i in range(0, len(items), TW_MIS_BATCH):
            batch = items[i:i + TW_MIS_BATCH]
            ex_ch = "|".join(f"{it['ex']}_{it['code']}.tw" for it in batch)
            arr, rtcode = None, None
            # [2026-11-25] 每批重試：TWSE MIS 對雲端 IP 有間歇性限流，
            # 2026-11-24 實測 09:01 尚回 5/14 筆、09:30 起整天回空，
            # 故空回應或覆蓋率過低時以退避重試，全部失敗才走備援。
            for attempt in range(TW_MIS_RETRY):
                try:
                    resp = sess.get(TW_MIS_URL, params={
                        "ex_ch": ex_ch, "json": "1", "delay": "0",
                        "_": int(time.time() * 1000),
                    }, timeout=20)
                    resp.raise_for_status()
                    j = resp.json()
                    rtcode = str(j.get('rtcode') or '')
                    arr = j.get("msgArray") or []
                except Exception as e:
                    arr = None
                    logger.warning(f"MIS batch {i // TW_MIS_BATCH + 1} "
                                   f"attempt {attempt + 1} failed: {e}")
                    diag.append(f"batch{i // TW_MIS_BATCH + 1}#{attempt + 1} error={e}")
                if arr:
                    diag.append(f"batch{i // TW_MIS_BATCH + 1}#{attempt + 1} "
                                f"rtcode={rtcode} rows={len(arr)}")
                    if len(arr) >= max(1, int(len(batch) * TW_MIS_COVERAGE)):
                        break   # 覆蓋率合格，採用
                    logger.warning(f"MIS batch {i // TW_MIS_BATCH + 1} partial "
                                   f"coverage {len(arr)}/{len(batch)} "
                                   f"(rtcode={rtcode}), retrying...")
                else:
                    logger.warning(f"MIS batch {i // TW_MIS_BATCH + 1} empty "
                                   f"(rtcode={rtcode}), retrying...")
                    diag.append(f"batch{i // TW_MIS_BATCH + 1}#{attempt + 1} "
                                f"rtcode={rtcode} empty")
                if attempt < TW_MIS_RETRY - 1:
                    time.sleep(TW_MIS_RETRY_WAIT[min(attempt, len(TW_MIS_RETRY_WAIT) - 1)])

            if not arr:
                failed_batches += 1
                continue

            for m in arr:
                code = str(m.get('c', '')).strip()
                if not code:
                    continue
                try:
                    vol = int(str(m.get('v') or 0).replace(',', ''))
                except Exception:
                    vol = 0
                price = 0.0
                for key in ('z', 'pz', 'o', 'y'):
                    raw = str(m.get(key) or '').strip()
                    if raw and raw != '-':
                        try:
                            price = float(raw)
                            break
                        except Exception:
                            continue
                try:
                    prev = float(str(m.get('y') or 0))
                except Exception:
                    prev = 0.0
                if vol <= 0 or price <= 0:
                    continue
                ex = ex_map.get(code, 'tse')
                quotes.append({
                    'ticker': f"{code}.{'TWO' if ex == 'otc' else 'TW'}",
                    'code': code,
                    'name': str(m.get('n', '')).strip() or code,
                    'volume': vol,                       # 單位：張
                    'price': price,
                    'change_percent': ((price - prev) / prev * 100) if prev > 0 else 0.0,
                    'market': 'TW',
                    'is_etf': self._is_tw_etf_code(code),
                    'timestamp': ts,
                })
            time.sleep(1.5)   # 降低 MIS 速率限制風險（2026-11-25 由 0.5s 調升）

        logger.info(f"TW MIS realtime: {len(quotes)}/{len(items)} quotes "
                    f"({failed_batches} failed batches)")
        return quotes

    def _fetch_fugle_quotes(self, items: List[Dict]) -> List[Dict]:
        """[2026-11-25] 富果行情 API 逐檔查詢（免費基本方案，REST 60 req/min）。

        作為 MIS 被限流時的第二層即時來源。 tradedVolume 單位為股，
        換算為張（÷1000）以與 MIS 資料格式一致。
        """
        key = os.environ.get('FUGLE_MARKETDATA_KEY') or \
            str((self.config.get('fugle') or {}).get('marketdata_key') or '')
        if not key or not items:
            return []
        taipei_tz = pytz.timezone('Asia/Taipei')
        ts = datetime.now(taipei_tz).isoformat()
        quotes = []
        # [2026-12-02] 官方規格：type 僅支援 oddlot（盤中零股），
        # 原 sending type=etf/common 屬無效參數；且 VARCHAR 欄位是
        # total.tradeVolume（單位：張），原本讀 payload['volume'] 永遠為 0，
        # 導致 MIS 失效時富果備援整批被丟棄。以下依官方欄位重寫。
        if not hasattr(self, '_tw_fugle_diag'):
            self._tw_fugle_diag = []
        diag = self._tw_fugle_diag
        diag.clear()
        for it in items:
            code = it['code']
            payload = None
            for attempt in range(FUGLE_RETRY_429 + 1):
                try:
                    resp = requests.get(FUGLE_QUOTE_URL.format(code=code),
                                        headers={'X-API-KEY': key},
                                        timeout=FUGLE_TIMEOUT)
                    if resp.status_code == 200:
                        payload = resp.json() or {}
                        break
                    if resp.status_code == 429 and attempt < FUGLE_RETRY_429:
                        logger.warning(f"Fugle {code} HTTP 429, backoff "
                                       f"{FUGLE_RETRY_WAIT}s...")
                        time.sleep(FUGLE_RETRY_WAIT)
                        continue
                    logger.debug(f"Fugle {code} HTTP {resp.status_code}")
                    diag.append(f"{code} HTTP {resp.status_code}")
                    break
                except Exception as e:
                    logger.debug(f"Fugle {code} error: {e}")
                    diag.append(f"{code} error={e}")
                    break
            if not payload:
                continue
            try:
                last = payload.get('lastTrade') or {}
                price = float(last.get('price') or payload.get('closePrice')
                              or payload.get('lastPrice') or 0)
                prev = float(payload.get('previousClose')
                             or payload.get('referencePrice') or 0)
                total = payload.get('total') or {}
                traded = int(total.get('tradeVolume') or payload.get('volume') or 0)
                if traded <= 0 or price <= 0:
                    logger.debug(f"Fugle {code} no volume/price: "
                                 f"volume={traded} price={price}")
                    diag.append(f"{code} no volume/price")
                    continue
                quotes.append({
                    'ticker': f"{code}.{'TWO' if it.get('ex') == 'otc' else 'TW'}",
                    'code': code,
                    'name': str(payload.get('name') or it.get('name') or code).strip() or code,
                    'volume': traded,                      # total.tradeVolume 已是「張」
                    'price': price,
                    'change_percent': ((price - prev) / prev * 100) if prev > 0 else 0.0,
                    'market': 'TW',
                    'is_etf': self._is_tw_etf_code(code),
                    'timestamp': ts,
                })
            except Exception as e:
                logger.debug(f"Fugle {code} parse error: {e}")
                diag.append(f"{code} parse error={e}")
            time.sleep(FUGLE_INTERVAL)
        logger.info(f"Fugle realtime: {len(quotes)}/{len(items)} quotes")
        return quotes

    def fetch_tw_market_realtime(self) -> List[Dict]:
        """台股監控清單即時量價：MIS 為主，覆蓋不足時退回富果行情 API。

        [2026-11-25] 三層來源第 1/2 層：證交所 MIS → 富果 REST。
        來源結果記錄於 self._tw_rt_source（'mis' / 'fugle' / ''）供推播標示。
        """
        items = self._load_tw_universe()
        if not items:
            logger.warning("TW universe empty, cannot build realtime rankings")
            return []

        self._tw_rt_diag = {
            'universe': len(items), 'mis': 0, 'fugle': 0, 'source': '',
            'mis_detail': [], 'fugle_detail': [],
        }
        quotes = self._fetch_tw_mis_quotes(items)
        self._tw_rt_diag['mis'] = len(quotes)
        self._tw_rt_diag['mis_detail'] = list(getattr(self, '_tw_mis_diag', []))
        need = max(1, int(len(items) * TW_MIS_ACCEPT_COVERAGE))
        if len(quotes) >= need:
            self._tw_rt_source = 'mis'
            self._tw_rt_diag['source'] = 'mis'
            _save_tw_quote_cache(quotes, 'mis')
            return quotes

        # MIS 覆蓋不足（間歇限流），改試富果
        logger.warning(f"TW MIS low coverage ({len(quotes)}/{len(items)}), "
                       f"trying Fugle market data API...")
        fugle = self._fetch_fugle_quotes(items)
        self._tw_rt_diag['fugle'] = len(fugle)
        self._tw_rt_diag['fugle_detail'] = list(getattr(self, '_tw_fugle_diag', []))
        if len(fugle) >= max(1, int(len(items) * TW_FUGLE_COVERAGE)):
            self._tw_rt_source = 'fugle'
            self._tw_rt_diag['source'] = 'fugle'
            _save_tw_quote_cache(fugle, 'fugle')
            return fugle

        # [2026-12-02] 兩來源皆失效：先試同日成功快取（明確標示非即時），
        # 避免像 12/01 那樣整天多則推播完全沒有排行榜資料。
        cached = _load_tw_quote_cache(len(items))
        if cached:
            logger.warning(f"TW realtime sources both failed, "
                           f"using same-day cache ({len(cached)} quotes)")
            self._tw_rt_source = 'cache'
            self._tw_rt_diag['source'] = 'cache'
            return cached

        # 兩者皆不佳：寧可用 MIS 殘餘資料（可能部分正確），全空才回空
        # [2026-12-02] 部分覆蓋明確標示，避免誤以為是完整即時排行
        self._tw_rt_source = 'mis_partial' if quotes else ''
        self._tw_rt_diag['source'] = self._tw_rt_source
        return quotes

    def rank_tw_volume(self, quotes: List[Dict]) -> Dict[str, List[Dict]]:
        """台股成交量排行：個股與 ETF（範圍固定為監控清單，即時）"""
        stocks = sorted([q for q in quotes if not q.get('is_etf')],
                        key=lambda x: x['volume'], reverse=True)
        etfs = sorted([q for q in quotes if q.get('is_etf')],
                      key=lambda x: x['volume'], reverse=True)
        top_stocks, top_etfs = stocks[:TW_VOL_TOP_N], etfs[:TW_VOL_TOP_N]
        for i, s in enumerate(top_stocks, 1):
            s['rank'] = i
        for i, e in enumerate(top_etfs, 1):
            e['rank'] = i
        logger.info(f"TW volume ranking: {len(top_stocks)} stocks / {len(top_etfs)} ETFs")
        return {'stocks': top_stocks, 'etfs': top_etfs}

    def rank_tw_drop(self, quotes: List[Dict]) -> Dict[str, List[Dict]]:
        """台股跌幅排行：監控標的中跌幅超過門檻者（依跌幅排序）"""
        stocks = sorted([q for q in quotes if not q.get('is_etf')],
                        key=lambda x: x['volume'], reverse=True)[:TW_DROP_POOL]
        etfs = sorted([q for q in quotes if q.get('is_etf')],
                      key=lambda x: x['volume'], reverse=True)[:TW_VOL_TOP_N]
        drop_stocks = sorted([s for s in stocks if s['change_percent'] < TW_DROP_MIN],
                             key=lambda x: x['change_percent'])
        drop_etfs = sorted([e for e in etfs if e['change_percent'] < TW_DROP_MIN],
                           key=lambda x: x['change_percent'])
        logger.info(f"TW drop ranking: {len(drop_stocks)} stocks / {len(drop_etfs)} ETFs "
                    f"(pool {len(stocks)}/{len(etfs)}, threshold {TW_DROP_MIN}%)")
        return {'stocks': drop_stocks, 'etfs': drop_etfs}

    @staticmethod
    def format_tw_volume(volume: int) -> str:
        """台股成交量格式化（單位：張）"""
        try:
            vol = int(volume)
        except Exception:
            vol = 0
        if vol >= 10000:
            return f"{vol / 10000:.1f}萬張"
        return f"{vol:,}張"

    def _fetch_us_most_active_stocks(self, count: int = 50) -> List[Dict]:
        """透過 Yahoo Finance screener API 動態取得全市場最活躍個股"""
        try:
            url = "https://query2.finance.yahoo.com/v1/finance/screener/predefined/saved"
            params = {
                "formatted": "false",
                "lang": "en-US",
                "region": "US",
                "scrIds": "most_actives",
                "count": str(count),
            }
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }

            resp = requests.get(url, params=params, headers=headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()

            results = data.get("finance", {}).get("result", [])
            if not results:
                logger.warning("Screener API returned no results")
                return []

            quotes = results[0].get("quotes", [])
            taipei_tz = pytz.timezone("Asia/Taipei")
            ts = datetime.now(taipei_tz).isoformat()

            stock_data = []
            for q in quotes:
                quote_type = q.get("quoteType", "")
                if quote_type != "EQUITY":
                    continue
                volume = q.get("regularMarketVolume", 0) or 0
                price = q.get("regularMarketPrice", 0) or 0
                if volume <= 0 or price <= 0:
                    continue
                stock_data.append({
                    "ticker": q.get("symbol", ""),
                    "name": q.get("shortName", q.get("symbol", "")),
                    "volume": volume,
                    "price": price,
                    "change_percent": q.get("regularMarketChangePercent", 0) or 0,
                    "market_cap": q.get("marketCap", 0) or 0,
                    "market": "US",
                    "timestamp": ts,
                })

            logger.info(f"Dynamic screener: fetched {len(stock_data)} most active US stocks")
            return stock_data

        except Exception as e:
            logger.error(f"Yahoo Finance screener API failed: {e}")
            return []

    def _fetch_us_stocks_fallback(self) -> List[Dict]:
        """Fallback: 使用 yfinance 從固定清單取得美股個股數據"""
        us_tickers = [
            "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "META", "TSLA",
            "BRK.B", "LLY", "AVGO", "JPM", "V", "XOM", "PG", "JNJ",
            "COST", "MA", "HD", "MRK", "ABBV", "NFLX", "AMD", "ORCL",
            "PEP", "BAC", "KO", "CSCO", "TMO", "WMT", "CRM", "ABT",
            "MCD", "CVX", "DHR", "NKE", "ACN", "ADBE", "LIN", "WFC",
            "INTC", "VZ", "DIS", "IBM", "NEE", "HON", "CAT", "MS",
            "GS", "BA", "UNH", "LOW", "QCOM", "SCHW", "TXN"
        ]

        logger.info(f"Fallback: fetching {len(us_tickers)} US stocks via yfinance...")
        tickers_obj = yf.Tickers(us_tickers)

        stock_data = []
        for ticker in us_tickers:
            try:
                info = tickers_obj.tickers.get(ticker)
                if not info:
                    continue
                info = info.info
                volume = info.get('regularMarketVolume', 0) or 0
                price = info.get('regularMarketPrice', 0) or 0
                change = info.get('regularMarketChangePercent', 0) or 0
                market_cap = info.get('marketCap', 0) or 0

                if volume > 0:
                    stock_data.append({
                        'ticker': ticker,
                        'name': ticker,
                        'volume': volume,
                        'price': price,
                        'change_percent': change,
                        'market_cap': market_cap,
                        'market': 'US',
                        'timestamp': datetime.now(pytz.timezone('Asia/Taipei')).isoformat()
                    })
            except Exception as e:
                logger.warning(f"Skip {ticker}: {e}")
                continue

        logger.info(f"Fallback: fetched {len(stock_data)} US stocks")
        return stock_data

    def get_us_realtime_data(self) -> List[Dict]:
        """動態取得美股最活躍個股數據（screener API → yfinance fallback）"""
        logger.info("Fetching US stocks data...")

        # 優先使用 Yahoo Finance screener API 動態取得全市場最活躍個股
        stock_data = self._fetch_us_most_active_stocks(count=50)
        if stock_data:
            return stock_data

        # Fallback: 使用 yfinance 從固定清單取得
        logger.warning("Screener API unavailable, falling back to fixed list via yfinance")
        try:
            return self._fetch_us_stocks_fallback()
        except Exception as e:
            logger.error(f"Error fetching US stocks (fallback): {e}")
            return []

    def get_us_etf_data(self) -> List[Dict]:
        """動態取得美股 ETF 數據（廣泛監控池 → 依交易量排序取前 N 名）"""
        try:
            logger.info("Fetching US ETFs data from broad universe...")

            # 使用廣泛 ETF 監控池，依實際交易量動態排序
            us_etfs = self.US_ETF_UNIVERSE
            logger.info(f"Fetching data for {len(us_etfs)} US ETFs from universe...")

            tickers_obj = yf.Tickers(us_etfs)

            taipei_tz = pytz.timezone('Asia/Taipei')
            ts = datetime.now(taipei_tz).isoformat()

            etf_data = []
            for ticker in us_etfs:
                try:
                    info = tickers_obj.tickers.get(ticker)
                    if not info:
                        continue
                    info = info.info

                    volume = info.get('regularMarketVolume', 0) or 0
                    price = info.get('regularMarketPrice', 0) or 0
                    change = info.get('regularMarketChangePercent', 0) or 0
                    market_cap = info.get('marketCap', 0) or 0

                    if volume > 0 and price > 0:
                        etf_data.append({
                            'ticker': ticker,
                            'name': ticker,
                            'volume': volume,
                            'price': price,
                            'change_percent': change,
                            'market_cap': market_cap,
                            'market': 'US',
                            'type': 'etf',
                            'timestamp': ts
                        })
                except Exception as e:
                    logger.warning(f"Skip ETF {ticker}: {e}")
                    continue

            # 依交易量降序排序
            etf_data.sort(key=lambda x: x['volume'], reverse=True)

            logger.info(f"Fetched {len(etf_data)} US ETFs from universe (sorted by volume)")
            return etf_data

        except Exception as e:
            logger.error(f"Error fetching US ETFs from universe: {e}")
            # Fallback: 使用 config 中的小清單
            logger.warning("Falling back to config ETF list")
            return self._fetch_us_etfs_fallback()

    def _fetch_us_etfs_fallback(self) -> List[Dict]:
        """Fallback: 使用 config 中的 ETF 清單取得數據"""
        try:
            us_etfs = self.us_etfs
            if not us_etfs:
                logger.info("No US ETFs configured for fallback")
                return []

            logger.info(f"Fallback: fetching {len(us_etfs)} US ETFs from config...")
            tickers_obj = yf.Tickers(us_etfs)

            etf_data = []
            for ticker in us_etfs:
                try:
                    info = tickers_obj.tickers.get(ticker)
                    if not info:
                        continue
                    info = info.info

                    volume = info.get('regularMarketVolume', 0) or 0
                    price = info.get('regularMarketPrice', 0) or 0
                    change = info.get('regularMarketChangePercent', 0) or 0
                    market_cap = info.get('marketCap', 0) or 0

                    if volume > 0:
                        etf_data.append({
                            'ticker': ticker,
                            'name': ticker,
                            'volume': volume,
                            'price': price,
                            'change_percent': change,
                            'market_cap': market_cap,
                            'market': 'US',
                            'type': 'etf',
                            'timestamp': datetime.now(pytz.timezone('Asia/Taipei')).isoformat()
                        })
                except Exception as e:
                    logger.warning(f"Skip ETF {ticker}: {e}")
                    continue

            etf_data.sort(key=lambda x: x['volume'], reverse=True)
            logger.info(f"Fallback: fetched {len(etf_data)} US ETFs")
            return etf_data

        except Exception as e:
            logger.error(f"Error fetching US ETFs (fallback): {e}")
            return []

    def get_stock_data(self) -> List[Dict]:
        """獲取股票數據 - 獲取最活躍的股票並排名前10"""
        # 檢查交易時間
        trading_status = self.is_trading_time('all')
        logger.info(f"Trading status - US: {trading_status.get('us', False)}, TW: {trading_status.get('tw', False)}")

        if not trading_status.get('us', False) and not trading_status.get('tw', False):
            logger.info("No market is currently in trading hours, skipping stock data fetch")
            return []

        stock_data = []

        # 台股: 使用台灣證券交易所即時數據
        if trading_status.get('tw', False):
            tw_data = self.get_tw_realtime_data()
            stock_data.extend(tw_data)

        # 美股: 使用yfinance (延遲約15分鐘,對每半小時監控已足夠)
        if trading_status.get('us', False):
            us_data = self.get_us_realtime_data()
            stock_data.extend(us_data)

        logger.info(f"Fetched {len(stock_data)} stocks with volume data")
        return stock_data
    
    def calculate_volume_rankings(self, stock_data: List[Dict]) -> List[Dict]:
        """計算交易量排名 - 美股和台股各取前10"""
        # 分開美股和台股
        us_stocks = [s for s in stock_data if s['market'] == 'US']
        tw_stocks = [s for s in stock_data if s['market'] == 'TW']
        
        # 分別按交易量降序排序
        us_sorted = sorted(us_stocks, key=lambda x: x['volume'], reverse=True)
        tw_sorted = sorted(tw_stocks, key=lambda x: x['volume'], reverse=True)
        
        # 各取前10名
        top_us = us_sorted[:10]
        top_tw = tw_sorted[:10]
        
        # 合並結果,並添加排名
        result = []
        
        # 美股前10 (排名1-10)
        for i, stock in enumerate(top_us, 1):
            stock['rank'] = i
            stock['rank_in_market'] = i
            result.append(stock)
        
        # 台股前10 (排名1-10)
        for i, stock in enumerate(top_tw, 1):
            stock['rank'] = i  # 台股也從1開始排名
            stock['rank_in_market'] = i
            result.append(stock)
        
        logger.info(f"Top 10 US stocks by volume: {len(top_us)} stocks")
        logger.info(f"Top 10 TW stocks by volume: {len(top_tw)} stocks")
        
        return result
    
    def calculate_drop_rankings(self, us_stock_data: List[Dict], us_etf_data: List[Dict]) -> Dict[str, List[Dict]]:
        """計算美股個股和 ETF 的跌幅排行（交易量前N名且跌幅超過3%，按跌幅高到低排列）"""
        # 個股：按交易量降序排序，取前20名
        stocks_sorted = sorted(us_stock_data, key=lambda x: x['volume'], reverse=True)
        top20_stocks = stocks_sorted[:20]
        
        # 過濾出跌幅超過3%的（change_percent < -3）
        drop_stocks = [s for s in top20_stocks if s['change_percent'] < -3]
        
        # 按跌幅高到低排列（跌幅越大，change_percent 越小，所以升序排列）
        drop_stocks_sorted = sorted(drop_stocks, key=lambda x: x['change_percent'])
        
        # ETF：按交易量降序排序，取前10名
        etfs_sorted = sorted(us_etf_data, key=lambda x: x['volume'], reverse=True)
        top10_etfs = etfs_sorted[:10]
        
        # 過濾出跌幅超過3%的
        drop_etfs = [e for e in top10_etfs if e['change_percent'] < -3]
        
        # 按跌幅高到低排列
        drop_etfs_sorted = sorted(drop_etfs, key=lambda x: x['change_percent'])
        
        logger.info(f"US stocks drop rankings (top20 by volume, drop >3%): {len(drop_stocks_sorted)} stocks")
        logger.info(f"US ETFs drop rankings (top10 by volume, drop >3%): {len(drop_etfs_sorted)} ETFs")
        
        return {
            'stocks': drop_stocks_sorted,
            'etfs': drop_etfs_sorted
        }
    
    def format_volume(self, volume: int) -> str:
        """格式化交易量顯示"""
        if volume >= 1_000_000_000:
            return f"{volume / 1_000_000_000:.2f}B"
        elif volume >= 1_000_000:
            return f"{volume / 1_000_000:.2f}M"
        elif volume >= 1_000:
            return f"{volume / 1_000:.2f}K"
        else:
            return str(volume)
    
    def generate_telegram_message(self, top_stocks: List[Dict]) -> str:
        """生成 Telegram 訊息"""
        taipei_tz = pytz.timezone('Asia/Taipei')
        current_time = datetime.now(taipei_tz)
        
        # 分開美股和台股
        us_stocks = [s for s in top_stocks if s.get('market') == 'US']
        tw_stocks = [s for s in top_stocks if s.get('market') == 'TW']
        
        message = f"""
📊 <b>股票交易量排行榜</b>
📅 {current_time.strftime('%Y年%m月%d日 %H:%M')} (台灣時間)

"""
        
        # 美股前10
        if us_stocks:
            message += f"{'='*35}\n"
            message += f"🇺🇸 <b>美股交易量 Top10</b>\n"
            message += f"{'='*35}\n\n"
            
            for stock in us_stocks:
                rank_emoji = "🥇" if stock['rank'] == 1 else "🥈" if stock['rank'] == 2 else "🥉" if stock['rank'] == 3 else f"#{stock['rank']}"
                change_sign = "+" if stock['change_percent'] >= 0 else ""
                change_emoji = "📈" if stock['change_percent'] >= 0 else "📉"
                change_color = "🟢" if stock['change_percent'] >= 0 else "🔴"
                
                message += f"{rank_emoji} <b>{stock['ticker']}</b>\n"
                message += f"   交易量: {self.format_volume(stock['volume'])}\n"
                message += f"   股價: ${stock['price']:.2f}\n"
                message += f"   漲跌幅: {change_emoji} {change_color} {change_sign}{stock['change_percent']:.2f}%\n\n"
        
        # 台股前10
        if tw_stocks:
            message += f"{'='*35}\n"
            message += f"🇹🇼 <b>台股交易量 Top10</b>\n"
            message += f"{'='*35}\n\n"
            
            for stock in tw_stocks:
                rank_emoji = "🥇" if stock['rank'] == 1 else "🥈" if stock['rank'] == 2 else "🥉" if stock['rank'] == 3 else f"#{stock['rank']}"
                change_sign = "+" if stock['change_percent'] >= 0 else ""
                change_emoji = "📈" if stock['change_percent'] >= 0 else "📉"
                change_color = "🟢" if stock['change_percent'] >= 0 else "🔴"

                # 台股使用中文名稱,並在括號中顯示代號
                stock_name = stock.get('name', stock['ticker'])
                message += f"{rank_emoji} <b>{stock_name}</b> ({stock['ticker']})\n"
                message += f"   交易量: {self.format_volume(stock['volume'])}\n"
                message += f"   股價: NT${stock['price']:.2f}\n"
                message += f"   漲跌幅: {change_emoji} {change_color} {change_sign}{stock['change_percent']:.2f}%\n\n"
        
        message += f"{'='*35}\n"
        message += f"🤖 由 WorkBuddy 股票監控系統自動生成\n"
        message += f"📊 數據來源: Yahoo Finance"
        
        return message

    def generate_us_drop_message(self, drop_data: Dict[str, List[Dict]]) -> str:
        """生成美股個股和 ETF 跌幅排行 Telegram 訊息"""
        taipei_tz = pytz.timezone('Asia/Taipei')
        current_time = datetime.now(taipei_tz)
        
        drop_stocks = drop_data.get('stocks', [])
        drop_etfs = drop_data.get('etfs', [])
        
        message = f"""
📉 <b>美股跌幅排行警報</b>
📅 {current_time.strftime('%Y年%m月%d日 %H:%M')} (台灣時間)

"""
        
        # 個股跌幅排行
        if drop_stocks:
            message += f"{'='*35}\n"
            message += f"🇺🇸 <b>美股個股跌幅排行</b>\n"
            message += f"（動態篩選交易量前20名且跌幅超過3%）\n"
            message += f"{'='*35}\n\n"
            
            for i, stock in enumerate(drop_stocks, 1):
                change_sign = "+" if stock['change_percent'] >= 0 else ""
                change_emoji = "📈" if stock['change_percent'] >= 0 else "📉"
                change_color = "🟢" if stock['change_percent'] >= 0 else "🔴"
                
                message += f"{i}. <b>{stock['ticker']}</b>\n"
                message += f"   交易量: {self.format_volume(stock['volume'])}\n"
                message += f"   股價: ${stock['price']:.2f}\n"
                message += f"   跌幅: {change_emoji} {change_color} {change_sign}{stock['change_percent']:.2f}%\n\n"
        else:
            message += f"{'='*35}\n"
            message += f"🇺🇸 <b>美股個股跌幅排行</b>\n"
            message += f"（動態篩選交易量前20名且跌幅超過3%）\n"
            message += f"{'='*35}\n\n"
            message += f"✅ 今日無符合條件的個股（交易量前20名中無跌幅超過3%的個股）\n\n"
        
        # ETF 跌幅排行
        if drop_etfs:
            message += f"{'='*35}\n"
            message += f"📊 <b>美股 ETF 跌幅排行</b>\n"
            message += f"（動態篩選交易量前10名且跌幅超過3%）\n"
            message += f"{'='*35}\n\n"
            
            for i, etf in enumerate(drop_etfs, 1):
                change_sign = "+" if etf['change_percent'] >= 0 else ""
                change_emoji = "📈" if etf['change_percent'] >= 0 else "📉"
                change_color = "🟢" if etf['change_percent'] >= 0 else "🔴"
                
                message += f"{i}. <b>{etf['ticker']}</b>\n"
                message += f"   交易量: {self.format_volume(etf['volume'])}\n"
                message += f"   股價: ${etf['price']:.2f}\n"
                message += f"   跌幅: {change_emoji} {change_color} {change_sign}{etf['change_percent']:.2f}%\n\n"
        else:
            message += f"{'='*35}\n"
            message += f"📊 <b>美股 ETF 跌幅排行</b>\n"
            message += f"（動態篩選交易量前10名且跌幅超過3%）\n"
            message += f"{'='*35}\n\n"
            message += f"✅ 今日無符合條件的 ETF（交易量前10名中無跌幅超過3%的 ETF）\n\n"
        
        message += f"{'='*35}\n"
        message += f"🤖 由 WorkBuddy 股票監控系統自動生成\n"
        message += f"📊 數據來源: Yahoo Finance"
        
        return message
    
    # ── 台指期報價與損益試算 ──────────────────────────────────────
    def _load_taifex_quote_cache(self, now: Optional[datetime] = None) -> Dict[str, Dict]:
        """讀取當日最近一次成功的台指期報價（超過上限或跨日即失效）。"""
        try:
            with open(TAIFEX_QUOTE_CACHE_FILE, "r", encoding="utf-8") as f:
                c = json.load(f)
            tz = pytz.timezone('Asia/Taipei')
            cur = now or datetime.now(tz)
            if c.get('date') != cur.strftime('%Y-%m-%d'):
                return {}
            ts = datetime.fromisoformat(c.get('ts', ''))
            if ts.tzinfo is None:
                ts = tz.localize(ts)
            age = (cur - ts.astimezone(tz)).total_seconds() / 60
            if age < 0 or age > TAIFEX_CACHE_MAX_MINUTES:
                return {}
            quotes = c.get('quotes') or {}
            return quotes if isinstance(quotes, dict) else {}
        except Exception:
            return {}

    def _save_taifex_quote_cache(self, quotes: Dict[str, Dict],
                                 now: Optional[datetime] = None) -> None:
        """保存成功報價，供同一日後續排程在 TAIFEX 暫時失效時降級使用。"""
        if not quotes:
            return
        try:
            tz = pytz.timezone('Asia/Taipei')
            cur = now or datetime.now(tz)
            with open(TAIFEX_QUOTE_CACHE_FILE, "w", encoding="utf-8", newline="") as f:
                json.dump({'date': cur.strftime('%Y-%m-%d'),
                           'ts': cur.isoformat(), 'quotes': quotes},
                          f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.debug("[TAIFEX] 報價快取寫入失敗：%s", e)

    def _fetch_taifex_round(self, round_no: int) -> Dict[str, Dict]:
        """單輪取得：全新 session + 首頁 cookie 預熱 + 逐商品退避重試。"""
        result: Dict[str, Dict] = {}
        diag = self._taifex_diag
        session = requests.Session()
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-TW,zh;q=0.9",
            "Referer": TAIFEX_HOME_URL,
            "Origin": "https://mis.taifex.com.tw",
            "X-Requested-With": "XMLHttpRequest",
        })
        try:
            home = session.get(TAIFEX_HOME_URL, timeout=10)
            diag.append(f"r{round_no} home HTTP {home.status_code} cookies={len(session.cookies)}")
        except Exception as e:
            diag.append(f"r{round_no} home error={e}")

        for cid in FUT_CIDS:
            payload = {
                "MarketType": "0", "SymbolType": "F", "KindID": "1",
                "CID": cid, "ExpireMonth": "", "RowSize": "全部",
                "PageNo": "", "SortColumn": "", "AscDesc": "A",
            }
            for attempt in range(TAIFEX_RETRY):
                try:
                    r = session.post(TAIFEX_QUOTE_URL, json=payload, timeout=15)
                    if r.status_code != 200:
                        diag.append(f"r{round_no} {cid}#{attempt + 1} HTTP {r.status_code}")
                        logger.warning("[TAIFEX] %s HTTP %d", cid, r.status_code)
                    else:
                        j = r.json()
                        rtcode = str(j.get('RtCode') or '')
                        ql = (j.get("RtData") or {}).get("QuoteList") or []
                        fut = [x for x in ql if str(x.get("SymbolID", "")).endswith("-F")]
                        diag.append(f"r{round_no} {cid}#{attempt + 1} rtcode={rtcode} rows={len(ql)} fut={len(fut)}")
                        if fut:
                            top = max(fut, key=lambda x: int(str(x.get("CTotalVolume") or 0).replace(',', '') or 0))
                            last = float(str(top.get("CLastPrice") or 0).replace(',', '') or 0)
                            if last > 0:
                                result[cid] = {
                                    "symbol": top.get("SymbolID", ""),
                                    "name": top.get("DispCName", ""),
                                    "last": last,
                                    "diff": float(str(top.get("CDiff") or 0).replace(',', '') or 0),
                                    "diff_rate": float(str(top.get("CDiffRate") or 0).replace(',', '') or 0),
                                    "ref": float(str(top.get("CRefPrice") or 0).replace(',', '') or 0),
                                    "volume": int(str(top.get("CTotalVolume") or 0).replace(',', '') or 0),
                                    "date": top.get("CDate", ""),
                                    "time": top.get("CTime", ""),
                                }
                                logger.info("[TAIFEX] %s %s last=%s diff=%s",
                                            cid, top.get("DispCName"), last, top.get("CDiff"))
                                break
                            diag.append(f"r{round_no} {cid}#{attempt + 1} no valid price")
                        else:
                            logger.warning("[TAIFEX] %s 查無期貨契約", cid)
                except Exception as e:
                    logger.warning("[TAIFEX] %s 查詢失敗：%s", cid, e)
                    diag.append(f"r{round_no} {cid}#{attempt + 1} error={e}")
                if attempt < TAIFEX_RETRY - 1:
                    time.sleep(TAIFEX_RETRY_WAIT[min(attempt, len(TAIFEX_RETRY_WAIT) - 1)])
            time.sleep(0.3)
        return result

    def _fetch_yahoo_twii_proxy(self) -> Dict[str, Dict]:
        """[2026-12-24] 最終備援：Yahoo 加權指數，只供 11:30 命中比對判定方向。

        成功日的共同特徵是「09:00~11:30 TAIFEX 報價連續可用」；失敗日則是
        TAIFEX 對長駐排程子程式整段上午失效。改用不同主機的 Yahoo ^TWII，
        以「最近收盤 vs 前一交易日收盤」判定當日方向，讓命中率統計不中斷。
        注意：這是現貨指數、非台指期報價，只做方向比對，不計模擬損益、
        不寫期貨快取、不建立 09:00 進場基準，且推播必須明確標示。
        """
        diag = self._taifex_diag
        try:
            r = requests.get(YAHOO_TWII_CHART_URL,
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
            res = ((r.json().get('chart') or {}).get('result') or [])
            d = res[0] if res else {}
            meta = d.get('meta') or {}
            quote = ((d.get('indicators') or {}).get('quote') or [{}])[0]
            closes = [float(c) for c in (quote.get('close') or []) if c]
            last = float(meta.get('regularMarketPrice') or (closes[-1] if closes else 0) or 0)
            prev = float(closes[-2]) if len(closes) >= 2 else float(meta.get('chartPreviousClose') or 0)
            diag.append(f"yahoo ^TWII HTTP {r.status_code} last={last:.0f} prev={prev:.0f}")
            if last <= 0 or prev <= 0:
                return {}
            diff = last - prev
            return {"TXF": {
                "symbol": "^TWII", "name": "加權指數（替代台指期方向）",
                "last": last, "diff": diff, "diff_rate": diff / prev * 100,
                "ref": prev, "volume": 0, "date": "", "time": "",
                "proxy": True, "source": TAIFEX_PROXY_SOURCE,
            }}
        except Exception as e:
            diag.append(f"yahoo ^TWII error={type(e).__name__}: {e}")
            logger.warning("[TAIFEX] 加權指數替代來源失敗：%s", e)
            return {}

    def get_taiex_quotes(self) -> Dict[str, Dict]:
        """從期交所 MIS API 取得台指期報價（各商品取成交量最大的近月契約）

        回傳 {CID: {symbol,name,last,diff,diff_rate,ref,volume,date,time}}；
        失敗的商品直接略過（容錯）。

        [2026-12-18] 加入首頁預熱、逐商品退避重試與當日快取降級。
        [2026-12-24] 比對 12/01、12/15、12/17、12/18、12/24 的失敗日與
        12/16、12/21~12/23 的成功日：失敗日 08:00 訊號與 11:30 推播都正常，
        唯獨 TAIFEX 對長駐排程子程式上午整段失效（12/24 直到 12:01 才建立
        當日進場基準），而同容器 Web 診斷一次就成功。改為「整輪重建 session
        重試 → 當日快取 → Yahoo 加權指數方向備援」三層，並以
        _taifex_quote_source / _taifex_quote_proxy 標示來源供推播誠實註記。
        """
        if not hasattr(self, '_taifex_diag'):
            self._taifex_diag = []
        diag = self._taifex_diag
        diag.clear()
        self._taifex_quote_stale = False
        self._taifex_quote_time = ''
        self._taifex_quote_proxy = False
        self._taifex_quote_source = ''

        for rnd in range(TAIFEX_ROUND_RETRY):
            result = self._fetch_taifex_round(rnd + 1)
            if result:
                self._save_taifex_quote_cache(result)
                self._taifex_quote_source = 'taifex'
                return result
            if rnd < TAIFEX_ROUND_RETRY - 1:
                wait = TAIFEX_ROUND_WAIT[min(rnd, len(TAIFEX_ROUND_WAIT) - 1)]
                diag.append(f"round {rnd + 1} empty, retry in {wait}s")
                time.sleep(wait)

        cached = self._load_taifex_quote_cache()
        if cached:
            self._taifex_quote_stale = True
            self._taifex_quote_source = 'cache'
            try:
                with open(TAIFEX_QUOTE_CACHE_FILE, "r", encoding="utf-8") as f:
                    self._taifex_quote_time = str(json.load(f).get('ts', ''))[11:16]
            except Exception:
                pass
            diag.append(f"fallback cache {self._taifex_quote_time} quotes={len(cached)}")
            logger.warning("[TAIFEX] 即時來源失效，改用 %s 最近成功快照（%d 商品）",
                           self._taifex_quote_time or '今日', len(cached))
            return cached

        proxy = self._fetch_yahoo_twii_proxy()
        if proxy:
            self._taifex_quote_source = 'yahoo_twii'
            self._taifex_quote_proxy = True
            diag.append("fallback yahoo ^TWII proxy（僅方向比對，非期貨報價）")
            logger.warning("[TAIFEX] 即時來源與當日快取皆失效，改用加權指數替代判定方向")
            return proxy

        diag.append("no live quotes, no valid cache, no proxy")
        logger.warning("[TAIFEX] 即時來源、當日快取與替代來源皆無有效報價")
        return {}

    def _load_fut_state(self) -> Dict:
        try:
            with open(FUT_STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_fut_state(self, state: Dict) -> None:
        try:
            with open(FUT_STATE_FILE, "w", encoding="utf-8", newline="") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning("[TAIFEX] 狀態檔寫入失敗：%s", e)

    def _update_fut_baseline(self, quotes: Dict[str, Dict],
                             now: datetime) -> Dict:
        """確保當日 09:00 後有進場基準價，並累計 09:00 之後的取樣高低點。

        [2026-10-22] 模擬單改為小台五口（多）／兩口（空）並加入停損（20／50 點），
        停損判定需要 09:00 進場後的最高／最低取樣價（每半小時一筆），
        因此每次呼叫都更新 rec['hi'] / rec['lo']，供停損判斷使用。

        當日第一次抓到報價時記錄進場價（多空同價）；若監控 09:00 才啟動或
        Render 重啟（狀態檔消失），則以當時報價為進場價並註明實際時間。
        """
        state = self._load_fut_state()
        today_key = now.strftime("%Y-%m-%d")

        # 已進場：更新當日取樣高低點（09:00 進場後才開始累計）
        if today_key in state:
            rec = state[today_key]
            q = quotes.get(FUT_PNL_CID) or quotes.get("TXF")
            if q and q.get("last"):
                last = float(q["last"])
                # 舊版狀態檔沒有 hi/lo，以進場價與現價為起始值，避免漏記既有區間
                base = float((rec.get("entry") or {}).get(FUT_PNL_CID) or last)
                rec["hi"] = max(float(rec.get("hi") or base), last)
                rec["lo"] = min(float(rec.get("lo") or base), last)
                rec["last_seen"] = last
                rec["last_time"] = now.strftime("%H:%M")
                state[today_key] = rec
                self._save_fut_state(state)
            return rec

        if now.hour * 60 + now.minute < FUT_ENTRY_MINUTES:
            return None  # 尚未到 09:00
        entry = {}
        for cid in ("MXF", "TMF"):
            q = quotes.get(cid)
            if q and q.get("last"):
                entry[cid] = q["last"]
        if not entry:
            return None
        ref_last = entry.get(FUT_PNL_CID) or entry.get("TMF")
        rec = {"entry_time": now.strftime("%H:%M"), "entry": entry,
               "hi": ref_last, "lo": ref_last}
        state[today_key] = rec
        self._save_fut_state(state)
        logger.info("[TAIFEX] 建立當日進場基準（%s）：%s",
                    rec["entry_time"], entry)
        return rec

    def _simulate_fut_pnl(self, rec: Dict, quotes: Dict[str, Dict]) -> Optional[Dict]:
        """[2026-10-22] 依使用者規格模擬當日多空單損益（小台、含停損鎖定）

        規格：多單一日五口、停損 20 點；空單一日兩口、停損 50 點；
              單一方向當日最大虧損 5,000 元（5×20×50 = 2×50×50 = 5,000）。
        停損判定以 09:00 進場後每半小時取樣價累計的高低點為準：
              多單：取樣最低 ≤ 進場價−20 → 停損，損失鎖定 −5,000 元
              空單：取樣最高 ≥ 進場價+50 → 停損，損失鎖定 −5,000 元
        """
        if not rec or not rec.get("entry"):
            return None
        q = quotes.get(FUT_PNL_CID) or {}
        ep = float((rec.get("entry") or {}).get(FUT_PNL_CID) or 0)
        last = float(q.get("last") or 0)
        if ep <= 0 or last <= 0:
            return None
        hi = float(rec.get("hi") or max(ep, last))
        lo = float(rec.get("lo") or min(ep, last))
        pv = FUT_CONTRACT_SIZE[FUT_PNL_CID]
        sim = {
            "entry": ep, "last": last, "hi": hi, "lo": lo,
            "entry_time": rec.get("entry_time", "09:00"),
            "point_value": pv,
        }
        # 多單（做多）：跌 20 點停損
        long_stop = ep - FUT_STOP_PTS_LONG
        long_stopped = lo <= long_stop
        long_pts = -float(FUT_STOP_PTS_LONG) if long_stopped else (last - ep)
        sim["long"] = {
            "qty": FUT_PNL_QTY, "stop": long_stop, "stop_pts": FUT_STOP_PTS_LONG,
            "stopped": long_stopped, "pts": long_pts,
            "pnl": long_pts * pv * FUT_PNL_QTY,
        }
        # 空單（做空）：漲 50 點停損
        short_stop = ep + FUT_STOP_PTS_SHORT
        short_stopped = hi >= short_stop
        short_pts = -float(FUT_STOP_PTS_SHORT) if short_stopped else (ep - last)
        sim["short"] = {
            "qty": FUT_PNL_SHORT_QTY, "stop": short_stop, "stop_pts": FUT_STOP_PTS_SHORT,
            "stopped": short_stopped, "pts": short_pts,
            "pnl": short_pts * pv * FUT_PNL_SHORT_QTY,
        }
        return sim

    def _hit_compare_due(self, block: int, now: datetime) -> bool:
        """[2026-12-24] 是否該輸出 08:00 命中比對區塊。

        11:30 當次必定輸出（即使無報價也要顯示失敗原因）；之後到 13:00
        為止，只要當日尚無命中紀錄就補比對——比對 12/24 的實測：11:30
        失效，但 12:01 排程已能成功取得報價，舊邏輯卻永遠錯過這一天。
        """
        if block == FUT_HIT_BLOCK:
            return True
        if block < FUT_HIT_BLOCK or block > FUT_HIT_CATCHUP_LAST_BLOCK:
            return False
        try:
            import sentiment_index as senti_mod
            return senti_mod.hit_pending(now.strftime('%Y-%m-%d'))
        except Exception as e:
            logger.warning("[TAIFEX] 補比對狀態檢查失敗：%s", e)
            return False

    def _format_fut_section(self, quotes: Dict[str, Dict], now: datetime,
                            stale: bool = False, quote_time: str = '',
                            catchup_time: str = '') -> str:
        """組出台指期區塊：漲跌點數＋09:30-11:30 損益試算＋11:30 命中比對。

        [2026-12-18] 命中比對不再依賴「有報價才顯示整個台指期區塊」。
        [2026-12-24] catchup_time 非空時為 11:30 後補比對，標註實際時間。
        """
        block = now.hour * 2 + now.minute // 30
        quotes = quotes or {}
        txf = quotes.get("TXF") or quotes.get("MXF") or quotes.get("TMF") or {}
        lines = ["", "=" * 35, "📌 <b>台指期</b>"]
        # [2026-12-31] 每則台股推播皆標示台指期來源，與證交所 MIS 警示區隔
        if not txf:
            _src_txt = "無有效報價"
        elif txf.get('proxy'):
            _src_txt = "加權指數替代來源（非台指期）"
        elif stale:
            _src_txt = f"當日 {quote_time or '今日'} 快照（非即時）"
        else:
            _src_txt = "期交所 TAIFEX MIS 即時"
        lines.append(f"　📡 來源：{_src_txt}")
        if txf:
            d = txf.get("diff", 0)
            sign = "+" if d >= 0 else ""
            emoji = "📈" if d >= 0 else "📉"
            lines.append(
                f"{emoji} {txf.get('name', '台指期')}：<b>{txf['last']:,.0f}</b>"
                f"（{sign}{d:,.0f} 點 / {sign}{txf.get('diff_rate', 0):.2f}%）"
            )
            if txf.get('proxy'):
                lines.append("　⚠️ 此為加權指數替代來源，非台指期報價（僅供方向比對）")
            elif stale:
                lines.append(f"　⚠️ 期交所即時來源失效，本則為 {quote_time or '今日'} "
                             "最近成功快照（非 11:30 即時）")
        else:
            lines.append("　⚠️ 期交所即時來源、當日快取與替代來源皆無有效報價")

        # 損益試算：09:30 ~ 11:30
        # [2026-10-22] 改為小台單一商品：多單 2 口（停損 30 點）／空單 1 口（停損 60 點）
        sim = None
        if block in FUT_PNL_BLOCKS or block == FUT_HIT_BLOCK or catchup_time:
            state = self._load_fut_state()
            rec = state.get(now.strftime("%Y-%m-%d"))
            sim = self._simulate_fut_pnl(rec, quotes) if rec else None
            if block in FUT_PNL_BLOCKS:
                if sim:
                    lines.append("")
                    lines.append(
                        f"💰 <b>損益試算</b>（{sim['entry_time']} 進場，小台 多單"
                        f"{FUT_PNL_QTY}口／空單{FUT_PNL_SHORT_QTY}口，停損 "
                        f"{FUT_STOP_PTS_LONG}／{FUT_STOP_PTS_SHORT} 點，"
                        f"多單上限 {FUT_MAX_LOSS_LONG:,.0f}／"
                        f"空單上限 {FUT_MAX_LOSS_SHORT:,.0f} 元）"
                    )
                    for side, key in (("🟢 多單", "long"), ("🔴 空單", "short")):
                        s = sim[key]
                        if s["stopped"]:
                            # 停損後部位已出場，損益固定為停損點數（不再隨現價變動）
                            pts_txt = f"⛔停損 {s['pts']:+,.0f} 點"
                        else:
                            pts_txt = f"{s['pts']:+,.0f} 點"
                        lines.append(
                            f"　{side} {s['qty']}口：{sim['entry']:,.0f} → "
                            f"{sim['last']:,.0f}（{pts_txt}）→ "
                            f"<b>{'+' if s['pnl'] >= 0 else '−'}{abs(s['pnl']):,.0f} 元</b>"
                        )
                    lines.append(
                        f"　（09:00 後取樣 高 {sim['hi']:,.0f}／低 {sim['lo']:,.0f}）"
                    )
                else:
                    lines.append("（今日尚無進場基準價）")

        # [2026-10-16] 11:30 命中比對：08:00 自訂多空評分指標 vs 台指期走勢
        # [2026-12-24] 補比對時區塊依 _hit_compare_due 判定，一併輸出。
        if block == FUT_HIT_BLOCK or catchup_time:
            try:
                import sentiment_index as senti_mod
                lines.append("")
                lines.append(senti_mod.format_hitrate_section(
                    txf, now, sim=sim,
                    stale=stale, quote_time=quote_time,
                    catchup_time=catchup_time,
                    proxy_final=(block >= FUT_HIT_CATCHUP_LAST_BLOCK)).strip("\n"))
            except Exception as e:
                logger.warning("[TAIFEX] 自訂多空評分命中比對失敗：%s", e)
                lines.append("　⚠️ 命中比對模組異常，請查 /api/state-log")
        return "\n".join(lines) + "\n\n"

    def generate_tw_drop_message(self, vol_rank: Dict[str, List[Dict]],
                                 drop_data: Dict[str, List[Dict]],
                                 fut_quotes: Dict[str, Dict] = None,
                                 source_label: str = None,
                                 fut_quotes_stale: bool = False,
                                 fut_quote_time: str = '') -> str:
        """生成台股推播訊息：監控清單成交量排行（個股/ETF）＋跌幅排行＋台指期

        [2026-11-25] 新增 source_label：MIS 失效退回備援時，標題與警示
        如實標示資料來源與延遲性質（原版一律標「MIS 即時」造成誤導）。
        [2026-12-18] 11:30 命中比對改為必定輸出；fut_quotes_stale／
        fut_quote_time 標示台指期是否改用當日最近成功快照。
        """
        taipei_tz = pytz.timezone('Asia/Taipei')
        current_time = datetime.now(taipei_tz)

        top_stocks = vol_rank.get('stocks', [])
        top_etfs = vol_rank.get('etfs', [])
        drop_stocks = drop_data.get('stocks', [])
        drop_etfs = drop_data.get('etfs', [])

        label = source_label or "證交所 MIS 即時"
        is_realtime = 'MIS' in label and '部分' not in label

        message = f"""
🇹🇼 <b>台股監控（監控清單即時排行）</b>
📅 {current_time.strftime('%Y年%m月%d日 %H:%M')} (台灣時間)

"""
        if not is_realtime:
            # [2026-12-31] 明確標示影響範圍：證交所 MIS（個股／ETF 即時排行）與
            # 期交所 TAIFEX（台指期、11:30 命中比對）是兩套獨立來源，過去此警示
            # 容易被誤讀成「11:30 比對也取不到即時價」。
            message += (
                f"⚠️ <b>證交所 MIS 即時來源暫時失效</b>，本則改用"
                f"（{label}），數值可能與即時盤勢不同，僅供參考\n"
                "　📌 此警示僅影響上方「個股／ETF 即時排行」；下方台指期與 "
                "11:30 多空評分命中比對採<b>期交所 TAIFEX</b> 獨立來源，"
                "實際來源標示於比對區塊\n\n"
            )

        def _tw_code(item: Dict) -> str:
            return item.get('code') or self._strip_tw_suffix(item.get('ticker', ''))

        def _tw_vol_str(item: Dict) -> str:
            # MIS 即時資料單位為張；備援（Yahoo/固定清單）資料沿用原格式
            return self.format_tw_volume(item['volume']) if 'code' in item else self.format_volume(item['volume'])

        def _tw_line(item: Dict, rank=None) -> str:
            r = rank if rank is not None else item.get('rank', 0)
            rank_emoji = "🥇" if r == 1 else "🥈" if r == 2 else "🥉" if r == 3 else f"{r}."
            change_sign = "+" if item['change_percent'] >= 0 else ""
            change_emoji = "🟢" if item['change_percent'] >= 0 else "🔴"
            return (
                f"{rank_emoji} <b>{_tw_code(item)} {item['name']}</b>\n"
                f"   量: {_tw_vol_str(item)}｜"
                f"價: NT${item['price']:.2f}｜"
                f"{change_emoji} {change_sign}{item['change_percent']:.2f}%\n"
            )

        # ── 個股成交量排行 ──
        message += f"{'='*35}\n"
        message += f"📈 <b>台股個股成交量排行</b>\n"
        message += f"（監控清單 {len(top_stocks)} 檔｜{label}｜每半小時更新）\n"
        message += f"{'='*35}\n\n"
        if top_stocks:
            for s in top_stocks:
                message += _tw_line(s) + "\n"
        else:
            message += ("（MIS 即時資料暫時無法取得" if is_realtime
                        else "（備援來源不含成交量排行") + "）\n\n"

        # ── ETF 成交量排行 ──
        message += f"{'='*35}\n"
        message += f"📊 <b>台股 ETF 成交量排行</b>\n"
        message += f"（監控清單 {len(top_etfs)} 檔｜{label}｜每半小時更新）\n"
        message += f"{'='*35}\n\n"
        if top_etfs:
            for e in top_etfs:
                message += _tw_line(e) + "\n"
        else:
            message += ("（MIS 即時資料暫時無法取得" if is_realtime
                        else "（備援來源不含成交量排行") + "）\n\n"

        # ── 跌幅排行（成交量前 50 名中跌幅 >3%）──
        message += f"{'='*35}\n"
        message += f"📉 <b>台股跌幅排行警報</b>\n"
        message += f"（監控標的中跌幅超過3%）\n"
        message += f"{'='*35}\n\n"

        if drop_stocks:
            message += "🔻 <b>個股</b>\n"
            for i, s in enumerate(drop_stocks, 1):
                change_sign = "+" if s['change_percent'] >= 0 else ""
                change_emoji = "🟢" if s['change_percent'] >= 0 else "🔴"
                message += (
                    f"{i}. <b>{_tw_code(s)} {s['name']}</b>\n"
                    f"   量: {_tw_vol_str(s)}｜"
                    f"價: NT${s['price']:.2f}｜"
                    f"{change_emoji} {change_sign}{s['change_percent']:.2f}%\n"
                )
        else:
            message += "✅ 監控標的中無個股跌幅超過3%\n"

        if drop_etfs:
            message += "\n🔻 <b>ETF</b>\n"
            for i, e in enumerate(drop_etfs, 1):
                change_sign = "+" if e['change_percent'] >= 0 else ""
                change_emoji = "🟢" if e['change_percent'] >= 0 else "🔴"
                message += (
                    f"{i}. <b>{_tw_code(e)} {e['name']}</b>\n"
                    f"   量: {_tw_vol_str(e)}｜"
                    f"價: NT${e['price']:.2f}｜"
                    f"{change_emoji} {change_sign}{e['change_percent']:.2f}%\n"
                )
        else:
            message += "✅ 監控標的 ETF 中無跌幅超過3%\n"

        # 台指期區塊（漲跌點數；09:30-11:30 加損益試算；11:30 必定加命中比對）
        # [2026-12-18] 不再以 fut_quotes 是否為空當作開關。
        # [2026-12-24] 11:30 之後當日尚未比對者，改由 _hit_compare_due 補比對。
        fut_now = datetime.now(taipei_tz)
        fut_block = fut_now.hour * 2 + fut_now.minute // 30
        hit_due = self._hit_compare_due(fut_block, fut_now)
        # 補比對只在「真的取得報價」時觸發，避免 11:30 之後每半小時
        # 重複推播一次「暫不比對」的無效提示。
        catchup_time = fut_now.strftime('%H:%M') if (
            hit_due and fut_block != FUT_HIT_BLOCK and fut_quotes) else ''
        show_fut = bool(fut_quotes) or (hit_due and fut_block == FUT_HIT_BLOCK) or bool(catchup_time)
        if show_fut:
            try:
                message += self._format_fut_section(
                    fut_quotes or {}, fut_now,
                    stale=fut_quotes_stale, quote_time=fut_quote_time,
                    catchup_time=catchup_time)
            except Exception as e:
                logger.warning(f"Futures section skipped: {e}")
                if hit_due:
                    message += ("\n🎯 <b>08:00 多空評分命中比對</b>\n"
                                "　⚠️ 台指期區塊組裝異常，請查 /api/state-log\n")

        message += f"{'='*35}\n"
        message += f"🤖 由 WorkBuddy 股票監控系統自動生成\n"
        message += f"📊 數據來源: {label} / 期交所 MIS"

        return message

    def send_telegram_message(self, message: str) -> bool:
        """發送通知訊息到所有啟用的渠道"""
        results = self.notification_sender.send_to_all(message)
        
        # 檢查是否至少有一個渠道成功
        return any(results.values())
    
    def run_monitor(self):
        """執行一次監控檢查"""
        logger.info("="*50)
        logger.info("Starting stock monitor check...")
        logger.info("="*50)
        
        # 檢查交易時間
        trading_status = self.is_trading_time('all')
        us_trading = trading_status.get('us', False)
        tw_trading = trading_status.get('tw', False)
        
        if not us_trading and not tw_trading:
            logger.info("No market is currently in trading hours, skipping monitoring")
            logger.info("="*50 + "\n")
            return
        
        # 美股交易期間：使用新的跌幅排行邏輯
        if us_trading:
            logger.info("US market is trading, using drop rankings logic...")
            
            # 獲取美股個股數據
            us_stock_data = self.get_us_realtime_data()
            
            # 獲取美股 ETF 數據
            us_etf_data = self.get_us_etf_data()
            
            if not us_stock_data and not us_etf_data:
                logger.warning("No US stock/ETF data available")
                return
            
            # 計算跌幅排行
            drop_data = self.calculate_drop_rankings(us_stock_data, us_etf_data)
            
            # 顯示結果
            logger.info("\n" + "="*50)
            logger.info("US Stocks Drop Rankings (top20 by volume, drop >3%):")
            logger.info("="*50)
            for i, stock in enumerate(drop_data['stocks'], 1):
                logger.info(f"{i}. {stock['ticker']:>12} - Volume: {self.format_volume(stock['volume']):>10} - Drop: {stock['change_percent']:.2f}%")
            
            logger.info("\n" + "="*50)
            logger.info("US ETFs Drop Rankings (top10 by volume, drop >3%):")
            logger.info("="*50)
            for i, etf in enumerate(drop_data['etfs'], 1):
                logger.info(f"{i}. {etf['ticker']:>12} - Volume: {self.format_volume(etf['volume']):>10} - Drop: {etf['change_percent']:.2f}%")
            
            # 發送通知訊息
            logger.info("\nSending notification report...")
            notification_message = self.generate_us_drop_message(drop_data)
            self.send_telegram_message(notification_message)
            
            logger.info("\nUS drop rankings monitor check completed!")
            logger.info("="*50 + "\n")
        
        # 台股交易期間：監控清單即時成交量排行 + 跌幅排行（2026-10-15 修正範圍）
        if tw_trading:
            logger.info("TW market is trading, fetching watchlist realtime quotes...")

            tw_quotes = self.fetch_tw_market_realtime()

            if tw_quotes:
                vol_rank = self.rank_tw_volume(tw_quotes)
                drop_data = self.rank_tw_drop(tw_quotes)
                # [2026-12-02] 依實際使用的即時來源標示（MIS／富果／當日快取）
                _tw_src = getattr(self, '_tw_rt_source', 'mis')
                source_label = {
                    'mis': '證交所 MIS 即時',
                    'mis_partial': '證交所 MIS 即時（部分標的）',
                    'fugle': '富果行情 API（即時）',
                    'cache': '前次成功快取（非即時）',
                }.get(_tw_src, '證交所 MIS 即時')
            else:
                # MIS 來源失效時退回 Yahoo/TWSE OpenAPI（同一份監控清單）
                # [2026-11-25] 退回時明確標示來源與延遲性質，
                # 避免 2026-11-24「標題寫 MIS 即時、內容卻非即時」的誤導
                logger.warning("TW MIS realtime unavailable after retries, "
                               "falling back to Yahoo/TWSE OpenAPI")
                tw_stock_data = self.get_tw_realtime_data()
                tw_etf_data = self.get_tw_etf_data()
                drop_data = self.calculate_drop_rankings(tw_stock_data, tw_etf_data)
                vol_rank = {'stocks': [], 'etfs': []}
                src = str(getattr(self, '_tw_data_source', 'Yahoo Finance'))
                if 'OpenAPI' in src or 'TWSE' in src:
                    source_label = "證交所 OpenAPI 前日收盤（備援，非即時）"
                else:
                    source_label = "Yahoo 延遲報價（備援）"

            # 台指期報價＋09:00 進場基準（獨立容錯）
            # [2026-12-18] get_taiex_quotes 自帶首頁預熱、退避重試與當日快取降級。
            # [2026-12-24] 新增整輪重試與加權指數方向備援；替代來源／快取
            # 命中時仍讓 11:30 命中比對執行，但不寫入期貨進場基準。
            fut_quotes = {}
            fut_stale = False
            fut_time = ''
            fut_proxy = False
            try:
                taipei_tz = pytz.timezone('Asia/Taipei')
                fut_quotes = self.get_taiex_quotes()
                fut_stale = bool(getattr(self, '_taifex_quote_stale', False))
                fut_time = str(getattr(self, '_taifex_quote_time', '') or '')
                fut_proxy = bool(getattr(self, '_taifex_quote_proxy', False))
                if fut_quotes and not fut_stale and not fut_proxy:
                    self._update_fut_baseline(fut_quotes, datetime.now(taipei_tz))
            except Exception as e:
                logger.warning(f"TAIFEX quotes failed, skip futures section: {e}")

            # 顯示結果
            logger.info("\n" + "="*50)
            logger.info("TW Stocks Volume Ranking (watchlist realtime):")
            logger.info("="*50)
            for s in vol_rank['stocks']:
                logger.info(f"{s['rank']}. {s['code']} {s['name']} - Volume: {self.format_tw_volume(s['volume'])} - Price: {s['price']:.2f} ({s['change_percent']:+.2f}%)")

            logger.info("\n" + "="*50)
            logger.info("TW ETFs Volume Ranking (watchlist realtime):")
            logger.info("="*50)
            for e in vol_rank['etfs']:
                logger.info(f"{e['rank']}. {e['code']} {e['name']} - Volume: {self.format_tw_volume(e['volume'])} - Price: {e['price']:.2f} ({e['change_percent']:+.2f}%)")

            logger.info("\n" + "="*50)
            logger.info("TW Drop Rankings (watchlist, drop >3%):")
            logger.info("="*50)
            for i, stock in enumerate(drop_data['stocks'], 1):
                logger.info(f"{i}. {stock['code'] if 'code' in stock else stock['ticker']} - Volume: {self.format_tw_volume(stock['volume'])} - Drop: {stock['change_percent']:.2f}%")

            # 發送通知訊息
            logger.info("\nSending notification report...")
            notification_message = self.generate_tw_drop_message(
                vol_rank, drop_data, fut_quotes=fut_quotes,
                source_label=source_label,
                fut_quotes_stale=fut_stale, fut_quote_time=fut_time)
            self.send_telegram_message(notification_message)

            logger.info("\nTW monitor check completed!")
            logger.info("="*50 + "\n")
    
    def run_half_hourly(self):
        """在交易時間內每半小時執行監控"""
        logger.info("Starting half-hourly stock monitor (trading hours only)...")
        last_run_block = -1  # 每半小時一個 block: hour*2 + minute//30

        while True:
            try:
                # 獲取當前半小時區塊 (使用台灣時區作為基準)
                taipei_tz = pytz.timezone('Asia/Taipei')
                now = datetime.now(taipei_tz)
                current_block = now.hour * 2 + (now.minute // 30)

                # 檢查是否到達新的半小時區塊
                if current_block != last_run_block:
                    # 檢查交易時間
                    trading_status = self.is_trading_time('all')
                    us_trading = trading_status.get('us', False)
                    tw_trading = trading_status.get('tw', False)

                    if us_trading or tw_trading:
                        # 至少有一個市場在交易中,執行監控
                        self.run_monitor()
                        last_run_block = current_block
                    else:
                        logger.debug("No market is in trading hours, skipping stock monitor check")
                        last_run_block = current_block

                # 每分鐘檢查一次是否到新的半小時區塊
                time.sleep(60)

            except KeyboardInterrupt:
                logger.info("\nStopping monitor...")
                break
            except Exception as e:
                logger.error(f"Error in half-hourly loop: {e}")
                time.sleep(60)  # 出錯後等待1分鐘再重試


def main():
    """主函數"""
    import argparse
    parser = argparse.ArgumentParser(description='Stock Volume Monitor (US + TW) - Half-Hourly')
    parser.add_argument('--once', action='store_true', help='Run once immediately and exit (ignore trading hours check)')
    args = parser.parse_args()

    try:
        print("""
╔═══════════════════════════════════════════════════════╗
║                                                       ║
║        股票每半小時交易量監控系統                      ║
║        Stock Half-Hourly Volume Monitor                 ║
║        (美股 + 台股)                                  ║
║                                                       ║
╚═══════════════════════════════════════════════════════╝
        """)
    except:
        pass
    
    monitor = StockMonitor()
    
    if args.once:
        # 立即執行一次並退出，不受交易時間限制
        logger.info("Running stock monitor once (--once mode)...")
        monitor.run_monitor()
        logger.info("Done.")
    else:
        # 預設運行每半小時監控模式
        monitor.run_half_hourly()


if __name__ == "__main__":
    main()

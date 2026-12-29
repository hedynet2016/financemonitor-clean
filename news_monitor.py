#!/usr/bin/env python3
"""
新闻监控工具 - 每日热门文章监控
News Monitor - Daily Popular Articles Tracker
"""

import feedparser
import requests
from datetime import datetime, timedelta
import time
import json
import logging
import hashlib
import re as _re
import math
import urllib.parse
import xml.etree.ElementTree as ET
from typing import List, Dict, Tuple, Optional
from zoneinfo import ZoneInfo

# ── Patch yfinance cache directory (must be before yfinance import) ──
import os as _os
import tempfile as _tempfile
_YF_SAFE_CACHE = _os.path.join(_tempfile.gettempdir(), 'yfinance_sandbox')
_os.makedirs(_YF_SAFE_CACHE, exist_ok=True)
_os.environ['YF_CACHE_DIR'] = _YF_SAFE_CACHE
try:
    import appdirs as _ad
    _ad.user_cache_dir = lambda: _YF_SAFE_CACHE
except ImportError:
    pass

import yfinance as yf

# Directly override yfinance cache class attributes (belt-and-suspenders)
import yfinance.cache as _yf_cache
_yf_cache._CookieDBManager._cache_dir = _YF_SAFE_CACHE
_yf_cache._TzDBManager._cache_dir = _YF_SAFE_CACHE
_yf_cache._ISINDBManager._cache_dir = _YF_SAFE_CACHE
from deep_translator import GoogleTranslator
from notification_sender import NotificationSender
import html
from bs4 import BeautifulSoup

# 早上 8 點財經新聞取材來源(已實測可用):
#   媒體:CNBC、Wall Street Journal、Bloomberg、MarketWatch、Financial Times、Yahoo Finance
#   投資分析:Seeking Alpha
#   科技媒體:科技新報 TechNews(繁體中文 RSS)、Digitimes(中文科技產業 RSS)
#   總經數據:MacroMicro 財經M平方(繁體中文 RSS,含行情快報/總經解讀)
#   官方經濟數據:美國勞工部(BLS) - CPI、PPI、非農就業、失業率(公開 API)
#   注:Reuters/Morningstar/Schwab 公開 RSS 已失效,已替換為同等級可用來源
# 另附名人交易揭露、SEC 官方 13F 持倉

# 配置日誌
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('news_monitor.log', encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════════
# 財經行事曆資料表（2027 年官方已公布日程 + 財報預估日；已清除 2026 年過期條目）
# - [2026-12-25 年度更新] 滾動至 2027 年，清除所有已過期的 2026 年條目；
#   依聯準會 2026-11-12 修訂版 2027 日程更新 FOMC：
#   · 10/26-27 改為「貨幣政策策略會議」，不進行利率投票、不發布政策聲明
#   · 年末利率決議由 12/7-8 提前至 11/16-17（台北 11/18 03:00，含 SEP）
#   · 全年 7 次利率決議：1/27、3/17、4/28、6/9、7/28、9/15、11/17（美東）
# - FOMC / CPI / 非農就業：來源 Federal Reserve & BLS 官方 2027 年度日程
#   · FOMC 2027 修訂暫定日程（2026-11-12 新聞稿，取代 2025-09-05 初步版）：
#     https://www.federalreserve.gov/newsevents/pressreleases/monetary20261112a.htm
#     https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
#   · CPI 2027 公布日程：https://www.bls.gov/schedule/news_release/cpi.htm
#   · 非農就業 2027 公布日程：https://www.bls.gov/schedule/news_release/empsit.htm
# - **時間標示一律為台灣時間（Asia/Taipei, UTC+8）**
#   原始美東時間換算：CPI/非農 08:30 ET → 台北 20:30（夏令）／21:30（冬令）
#                     FOMC 決議 14:00 ET → 台北隔日 02:00（夏令）／03:00（冬令）
#   FOMC 跨日者，date 已調整為「台北時間對應日期」
#   2027 年美國夏令時間：3/14 起（EDT）、11/7 止（EST）
# - 財報日期為「預估值」，實際日期以各公司 IR 公告為準，建議每季校準一次
# - SpaceX 於 2026/6/12 在納斯達克上市（代碼 SPCX），已列入財報追蹤
# - Anthropic 於 2026/11/19 在納斯達克上市（代碼 ANT），已列入財報追蹤
# - 每年 12/25 前後需更新此資料表（官方行事曆通常在年底前公布下年度日程）
#   fetch_financial_calendar() 僅取未來 N 天，資料表須維持至少未來 12 個月覆蓋
# ══════════════════════════════════════════════════════════════════════
FINANCIAL_CALENDAR = [  # 年度滾動資料表（年份無關命名，每年 12/25 前後滾動更新）
    # ── 聯準會 FOMC 利率決議（2027 全年，依 2026-11-12 修訂日程）────
    {'date': '2027-01-28', 'category': 'FOMC',  'title': '聯準會 FOMC 利率決議', 'note': '台北時間 03:00 公布'},
    {'date': '2027-03-18', 'category': 'FOMC',  'title': '聯準會 FOMC 利率決議', 'note': '台北時間 02:00 公布（含 SEP 點陣圖）'},
    {'date': '2027-04-29', 'category': 'FOMC',  'title': '聯準會 FOMC 利率決議', 'note': '台北時間 02:00 公布'},
    {'date': '2027-06-10', 'category': 'FOMC',  'title': '聯準會 FOMC 利率決議', 'note': '台北時間 02:00 公布（含 SEP 點陣圖）'},
    {'date': '2027-07-29', 'category': 'FOMC',  'title': '聯準會 FOMC 利率決議', 'note': '台北時間 02:00 公布'},
    {'date': '2027-09-16', 'category': 'FOMC',  'title': '聯準會 FOMC 利率決議', 'note': '台北時間 02:00 公布（含 SEP 點陣圖）'},
    {'date': '2027-11-18', 'category': 'FOMC',  'title': '聯準會 FOMC 利率決議', 'note': '台北時間 03:00 公布（含 SEP 點陣圖）'},
    # ── 美國 CPI 物價指數（BLS，2027 全年）────────────────────────
    {'date': '2027-01-13', 'category': 'CPI',   'title': '美國 12 月 CPI 物價指數', 'note': '台北時間 21:30 公布'},
    {'date': '2027-02-11', 'category': 'CPI',   'title': '美國 1 月 CPI 物價指數', 'note': '台北時間 21:30 公布'},
    {'date': '2027-03-10', 'category': 'CPI',   'title': '美國 2 月 CPI 物價指數', 'note': '台北時間 21:30 公布'},
    {'date': '2027-04-13', 'category': 'CPI',   'title': '美國 3 月 CPI 物價指數', 'note': '台北時間 20:30 公布'},
    {'date': '2027-05-12', 'category': 'CPI',   'title': '美國 4 月 CPI 物價指數', 'note': '台北時間 20:30 公布'},
    {'date': '2027-06-10', 'category': 'CPI',   'title': '美國 5 月 CPI 物價指數', 'note': '台北時間 20:30 公布'},
    {'date': '2027-07-14', 'category': 'CPI',   'title': '美國 6 月 CPI 物價指數', 'note': '台北時間 20:30 公布'},
    {'date': '2027-08-11', 'category': 'CPI',   'title': '美國 7 月 CPI 物價指數', 'note': '台北時間 20:30 公布'},
    {'date': '2027-09-14', 'category': 'CPI',   'title': '美國 8 月 CPI 物價指數', 'note': '台北時間 20:30 公布'},
    {'date': '2027-10-14', 'category': 'CPI',   'title': '美國 9 月 CPI 物價指數', 'note': '台北時間 20:30 公布'},
    {'date': '2027-11-10', 'category': 'CPI',   'title': '美國 10 月 CPI 物價指數', 'note': '台北時間 21:30 公布'},
    {'date': '2027-12-10', 'category': 'CPI',   'title': '美國 11 月 CPI 物價指數', 'note': '台北時間 21:30 公布'},
    # ── 非農就業報告（Employment Situation，BLS，2027 全年）───────
    {'date': '2027-01-08', 'category': '非農就業', 'title': '美國 12 月非農就業報告', 'note': '台北時間 21:30 公布'},
    {'date': '2027-02-05', 'category': '非農就業', 'title': '美國 1 月非農就業報告', 'note': '台北時間 21:30 公布'},
    {'date': '2027-03-05', 'category': '非農就業', 'title': '美國 2 月非農就業報告', 'note': '台北時間 21:30 公布'},
    {'date': '2027-04-02', 'category': '非農就業', 'title': '美國 3 月非農就業報告', 'note': '台北時間 20:30 公布'},
    {'date': '2027-05-07', 'category': '非農就業', 'title': '美國 4 月非農就業報告', 'note': '台北時間 20:30 公布'},
    {'date': '2027-06-04', 'category': '非農就業', 'title': '美國 5 月非農就業報告', 'note': '台北時間 20:30 公布'},
    {'date': '2027-07-02', 'category': '非農就業', 'title': '美國 6 月非農就業報告', 'note': '台北時間 20:30 公布'},
    {'date': '2027-08-06', 'category': '非農就業', 'title': '美國 7 月非農就業報告', 'note': '台北時間 20:30 公布'},
    {'date': '2027-09-03', 'category': '非農就業', 'title': '美國 8 月非農就業報告', 'note': '台北時間 20:30 公布'},
    {'date': '2027-10-08', 'category': '非農就業', 'title': '美國 9 月非農就業報告', 'note': '台北時間 20:30 公布'},
    {'date': '2027-11-05', 'category': '非農就業', 'title': '美國 10 月非農就業報告', 'note': '台北時間 20:30 公布'},
    {'date': '2027-12-03', 'category': '非農就業', 'title': '美國 11 月非農就業報告', 'note': '台北時間 21:30 公布'},
    # ── 追蹤公司財報（預估日，2027 年初；SPCX 2026-06-12、ANT 2026-11-19
    #    已上市，日期為預估值，以公司 IR 公告為準）────────────────────
    {'date': '2027-01-14', 'category': '財報', 'title': 'TSMC 台積電 Q4 財報', 'ticker': 'TSM',  'note': '預估日（官方法說會）'},
    {'date': '2027-01-27', 'category': '財報', 'title': 'MICROSOFT FY2027 Q2 財報', 'ticker': 'MSFT', 'note': '預估日'},
    {'date': '2027-01-27', 'category': '財報', 'title': 'TESLA Q4 財報', 'ticker': 'TSLA', 'note': '預估日'},
    {'date': '2027-02-03', 'category': '財報', 'title': 'GOOGLE (Alphabet) Q4 財報', 'ticker': 'GOOGL', 'note': '預估日'},
    {'date': '2027-02-05', 'category': '財報', 'title': 'AMAZON Q4 財報', 'ticker': 'AMZN', 'note': '預估日'},
    {'date': '2027-02-24', 'category': '財報', 'title': 'ANTHROPIC Q4 財報（上市後首次）', 'ticker': 'ANT', 'note': '預估日'},
    {'date': '2027-02-24', 'category': '財報', 'title': 'NVIDIA FY2027 Q4 財報', 'ticker': 'NVDA', 'note': '預估日'},
    {'date': '2027-02-25', 'category': '財報', 'title': 'SPACEX Q4 財報', 'ticker': 'SPCX', 'note': '預估日'},
    {'date': '2027-03-03', 'category': '財報', 'title': 'AVGO 博通 FY2027 Q1 財報', 'ticker': 'AVGO', 'note': '預估日'},
    # ── 次年銜接（2028 年 1 月 FOMC，避免跨年後行事曆斷檔）──────────
    {'date': '2028-01-27', 'category': 'FOMC',  'title': '聯準會 FOMC 利率決議', 'note': '台北時間 03:00 公布'},
]

# 星期中文對照（datetime.weekday(): 0=Monday）
_WEEKDAY_ZH = ['一', '二', '三', '四', '五', '六', '日']

# ── [2026-12-15] SemiAnalysis 免費文章：07:00／08:00 各新聞區塊的共用來源 ──
# 以「來源」身份加入各區塊既有抓取／關鍵字過濾流程，不使用額外附掛小節。
SEMIANALYSIS_FEED_URL = 'https://semianalysis.substack.com/feed'
SEMIANALYSIS_MAX_AGE_DAYS = 7      # 僅收錄近 7 天免費文章

# ── [2026-12-22] ICT/AI 活動推播（每日 14:00）過濾關鍵字與共同條件 ────
# ACCUPASS 活動通與活動行 Huodongxing 共用：搜尋詞＋標題必須命中任一。
# 提為模組常數，讓 /tasks 直接讀取實際值，避免說明與程式碼不同步。
# [2026-12-22 二次] 新增 n8n / Muse / Chatgpt；天數條件 90→30、14→7。
ICT_EVENT_KEYWORDS = ['AI', 'Openclaw', 'Hermes', 'Gemini', 'Claude',
                      'n8n', 'Muse', 'Chatgpt']
ICT_EVENT_MAX_AGE_DAYS = 30     # 僅保留未來 30 天內的活動（原 90 天）
ICT_EVENT_DEDUP_DAYS = 7       # 同一活動連續推播 7 天後不再納入（原 14 天）
ICT_EVENT_MAX_ITEMS = 30       # 推播／快取最多 30 筆
# Allevents.in 不以關鍵字過濾標題，改由網址分類限定（台北攝影活動）
ALLEVENTS_URL = 'https://allevents.in/taipei/photography'


class NewsMonitor:
    """新闻监控类"""
    
    def __init__(self, config_file: str = 'config.json'):
        """初始化监控器"""
        self.config = self.load_config(config_file)
        self.notification_sender = NotificationSender(self.config)
        self.news_config = self.config.get('news', {})
        self.timezone = self.news_config.get('timezone', 'US/Eastern')
        
        # 新闻源配置 - 早上8點:主要財經媒體 + 投資研究機構
        # ✅ 以下 URL 均經過實際測試可正常存取
        self.news_sources = [
            {
                'name': 'CNBC',
                'rss_url': 'https://www.cnbc.com/id/10000664/device/rss/rss.html',
                'base_url': 'https://www.cnbc.com'
            },
            {
                'name': 'Wall Street Journal',
                'rss_url': 'https://feeds.a.dj.com/rss/RSSMarketsMain.xml',
                'base_url': 'https://www.wsj.com'
            },
            {
                # Reuters RSS 已停用公開 feed,改用 Bloomberg(同等級媒體)
                'name': 'Bloomberg',
                'rss_url': 'https://feeds.bloomberg.com/markets/news.rss',
                'base_url': 'https://www.bloomberg.com'
            },
            {
                # MarketWatch:道瓊旗下,與 WSJ 同集團,提供市場快訊
                'name': 'MarketWatch',
                'rss_url': 'https://feeds.marketwatch.com/marketwatch/topstories/',
                'base_url': 'https://www.marketwatch.com'
            },
            {
                # Yahoo Finance:涵蓋廣,常轉載 Reuters/AP 財經電訊
                'name': 'Yahoo Finance',
                'rss_url': 'https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EGSPC&region=US&lang=en-US',
                # [2026-11-09] finance.yahoo.com/rss/topstories 已 404，改用 feeds headline 端點
                'base_url': 'https://finance.yahoo.com'
            },
            {
                # Financial Times:歐洲最重要財經媒體
                'name': 'Financial Times',
                'rss_url': 'https://www.ft.com/rss/home/uk',
                'base_url': 'https://www.ft.com'
            },
            {
                'name': 'Seeking Alpha',
                'rss_url': 'https://seekingalpha.com/feed.xml',
                'base_url': 'https://seekingalpha.com'
            },
            {
                # 科技新報:台灣繁體中文科技財經媒體,報導半導體/AI/供應鏈/財報
                'name': '科技新報 TechNews',
                'rss_url': 'https://technews.tw/feed/',
                'base_url': 'https://technews.tw'
            },
            {
                # MacroMicro 財經M平方:台灣最大總經數據平台,同時提供繁體中文新聞分析
                # RSS 涵蓋行情快報、總經解讀、圖表分析等深度內容
                'name': 'MacroMicro 財經M平方',
                'rss_url': 'https://www.macromicro.me/feed',
                'base_url': 'https://www.macromicro.me'
            },
            {
                # Digitimes:台灣專業科技產業媒體,涵蓋半導體/AI/供應鏈/IC設計/製造
                # 使用 gb-www 中文 RSS(標題為繁/簡體中文,無需翻譯)
                # 免費 RSS 可抓標題摘要,全文需訂閱
                'name': 'Digitimes 科技媒體',
                'rss_url': 'https://gb-www.digitimes.com.tw/tech/rss/xml/xmlrss_10_0_cn.xml',
                'base_url': 'https://www.digitimes.com'
            },
        ]
        
        # 初始化翻译器
        self.translator = GoogleTranslator(source='auto', target='zh-TW')
        
        logger.info(f"NewsMonitor initialized with {len(self.news_sources)} sources")

        # ── 名人金融交易監控 ──────────────────────────────────────────────
        # 結構:{'name': 顯示名稱, 'keywords': [搜尋關鍵字], 'category': 分類}
        # 比對順序即下方清單順序（先命中者勝），因此「川普本人」的裸關鍵字 'trump'
        # 必須放在家族成員之後，否則會把所有家族成員新聞都算成川普本人。
        self.vip_targets = [
            # 川普家族
            {'name': 'Donald Trump Jr',  'keywords': ['donald trump jr', 'trump jr'],      'category': '川普家族'},
            {'name': 'Eric Trump',        'keywords': ['eric trump'],                        'category': '川普家族'},
            {'name': 'Ivanka Trump',      'keywords': ['ivanka trump', 'ivanka'],            'category': '川普家族'},
            {'name': 'Jared Kushner',     'keywords': ['jared kushner', 'kushner'],          'category': '川普家族'},
            {'name': 'Barron Trump',      'keywords': ['barron trump'],                      'category': '川普家族'},
            {'name': 'Lara Trump',        'keywords': ['lara trump'],                        'category': '川普家族'},
            # 裴洛西夫婦
            {'name': 'Nancy Pelosi',      'keywords': ['nancy pelosi', 'pelosi'],            'category': '裴洛西夫婦'},
            {'name': 'Paul Pelosi',       'keywords': ['paul pelosi'],                       'category': '裴洛西夫婦'},
            # 國會交易大戶（2026-10-12 新增）
            {'name': 'Marjorie Taylor Greene', 'keywords': ['marjorie taylor greene'],       'category': '國會交易'},
            {'name': 'Ro Khanna',         'keywords': ['ro khanna'],                          'category': '國會交易'},
            {'name': 'Josh Gottheimer',   'keywords': ['josh gottheimer', 'gottheimer'],      'category': '國會交易'},
            {'name': 'Tommy Tuberville',  'keywords': ['tommy tuberville', 'tuberville'],     'category': '國會交易'},
            {'name': 'Mark Green',        'keywords': ['rep. mark green', 'representative mark green'], 'category': '國會交易'},
            {'name': 'Bill Hagerty',      'keywords': ['bill hagerty', 'senator hagerty'],    'category': '國會交易'},
            # 科技名人
            {'name': 'Elon Musk',         'keywords': ['elon musk', 'musk'],                 'category': '科技名人'},
            {'name': 'Bill Gates',        'keywords': ['bill gates', 'gates foundation'],    'category': '科技名人'},
            {'name': 'Peter Thiel',       'keywords': ['peter thiel', 'thiel'],              'category': '科技名人'},
            {'name': 'Jeff Bezos',        'keywords': ['jeff bezos', 'bezos'],               'category': '科技名人'},
            {'name': 'Mark Zuckerberg',   'keywords': ['mark zuckerberg', 'zuckerberg'],     'category': '科技名人'},
            {'name': 'Tim Cook',          'keywords': ['tim cook'],                          'category': '科技名人'},
            {'name': 'Jensen Huang',      'keywords': ['jensen huang'],                      'category': '科技名人'},
            # 政商名人（2026-10-12 新增）
            {'name': 'Jamie Dimon',       'keywords': ['jamie dimon', 'dimon'],              'category': '政商名人'},
            {'name': 'Larry Fink',        'keywords': ['larry fink'],                        'category': '政商名人'},
            {'name': 'Bill Ackman',       'keywords': ['bill ackman', 'ackman'],             'category': '政商名人'},
            {'name': 'Stanley Druckenmiller', 'keywords': ['druckenmiller'],                 'category': '政商名人'},
            {'name': 'Michael Bloomberg', 'keywords': ['michael bloomberg'],                 'category': '政商名人'},
            # 創投 / 投資名人
            {'name': 'Warren Buffett',    'keywords': ['warren buffett', 'buffett', 'berkshire hathaway'], 'category': '投資大師'},
            {'name': 'Charlie Munger',    'keywords': ['charlie munger', 'munger'],          'category': '投資大師'},
            {'name': 'Michael Burry',     'keywords': ['michael burry', 'burry'],            'category': '投資大師'},
            {'name': 'Cathie Wood',       'keywords': ['cathie wood', 'ark invest'],         'category': '投資大師'},
            {'name': 'Ray Dalio',         'keywords': ['ray dalio', 'bridgewater'],          'category': '投資大師'},
            {'name': 'George Soros',      'keywords': ['george soros', 'soros'],             'category': '投資大師'},
            # 美國總統川普本人（務必置於最後，見上方說明）
            {'name': 'Donald Trump',      'keywords': ['donald trump', 'president trump', 'trump'], 'category': '川普家族'},
        ]

        # ── Google News 查詢式來源（2026-10-12 新增）────────────────────────
        # 原本只掃一般市場頭條 RSS，名人交易為低頻事件，命中率趨近 0；
        # 改用查詢式來源可直接撈到特定名人的交易揭露報導（實測單查詢可回 100 筆）。
        # 每組一個查詢，6 組共約 6~10 秒。
        self.vip_news_queries = [
            ('川普家族',
             '("Donald Trump" OR "Trump Jr" OR "Eric Trump" OR "Ivanka Trump" OR "Jared Kushner") '
             '(stock OR shares OR trade OR disclosure OR portfolio)'),
            ('裴洛西夫婦',
             '("Nancy Pelosi" OR "Paul Pelosi") (stock OR shares OR trade OR disclosure)'),
            ('國會交易',
             '("Marjorie Taylor Greene" OR "Ro Khanna" OR "Josh Gottheimer" OR "Tommy Tuberville" '
             'OR "Mark Green" OR "Bill Hagerty") (stock OR shares OR trade OR disclosure)'),
            ('科技名人',
             '("Elon Musk" OR "Jensen Huang" OR "Tim Cook" OR "Mark Zuckerberg" OR "Jeff Bezos" '
             'OR "Bill Gates" OR "Peter Thiel") (stock OR shares OR buys OR sells OR stake)'),
            ('投資大師',
             '("Warren Buffett" OR "Michael Burry" OR "Cathie Wood" OR "Ray Dalio" OR "George Soros") '
             '(stock OR shares OR buys OR sells OR stake)'),
            ('政商名人',
             '("Jamie Dimon" OR "Larry Fink" OR "Bill Ackman" OR "Stanley Druckenmiller" '
             'OR "Michael Bloomberg") (stock OR shares OR buys OR sells)'),
        ]

        # 名人交易新聞只保留近 N 天（查詢式來源會回大量舊聞，必須限窗）
        self.vip_max_age_days = 7
        # 每位名人最多顯示筆數（避免單一人物如 Cathie Wood 洗版）
        self.vip_max_per_person = 3

        # ── 13F 官方申報監控機構清單 ─────────────────────────────────────
        # 結構:{'name': 顯示名稱, 'cik': SEC CIK號, 'category': 分類,
        #        'display_name': 中文簡稱, 'keywords': [RSS新聞搜尋關鍵字]}
        # CIK 編號:SEC EDGAR 唯一識別碼
        self.institutions_13f = [
            # 投資大師 / 對沖基金
            {
                'name': 'Berkshire Hathaway (Buffett)',
                'cik': '0001067983', 'category': '投資大師', 'display_name': '巴菲特/波克夏',
                'keywords': ['berkshire hathaway', 'warren buffett', 'buffett', 'berkshire'],
            },
            {
                'name': 'Soros Fund Management',
                'cik': '0001029730', 'category': '投資大師', 'display_name': '索羅斯基金',
                'keywords': ['soros fund', 'george soros', 'soros'],
            },
            {
                'name': 'Bridgewater Associates',
                'cik': '0001350694', 'category': '投資大師', 'display_name': '橋水基金(達里奧)',
                'keywords': ['bridgewater', 'ray dalio', 'dalio'],
            },
            {
                'name': 'Scion Asset Management (Burry)',
                'cik': '0001649339', 'category': '投資大師', 'display_name': '巴瑞/Scion',
                'keywords': ['michael burry', 'burry', 'scion asset'],
            },
            {
                'name': 'ARK Investment Management',
                'cik': '0001697748', 'category': '投資大師', 'display_name': '凱西·伍德/ARK',
                'keywords': ['cathie wood', 'ark invest', 'ark innovation', 'cathie'],
            },
            # 主要科技公司大股東 / 家族辦公室
            {
                'name': 'Bill & Melinda Gates Foundation Trust',
                'cik': '0001166559', 'category': '科技名人', 'display_name': '蓋茲基金會',
                'keywords': ['bill gates', 'gates foundation', 'melinda gates'],
            },
            # 大型機構(流動性指標)
            {
                'name': 'Pershing Square Capital (Ackman)',
                'cik': '0001336528', 'category': '投資大師', 'display_name': '艾克曼/Pershing',
                'keywords': ['bill ackman', 'ackman', 'pershing square'],
            },
            {
                'name': 'Duquesne Family Office (Druckenmiller)',
                'cik': '0001536411', 'category': '投資大師', 'display_name': 'Druckenmiller',
                'keywords': ['druckenmiller', 'stanley druckenmiller', 'duquesne'],
            },
            # 主權基金(Sovereign Wealth Funds,皆有向 SEC 申報 13F-HR)
            {
                'name': 'Norges Bank (Norway GPFG)',
                'cik': '0001374170', 'category': '主權基金', 'display_name': '挪威主權基金(Norges Bank)',
                'keywords': ['norges bank', 'norway sovereign', 'norwegian sovereign',
                             'government pension fund global', 'norway wealth fund', 'nbim'],
            },
            {
                'name': 'Temasek Holdings (Private) Ltd',
                'cik': '0001021944', 'category': '主權基金', 'display_name': '新加坡淡馬錫',
                'keywords': ['temasek'],
            },
        ]
        # ── 13F 持倉公司英文名稱 → 中文對照表 ──────────────────────────
        # SEC 13F 的 nameOfIssuer 欄位為英文大寫縮寫,此處提供中文標準譯名
        # key 使用小寫以方便比對(比對時統一 .lower().strip())
        self.company_name_zh: Dict[str, str] = {
            # 科技股
            'apple inc':                    '蘋果',
            'apple':                        '蘋果',
            'microsoft corp':               '微軟',
            'microsoft corporation':        '微軟',
            'microsoft':                    '微軟',
            'amazon com inc':               '亞馬遜',
            'amazon.com inc':               '亞馬遜',
            'amazon':                       '亞馬遜',
            'alphabet inc':                 'Alphabet (Google)',
            'alphabet inc cl a':            'Alphabet A (Google)',
            'alphabet inc cl c':            'Alphabet C (Google)',
            'alphabet':                     'Alphabet (Google)',
            'meta platforms inc':           'Meta (臉書)',
            'meta platforms inc cl a':      'Meta (臉書)',
            'meta platforms':               'Meta (臉書)',
            'facebook inc':                 'Meta (臉書)',
            'nvidia corp':                  '輝達 NVIDIA',
            'nvidia':                       '輝達 NVIDIA',
            'tesla inc':                    '特斯拉',
            'tesla':                        '特斯拉',
            'netflix inc':                  'Netflix',
            'netflix':                      'Netflix',
            'salesforce inc':               'Salesforce',
            'salesforce.com inc':           'Salesforce',
            'oracle corp':                  'Oracle',
            'oracle':                       'Oracle',
            'intel corp':                   '英特爾',
            'intel':                        '英特爾',
            'advanced micro devices':       'AMD',
            'amd':                          'AMD',
            'broadcom inc':                 '博通',
            'broadcom':                     '博通',
            'qualcomm inc':                 '高通',
            'qualcomm':                     '高通',
            'taiwan semiconductor':         '台積電 TSMC',
            'taiwan semiconductor mfg':     '台積電 TSMC',
            'tsmc':                         '台積電 TSMC',
            'alibaba group':                '阿里巴巴',
            'alibaba':                      '阿里巴巴',
            'tencent':                      '騰訊',
            'baidu inc':                    '百度',
            'shopify inc':                  'Shopify',
            'snowflake inc':                'Snowflake',
            'palantir technologies':        'Palantir',
            'uber technologies':            'Uber',
            'airbnb inc':                   'Airbnb',
            'crowdstrike holdings':         'CrowdStrike',
            # 金融股
            'jpmorgan chase':               '摩根大通',
            'jpmorgan chase & co':          '摩根大通',
            'jp morgan':                    '摩根大通',
            'bank of america':              '美國銀行',
            'bank of america corp':         '美國銀行',
            'wells fargo':                  '富國銀行',
            'wells fargo & co':             '富國銀行',
            'goldman sachs':                '高盛',
            'goldman sachs group':          '高盛',
            'morgan stanley':               '摩根士丹利',
            'citigroup inc':                '花旗集團',
            'citigroup':                    '花旗集團',
            'american express':             '美國運通',
            'american express co':          '美國運通',
            'visa inc':                     'Visa',
            'mastercard inc':               'Mastercard',
            'mastercard':                   'Mastercard',
            'berkshire hathaway':           '波克夏·哈薩威',
            'berkshire hathaway inc':       '波克夏·哈薩威',
            'charles schwab':               '嘉信理財',
            # 消費 / 零售
            'walmart inc':                  '沃爾瑪',
            'walmart':                      '沃爾瑪',
            'costco wholesale':             'Costco',
            'costco wholesale corp':        'Costco',
            'home depot inc':               '家得寶',
            'home depot':                   '家得寶',
            'mcdonalds corp':               '麥當勞',
            'nike inc':                     '耐吉 Nike',
            'starbucks corp':               '星巴克',
            'coca cola co':                 '可口可樂',
            'coca-cola co':                 '可口可樂',
            'pepsi':                        '百事可樂',
            'pepsico inc':                  '百事可樂',
            # 醫療 / 生技
            'johnson & johnson':            '嬌生',
            'unitedhealth group':           '聯合健康',
            'eli lilly':                    '禮來製藥',
            'eli lilly & co':               '禮來製藥',
            'pfizer inc':                   '輝瑞',
            'pfizer':                       '輝瑞',
            'abbvie inc':                   'AbbVie',
            'merck & co':                   '默克',
            'novo nordisk':                 '諾和諾德',
            # 能源
            'exxon mobil':                  '埃克森美孚',
            'exxon mobil corp':             '埃克森美孚',
            'chevron corp':                 '雪佛龍',
            'chevron':                      '雪佛龍',
            # ETF / 基金
            'spdr s&p 500':                 'SPY ETF (S&P500)',
            'spdr':                         'SPDR ETF',
            'invesco qqq':                  'QQQ ETF (那斯達克)',
            'ishares':                      'iShares ETF',
            'vanguard':                     '先鋒基金 ETF',
        }

        # 13F 數據快取(避免每次都重新爬取,兩小時過期)
        self._13f_cache: Dict = {}
        self._13f_cache_time: Optional[datetime] = None
        self._13f_cache_ttl_hours: int = 6  # 13F 數據每季度更新一次,快取6小時

        # ── 已移除的區塊（2026-09-18 使用者要求取消）───────────────────
        # ⑦ SEC Form 4 高管持股異動（官方申報 + 媒體報導）
        #   → 原 self.form4_companies / form4_titles_whitelist /
        #     _form4_cache* / _form4_sent 及 fetch_form4_* / _format_form4_* 已刪除
        # 選擇權 Call/Put 交易量排行（美股看多/看空 Top10）
        #   → 原 self.options_tickers 及 get_options_ranking /
        #     _format_options_section 已刪除

        # ── IPO 訊息監控 ────────────────────────────────────────────
        # 來源:CNBC / WSJ / Bloomberg / MarketWatch / FT / Seeking Alpha
        # IPO 已發送記錄(7日去重):key = 標題 hash
        self._ipo_sent: Dict[str, datetime] = {}
        # IPO 快取(12 小時)
        self._ipo_cache: List[Dict] = []
        self._ipo_cache_time: Optional[datetime] = None
        self._ipo_cache_ttl_hours: int = 12

        # ── 美股財報公布監控(科技七巨頭)─────────────────────────────
        # 來源:CNBC / WSJ / Bloomberg / MarketWatch / FT / Seeking Alpha
        # 7日內同一標題不重複推播
        self._earnings_sent: Dict[str, datetime] = {}
        # 財報快取(12 小時)
        self._earnings_cache: List[Dict] = []
        self._earnings_cache_time: Optional[datetime] = None
        self._earnings_cache_ttl_hours: int = 12
        # 科技七巨頭公司名稱對照表(用於財報關鍵字過濾)
        # [2026-11-20] 新增追蹤對象 SPCX(SpaceX，2026-06-12 上市) 與
        # ANT(Anthropic，2026-11-19 上市)，追蹤其正式財報與媒體財務報導
        self.magnificent7 = {
            'AAPL': {'name': 'Apple', 'zh': '蘋果'},
            'MSFT': {'name': 'Microsoft', 'zh': '微軟'},
            'GOOGL': {'name': 'Alphabet', 'zh': '谷歌'},
            'GOOG': {'name': 'Alphabet', 'zh': '谷歌'},
            'AMZN': {'name': 'Amazon', 'zh': '亞馬遜'},
            'NVDA': {'name': 'NVIDIA', 'zh': '輝達'},
            'META': {'name': 'Meta', 'zh': 'Meta'},
            'TSLA': {'name': 'Tesla', 'zh': '特斯拉'},
            # [2026-11-20] 已上市追蹤對象：SPCX 可安全加入代碼匹配；
            # ANT 裸代碼仍易誤中（want/plant/contract），僅用公司名匹配
            'SPCX': {'name': 'SpaceX', 'zh': 'SpaceX',
                     'patterns': ['spacex', 'spcx']},
            'ANT':  {'name': 'Anthropic', 'zh': 'Anthropic',
                     'patterns': ['anthropic']},
        }

        # ── AI 動能觀察:AI 資本支出 & Token 需求變化 ────────────────────
        # 來源:與熱門財經新聞相同媒體(CNBC/WSJ/Bloomberg/MarketWatch/FT/Yahoo Finance/Seeking Alpha/科技新報/MacroMicro/Digitimes)
        # 追蹤企業:台積電 + AVGO/CRWV/AMZN/MSFT/GOOGL/NVDA/LITE
        # 7日內同一標題不重複推播,文章發布超過一週則不再顯示
        self._ai_momentum_sent: Dict[str, datetime] = {}
        self._ai_momentum_cache: List[Dict] = []
        self._ai_momentum_cache_time: Optional[datetime] = None
        self._ai_momentum_cache_ttl_hours: int = 12
        # ── [2026-12-15] SemiAnalysis 免費文章共用快取（07:00/08:00 各新聞區塊共用）──
        self._sa_cache: List[Dict] = []
        self._sa_cache_time: Optional[datetime] = None
        self._sa_cache_ttl_minutes: int = 30
        self._sa_articles: List[Dict] = []   # 過期/失敗時的回退資料
        # AI 動能觀察追蹤企業(英文/中文關鍵字用於 RSS 匹配)
        self.ai_momentum_companies = {
            'TSMC':  {'name': 'TSMC',             'zh': '台積電',     'patterns': ['tsmc', 'taiwan semiconductor', '台積電', '台積']},
            'AVGO':  {'name': 'Broadcom',          'zh': '博通',       'patterns': ['avgo', 'broadcom', '博通']},
            'CRWV':  {'name': 'CoreWeave',         'zh': 'CoreWeave',  'patterns': ['crwv', 'coreweave']},
            'AMZN':  {'name': 'Amazon',            'zh': '亞馬遜',     'patterns': ['amzn', 'amazon', 'aws', '亞馬遜']},
            'MSFT':  {'name': 'Microsoft',         'zh': '微軟',       'patterns': ['msft', 'microsoft', 'azure', '微軟']},
            'GOOGL': {'name': 'Alphabet',          'zh': '谷歌',       'patterns': ['googl', 'google', 'alphabet', 'gemini', '谷歌', 'google cloud']},
            'NVDA':  {'name': 'NVIDIA',            'zh': '輝達',       'patterns': ['nvda', 'nvidia', '輝達', '黑威爾', 'blackwell', 'h100', 'h200', 'gb200']},
            'LITE':  {'name': 'Lumentum',          'zh': 'Lumentum',   'patterns': ['lite', 'lumentum']},
            # [2026-11-20] 新增追蹤對象：SpaceX（2026-06-12 上市）與
            # Anthropic（2026-11-19 上市）
            # 以公司名/產品名匹配（'claude' 為 Anthropic 專屬產品名）
            'SPCX':  {'name': 'SpaceX',            'zh': 'SpaceX',     'patterns': ['spacex', 'starship', 'starlink']},
            'ANT':   {'name': 'Anthropic',         'zh': 'Anthropic',  'patterns': ['anthropic', 'claude']},
        }
        # AI 資本支出 & Token 需求相關關鍵字(英文+中文)
        self.ai_momentum_keywords = [
            # AI 資本支出 (capex)
            'capex', 'capital expenditure', 'capital spending', 'ai investment',
            'ai spending', 'data center spending', 'data center investment',
            'infrastructure spending', 'gpu spending', 'ai infrastructure',
            'ai buildout', 'compute capacity', 'ai capacity',
            # Token 需求
            'token demand', 'token usage', 'token consumption', 'api calls',
            'inference demand', 'inference cost', 'token pricing',
            'ai workload', 'ai workload growth', 'compute demand',
            # 財報 / 指引中的 AI 相關
            'ai revenue', 'ai guidance', 'ai outlook', 'ai growth',
            'ai monetization', 'ai adoption', 'ai deployment',
            # 中文關鍵字
            '資本支出', 'AI 投資', 'AI 基礎建設', '資料中心', '算力',
            'AI 算力', '推論需求', 'AI 需求', 'AI 營收', 'AI 貨幣化',
            'AI 資本', '光通訊', '矽光子', 'AI 晶片',
        ]

        # ── 美國勞工部(BLS) 經濟指標快取 ──────────────────────────────
        # 使用 BLS 公開 API v1(無需 Key),每次呼叫取最近一期發布值
        # 快取 12 小時避免頻繁呼叫
        self._bls_cache: List[Dict] = []
        self._bls_cache_time: Optional[datetime] = None
        self._bls_cache_ttl_hours: int = 12
        # 已推播記錄(7日去重):key = series_id + period(如 "CUUR0000SA0_2025M04")
        self._bls_sent: Dict[str, datetime] = {}

        # BLS 監控系列清單(v1 公開 API,無需 Key)
        self.bls_series = [
            {
                'series_id': 'CUUR0000SA0',
                'name_zh':   '消費者物價指數 CPI(全部項目)',
                'name_en':   'CPI-U All Items',
                'unit':      '指數',
                'category':  '通膨',
            },
            {
                'series_id': 'CUUR0000SA0L1E',
                'name_zh':   '核心 CPI(扣除食品與能源)',
                'name_en':   'Core CPI (ex Food & Energy)',
                'unit':      '指數',
                'category':  '通膨',
            },
            {
                'series_id': 'WPSFD4',
                'name_zh':   '生產者物價指數 PPI(最終需求)',
                'name_en':   'PPI Final Demand',
                'unit':      '指數',
                'category':  '通膨',
            },
            {
                'series_id': 'LNS14000000',
                'name_zh':   '失業率',
                'name_en':   'Unemployment Rate',
                'unit':      '%',
                'category':  '就業',
            },
            {
                'series_id': 'CES0000000001',
                'name_zh':   '非農就業人數',
                'name_en':   'Nonfarm Payroll Employment',
                'unit':      '千人',
                'category':  '就業',
            },
        ]
    
    def _translate_company_name(self, english_name: str) -> str:
        """
        將 13F XML 中的英文公司名稱轉為中文顯示.
        優先查詢 company_name_zh 對照表(精確 + 模糊前綴比對),
        若無命中則嘗試以 GoogleTranslator 翻譯,失敗時保留原文.
        回傳格式:[中文名稱](若已知)或原文.
        """
        if not english_name:
            return english_name
        key = english_name.lower().strip()

        # 1. 精確比對
        if key in self.company_name_zh:
            return self.company_name_zh[key]

        # 2. 前綴模糊比對(處理如 "APPLE INC CL A" 這類含股份類別的名稱)
        for en_key, zh_val in self.company_name_zh.items():
            if key.startswith(en_key) or en_key.startswith(key[:min(len(key), 12)]):
                return zh_val

        # 3. 走統一翻譯引擎鏈 fallback(限短名稱以節省時間)
        #    修正: 原本直接呼叫 self.translator.translate()（Google 單一端點），
        #    在 Render 共享 IP 上必定 429，導致 13F 持倉中文名全部消失。
        if len(english_name) <= 60:
            try:
                translated = self.translate_text(english_name)
                # 防護：翻譯結果若為錯誤頁文字或無 CJK，回傳原文
                if (translated and
                    translated.lower() != english_name.lower() and
                    not self._is_error_title(translated) and
                    (not self._is_mostly_ascii(english_name) or self._has_cjk(translated))):
                    return translated
            except Exception:
                pass

        # 4. 無法翻譯,回傳原文
        return english_name

    def load_config(self, config_file: str) -> Dict:
        """加载配置文件"""
        try:
            with open(config_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            logger.warning(f"Config file {config_file} not found, using defaults")
            return {}
        except Exception as e:
            logger.error(f"Error loading config: {e}")
            return {}
    
    @staticmethod
    def _clean_html(text: str) -> str:
        """移除 HTML 標籤與殘留碎片（處理 Digitimes 等來源的 <img src="//..."><br /> 問題）"""
        if not text:
            return ''
        import re
        # 先用 BeautifulSoup 剝離所有 HTML 標籤
        cleaned = BeautifulSoup(text, 'html.parser').get_text(separator=' ')
        # 補刀：移除任何殘留的 <...> 片段（BeautifulSoup 可能遺漏不完整標籤）
        cleaned = re.sub(r'<[^>]*>', '', cleaned)
        # 壓縮多餘空白
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        return cleaned

    # 用於過濾伺服器錯誤標題的 pattern（feedparser 解析到 Error 頁面時 title 會帶有此類字串）
    # 使用 (keyword, max_len) 格式：標題長度 <= max_len 且包含 keyword 才判為錯誤頁
    _ERROR_TITLE_PATTERNS = [
        # ── HTTP 狀態碼錯誤（max_len=200 以防 CDN/WAF 回傳長描述性標題） ──
        ('error 404', 200),
        ('error 500', 200),
        ('error 502', 200),
        ('error 503', 200),
        ('error 504', 200),
        # Cloudflare 額外錯誤碼 (520-524)
        ('error 520', 200),
        ('error 521', 200),
        ('error 522', 200),
        ('error 523', 200),
        ('error 524', 200),
        # ── Web 伺服器錯誤 ──
        ('404 not found', 200),
        ('502 bad gateway', 200),
        ('503 service unavailable', 200),
        ('504 gateway timeout', 200),
        ('500 internal server error', 200),
        ('internal server error', 200),
        ('server error', 80),
        ('access denied', 80),
        # ── CDN / WAF / Proxy 錯誤 ──
        ('an error occurred while processing your request', 200),
        ('the request could not be satisfied', 200),
        ('request could not be satisfied', 200),
        ('this page isn', 200),
        ('service temporarily unavailable', 200),
        # ── WordPress / PHP 錯誤（科技新報 TechNews 等 WP 站點） ──
        ('critical error on this website', 200),
        ('critical error on your website', 200),
        ('there has been a critical error', 200),
        ('fatal error:', 200),
        ('briefly unavailable for scheduled maintenance', 200),
        ('error establishing a database connection', 200),
    ]

    # ── 無長度限制的錯誤偵測 pattern（Google Translate 回傳整頁 HTML 時） ──
    _ERROR_TITLE_NOLIMIT_PATTERNS = [
        '<html',
        '<!doctype',
        '<head>',
        '<body>',
        '<!DOCTYPE'.lower(),
        'err_too_many_requests',
        'too many requests',
        'rate limit',
        'quota exceeded',
        'translation api error',
        'the request timed out',
        'connection reset',
        'err_connection',
        'err_name_not_resolved',
        'err_ssl',
        'err_cache_miss',
        'that\u2019s an error',
        "that's an error",
    ]

    @staticmethod
    def _is_error_title(title: str) -> bool:
        """判斷 entry title 是否為伺服器錯誤頁的標題（如 'Error 500 (Server Error)!!'）"""
        if not title:
            return True
        t = title.lower().strip()

        # 1. 檢查有長度限制的 pattern
        for pat, max_len in NewsMonitor._ERROR_TITLE_PATTERNS:
            if pat in t and len(t) <= max_len:
                return True

        # 2. 檢查無長度限制的 pattern（HTML 標籤、API 錯誤等）
        for pat in NewsMonitor._ERROR_TITLE_NOLIMIT_PATTERNS:
            if pat in t:
                return True

        # 3. 檢查過多替換字元 U+FFFD（亂碼）
        if '\ufffd' in t:
            repl_count = t.count('\ufffd')
            if repl_count >= 2 or repl_count / max(len(t), 1) > 0.1:
                return True

        # 4. 檢查過多控制字元（二進制/亂碼資料）
        ctrl_count = sum(1 for c in title if ord(c) < 0x20 and c not in '\n\r\t')
        if ctrl_count > 3:
            return True

        return False

    @staticmethod
    def _has_cjk(text: str) -> bool:
        """檢查文字中是否包含 CJK 字元（中日韓統一表意文字、韓文 Hangul）"""
        if not text:
            return False
        for c in text:
            cp = ord(c)
            # CJK Unified Ideographs: U+4E00 ~ U+9FFF
            # CJK Extension A: U+3400 ~ U+4DBF
            # CJK Compatibility: U+F900 ~ U+FAFF
            # Hangul Syllables: U+AC00 ~ U+D7AF
            # Hangul Jamo: U+1100 ~ U+11FF
            if (0x4E00 <= cp <= 0x9FFF or
                0x3400 <= cp <= 0x4DBF or
                0xF900 <= cp <= 0xFAFF or
                0xAC00 <= cp <= 0xD7AF or
                0x1100 <= cp <= 0x11FF):
                return True
            # CJK Extension B+ (surrogate pairs in Python 3)
            if 0xD840 <= cp <= 0xD87F:  # high surrogate for CJK Ext B+
                return True
        return False

    @staticmethod
    def _is_mostly_ascii(text: str) -> bool:
        """檢查文字是否主要為 ASCII（英文）字元"""
        if not text:
            return False
        ascii_count = sum(1 for c in text if ord(c) < 0x80)
        return ascii_count / len(text) > 0.8

    @staticmethod
    def _safe_title_zh(item: dict, title_key: str = 'title_zh', orig_key: str = 'title') -> str:
        """
        取 title_zh，若為空、含錯誤頁文字、或翻譯結果無中文字元則降級回原文 title。
        用於所有格式化函數，防止 Google Translate 500 回傳值滲入推播訊息。
        """
        zh = item.get(title_key, '') or ''
        orig = item.get(orig_key, '') or ''
        if not zh or NewsMonitor._is_error_title(zh):
            return orig
        # 若原文主要為英文但翻譯結果完全無 CJK 字元，可能是翻譯失敗
        if NewsMonitor._is_mostly_ascii(orig) and not NewsMonitor._has_cjk(zh):
            return orig
        return zh

    @staticmethod
    def _safe_summary_zh(item: dict, sum_key: str = 'summary_zh', orig_key: str = 'summary') -> str:
        """
        取 summary_zh，若為空、含錯誤頁文字、或翻譯結果無中文字元則降級回原文 summary。
        """
        zh = item.get(sum_key, '') or ''
        orig = item.get(orig_key, '') or ''
        if not zh or NewsMonitor._is_error_title(zh):
            return orig
        # 若原文主要為英文但翻譯結果完全無 CJK 字元，可能是翻譯失敗
        if NewsMonitor._is_mostly_ascii(orig) and not NewsMonitor._has_cjk(zh):
            return orig
        return zh

    def fetch_rss_feed(self, source: Dict) -> List[Dict]:
        """获取RSS feed内容（含 HTTP 狀態碼預檢 + 重試 + 錯誤標題過濾）"""
        if not source.get('rss_url'):
            return []
        logger.info(f"Fetching RSS feed from {source['name']}...")
        articles = []
        rss_url = source['rss_url']

        # ── 預先用 requests 確認 HTTP 狀態，避免把 Error 頁 HTML 餵給 feedparser ──
        max_retries = 3
        feed = None
        for attempt in range(max_retries):
            try:
                resp = requests.get(rss_url, timeout=15,
                                    headers={'User-Agent': 'Mozilla/5.0 (compatible; NewsMonitor/1.0)'})
                if resp.status_code >= 500:
                    logger.warning(
                        f"Feed HTTP {resp.status_code} for {source['name']} "
                        f"(attempt {attempt+1}/{max_retries}), retrying..."
                    )
                    if attempt < max_retries - 1:
                        time.sleep(3)
                    continue
                # 狀態正常，讓 feedparser 解析已下載內容
                feed = feedparser.parse(resp.content)
                break
            except Exception as e:
                logger.warning(f"  [{source['name']}] HTTP pre-check error (attempt {attempt+1}): {e}")
                if attempt < max_retries - 1:
                    time.sleep(3)

        if feed is None:
            # 所有重試都失敗，fallback 直接讓 feedparser 嘗試
            logger.warning(f"All HTTP pre-checks failed for {source['name']}, falling back to feedparser direct parse")
            try:
                feed = feedparser.parse(rss_url)
            except Exception as e:
                logger.error(f"Error fetching RSS feed from {source['name']}: {e}")
                return articles

        try:
            if feed.bozo:
                logger.warning(f"Feed parse warning for {source['name']}: {feed.bozo_exception}")

            logger.info(f"Found {len(feed.entries)} articles in {source['name']}")

            for entry in feed.entries[:20]:  # 取前20篇文章
                try:
                    raw_title = entry.get('title', 'Untitled')

                    # ── 過濾錯誤頁標題（Digitimes 等來源偶爾伺服器 500，feedparser 解析到錯誤 HTML）──
                    if self._is_error_title(raw_title):
                        logger.warning(f"  [{source['name']}] Skipping error-page entry: {raw_title!r}")
                        continue

                    # 获取发布时间
                    published = entry.get('published_parsed')
                    if published:
                        pub_date = datetime(*published[:6])
                    else:
                        pub_date = datetime.now()

                    # 计算文章热度(简单基于发布时间和内容长度)
                    age_hours = (datetime.now() - pub_date).total_seconds() / 3600
                    if age_hours < 24:  # 只保留24小时内的文章
                        # 热度分数: 越新分数越高, 内容越长分数越高
                        raw_content = entry.get('description', entry.get('summary', ''))
                        # 去除 HTML 標籤（DIGITIMES 等來源的 description 含 <img src="...">）
                        content = self._clean_html(raw_content)
                        heat_score = max(0, 100 - age_hours * 2) + min(len(content) / 100, 50)

                        article = {
                            'source': source['name'],
                            'base_url': source['base_url'],
                            'title': raw_title,
                            'link': entry.get('link', ''),
                            'summary': content,
                            'published': pub_date,
                            'heat_score': heat_score
                        }
                        articles.append(article)

                except Exception as e:
                    logger.error(f"Error processing article: {e}")
                    continue

        except Exception as e:
            logger.error(f"Error fetching RSS feed from {source['name']}: {e}")

        logger.info(f"Successfully fetched {len(articles)} articles from {source['name']}")
        return articles

    # 全域翻譯節流時間戳（類變量，所有實例共用）
    _last_translate_ts = 0.0
    _TRANSLATE_MIN_INTERVAL = 0.25  # 每次翻譯呼叫最小間隔（秒），降低自傷式限流風險
    _google_throttled_until = 0.0  # deep_translator 端點限流冷卻期截止時間（time.time()）
    _GOOGLE_THROTTLE_COOLDOWN = 600  # 限流後冷卻 10 分鐘，期間改用 gtx 端點
    _translate_cache: Dict[str, str] = {}  # 翻譯快取（原文 hash → 譯文），避免重複翻譯
    _last_azure_error = None  # 最近一次 Azure 翻譯錯誤（供 /api/translate-test 診斷）
    _last_bing_error = None   # 最近一次 Bing 翻譯錯誤（供 /api/translate-test 診斷）

    # ── 引擎斷路器 ────────────────────────────────────────────────
    # Render 共享 IP 上多數引擎會持續失敗（Google 429、Bing 401…），若每次
    # 呼叫都重試，整份推播會多花數百分鐘。連續失敗達門檻即停用該引擎，
    # 直到下一次 run 開始時重置。
    _engine_fail: Dict[str, int] = {}
    _engine_dead = set()
    _ENGINE_FAIL_THRESHOLD = 3

    # ── Bing Translator 免 key 工作階段（類變量，所有實例共用）─────────
    # 作法: 由 bing.com/translator 頁面取得 AbusePreventionHelper token 後
    # 呼叫官方 ttranslatev3 端點。與 Google 系端點完全無關，可繞過
    # Render 免費版共享 IP 被 Google 封鎖（HTTP 429）的問題。
    _bing_session = None
    _bing_key = None
    _bing_token = None
    _bing_ig = ''
    _bing_iid = 'translator.5028'
    _bing_expire = 0.0
    _BING_TOKEN_TTL = 600  # token 有效期（秒），過期自動重新取得

    @staticmethod
    def _note_engine(name: str, ok: bool):
        """記錄引擎成敗，連續失敗達門檻即停用（本次執行不再嘗試）。

        pollinations 為 Render 上的主力引擎（Google/Bing 皆被封鎖），
        門檻放寬為 6 次，避免匿名端點暫時限流即整場停用導致大量英文殘留。
        """
        threshold = 6 if name == 'pollinations' else NewsMonitor._ENGINE_FAIL_THRESHOLD
        if ok:
            NewsMonitor._engine_fail[name] = 0
            NewsMonitor._engine_dead.discard(name)
            return
        n = NewsMonitor._engine_fail.get(name, 0) + 1
        NewsMonitor._engine_fail[name] = n
        if n >= threshold and name not in NewsMonitor._engine_dead:
            NewsMonitor._engine_dead.add(name)
            logger.info(f"[translate] engine '{name}' 連續失敗 {n} 次，本次執行停用")

    @staticmethod
    def reset_engine_state():
        """重置引擎斷路器（每次推播執行開始時呼叫）。"""
        NewsMonitor._engine_fail.clear()
        NewsMonitor._engine_dead.clear()

    def _try_engine(self, name: str, fn, text: str) -> str:
        """套用斷路器後呼叫單一引擎；已停用者直接略過。"""
        if name in NewsMonitor._engine_dead:
            return ''
        try:
            r = fn(text) or ''
        except Exception as e:
            logger.debug(f"engine {name} raised: {e}")
            r = ''
        NewsMonitor._note_engine(name, bool(r))
        return r

    def _throttle_translate(self):
        """翻譯全域節流：確保相鄰兩次呼叫至少間隔 _TRANSLATE_MIN_INTERVAL 秒。
        修正: 早上八點推播多區塊連續翻譯爆量觸發 Google 限流(5 req/s)。
        """
        now = time.monotonic()
        wait = NewsMonitor._TRANSLATE_MIN_INTERVAL - (now - NewsMonitor._last_translate_ts)
        if wait > 0:
            time.sleep(wait)
        NewsMonitor._last_translate_ts = time.monotonic()

    def _deepl_translate(self, text: str) -> str:
        """DeepL API 引擎（需環境變數 DEEPL_API_KEY）。

        DeepL Free 每月 50 萬字元免費，以 API key 計量（不受共享 IP 影響），
        品質對財經文本最佳。key 以 ':fx' 結尾者使用免費端點。
        """
        key = _os.environ.get('DEEPL_API_KEY', '').strip()
        if not key:
            return ''
        try:
            self._throttle_translate()
            url = ('https://api-free.deepl.com/v2/translate' if key.endswith(':fx')
                   else 'https://api.deepl.com/v2/translate')
            resp = requests.post(
                url,
                headers={'Authorization': f'DeepL-Auth-Key {key}'},
                data={'text': text[:2500], 'target_lang': 'ZH-HANT'},
                timeout=20,
            )
            if resp.status_code != 200:
                logger.warning(f"DeepL HTTP {resp.status_code}: {resp.text[:120]}")
                return ''
            data = resp.json()
            arr = data.get('translations') or []
            translated = (arr[0].get('text') if arr else '') or ''
            translated = translated.strip()
            if translated and not self._is_error_title(translated) and self._has_cjk(translated):
                return translated
        except Exception as e:
            logger.warning(f"DeepL translate failed: {e}")
        return ''

    def _azure_translate(self, text: str) -> str:
        """Microsoft Azure Translator 引擎（需環境變數 AZURE_TRANSLATOR_KEY）。

        Azure 免費層 (F0) 每月 200 萬字元，以 API key 計量（不受共享 IP 影響）。
        選用區域以 AZURE_TRANSLATOR_REGION 指定（預設 global）。
        """
        key = _os.environ.get('AZURE_TRANSLATOR_KEY', '').strip()
        if not key:
            return ''
        try:
            self._throttle_translate()
            region = _os.environ.get('AZURE_TRANSLATOR_REGION', 'global').strip() or 'global'
            resp = requests.post(
                'https://api.cognitive.microsofttranslator.com/translate',
                # 不指定 from，讓 Azure 自動偵測語言（標題可能為英/中混合）
                params={'api-version': '3.0', 'to': 'zh-Hant'},
                headers={
                    'Ocp-Apim-Subscription-Key': key,
                    'Ocp-Apim-Subscription-Region': region,
                    'Content-Type': 'application/json',
                },
                json=[{'Text': text[:2500]}],
                timeout=20,
            )
            if resp.status_code != 200:
                err = resp.text[:200]
                NewsMonitor._last_azure_error = f"HTTP {resp.status_code}: {err}"
                logger.warning(f"Azure Translator HTTP {resp.status_code}: {err}")
                return ''
            data = resp.json()
            translated = ''
            if isinstance(data, list) and data:
                trs = data[0].get('translations') or []
                translated = (trs[0].get('text') if trs else '') or ''
            translated = translated.strip()
            if translated and not self._is_error_title(translated) and self._has_cjk(translated):
                NewsMonitor._last_azure_error = None
                return translated
            NewsMonitor._last_azure_error = f"無效譯文: {translated[:120]!r}"
        except Exception as e:
            NewsMonitor._last_azure_error = f"{type(e).__name__}: {str(e)[:180]}"
            logger.warning(f"Azure translate failed: {e}")
        return ''

    def _google_gtx_translate(self, text: str) -> str:
        """主力翻譯引擎: Google translate_a/single (gtx client)。

        與 deep_translator 使用的端點不同，屬獨立配額池——實測 deep_translator
        被限流（TooManyRequests）時此端點仍可正常翻譯，故作為第一順位引擎。
        成功回傳譯文；失敗回傳空字串。
        """
        try:
            self._throttle_translate()
            resp = requests.get(
                'https://translate.googleapis.com/translate_a/single',
                params={'client': 'gtx', 'sl': 'auto', 'tl': 'zh-TW', 'dt': 't', 'q': text[:1800]},
                headers={'User-Agent': 'Mozilla/5.0 (compatible; NewsMonitor/1.0)'},
                timeout=15,
            )
            if resp.status_code != 200:
                logger.debug(f"gtx endpoint HTTP {resp.status_code}")
                return ''
            data = resp.json()
            translated = ''.join(seg[0] for seg in data[0] if seg and seg[0])
            translated = (translated or '').strip()
            if translated and not self._is_error_title(translated) and self._has_cjk(translated):
                return translated
            logger.debug(f"gtx result invalid: {translated[:60]!r}")
        except Exception as e:
            logger.debug(f"gtx translate failed: {e}")
        return ''

    def _google_clients5_translate(self, text: str) -> str:
        """第二翻譯引擎: Chrome 擴充端點 clients5.google.com（獨立配額池）。
        與 gtx 端點互為備援，成功回傳譯文；失敗回傳空字串。
        """
        try:
            self._throttle_translate()
            resp = requests.get(
                'https://clients5.google.com/translate_a/t',
                params={'client': 'dict-chrome-ex', 'sl': 'auto', 'tl': 'zh-TW', 'q': text[:1800]},
                headers={'User-Agent': 'Mozilla/5.0 (compatible; NewsMonitor/1.0)'},
                timeout=15,
            )
            if resp.status_code != 200:
                logger.debug(f"clients5 endpoint HTTP {resp.status_code}")
                return ''
            data = resp.json()
            # 回應格式: ["譯文"] 或 [["譯文","原文"]]
            if isinstance(data, list) and data:
                first = data[0]
                translated = first[0] if isinstance(first, list) and first else (first if isinstance(first, str) else '')
            else:
                translated = ''
            translated = (translated or '').strip()
            if translated and not self._is_error_title(translated) and self._has_cjk(translated):
                return translated
            logger.debug(f"clients5 result invalid: {translated[:60]!r}")
        except Exception as e:
            logger.debug(f"clients5 translate failed: {e}")
        return ''

    def _bing_refresh_token(self):
        """取得/更新 Bing Translator 的免 key 存取 token。

        token 藏在 bing.com/translator 頁面的 params_AbusePreventionHelper 中，
        有效期約 10 分鐘，過期或呼叫失敗時重新取得。
        """
        try:
            if NewsMonitor._bing_session is None:
                NewsMonitor._bing_session = requests.Session()
                NewsMonitor._bing_session.headers.update({
                    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                                   'AppleWebKit/537.36 (KHTML, like Gecko) '
                                   'Chrome/120.0.0.0 Safari/537.36'),
                    'Accept-Language': 'en-US,en;q=0.9',
                })
            resp = NewsMonitor._bing_session.get('https://www.bing.com/translator', timeout=20)
            if resp.status_code != 200:
                NewsMonitor._last_bing_error = "token 頁面 HTTP %d" % resp.status_code
                return
            m = _re.search(r'params_AbusePreventionHelper\s*=\s*\[([^\]]+)\]', resp.text)
            if not m:
                NewsMonitor._last_bing_error = "token 頁面格式已變更（找不到 AbusePreventionHelper）"
                return
            parts = [p.strip().strip('"') for p in m.group(1).split(',')]
            if len(parts) < 2:
                NewsMonitor._last_bing_error = "token 欄位不足: %r" % (parts[:3],)
                return
            NewsMonitor._bing_key, NewsMonitor._bing_token = parts[0], parts[1]
            ig = _re.search(r'IG:"([^"]+)"', resp.text)
            iid = _re.search(r'data-iid="([^"]+)"', resp.text)
            NewsMonitor._bing_ig = ig.group(1) if ig else ''
            NewsMonitor._bing_iid = iid.group(1) if iid else 'translator.5028'
            NewsMonitor._bing_expire = time.time() + NewsMonitor._BING_TOKEN_TTL
            NewsMonitor._last_bing_error = None
        except Exception as e:
            NewsMonitor._last_bing_error = "%s: %s" % (type(e).__name__, str(e)[:180])
            logger.debug(f"Bing token refresh failed: {e}")

    def _bing_translate(self, text: str) -> str:
        """Bing / Microsoft Translator 引擎（免 API key、免註冊、免信用卡）。

        與 Google 系端點無關，是 Render 共享 IP 被 Google 全面封鎖時的關鍵備援；
        實測 10/10 標題成功、平均 2.4 秒/篇，財經術語翻譯品質佳。
        成功回傳譯文；失敗回傳空字串（呼叫端續用下一引擎）。
        """
        try:
            if not NewsMonitor._bing_key or time.time() >= NewsMonitor._bing_expire:
                self._bing_refresh_token()
            if not NewsMonitor._bing_key:
                return ''
            self._throttle_translate()
            url = ("https://www.bing.com/ttranslatev3?isVertical=1&&IG=%s&IID=%s"
                   % (NewsMonitor._bing_ig, NewsMonitor._bing_iid))
            resp = NewsMonitor._bing_session.post(
                url,
                data={'fromLang': 'en', 'text': text[:1000], 'to': 'zh-Hant',
                      'token': NewsMonitor._bing_token, 'key': NewsMonitor._bing_key},
                headers={'Referer': 'https://www.bing.com/translator'},
                timeout=20,
            )
            if resp.status_code != 200:
                NewsMonitor._last_bing_error = "HTTP %d: %s" % (resp.status_code, resp.text[:120])
                NewsMonitor._bing_key = None  # token 失效，下次重新取得
                return ''
            data = resp.json()
            if isinstance(data, dict) and data.get('statusCode'):
                NewsMonitor._last_bing_error = "statusCode %s: %s" % (
                    data.get('statusCode'), str(data)[:120])
                NewsMonitor._bing_key = None
                return ''
            translated = (data[0]['translations'][0]['text'] or '').strip()
            if translated and not self._is_error_title(translated) and self._has_cjk(translated):
                NewsMonitor._last_bing_error = None
                return translated
            NewsMonitor._last_bing_error = "無效譯文: %r" % translated[:100]
        except Exception as e:
            NewsMonitor._last_bing_error = "%s: %s" % (type(e).__name__, str(e)[:180])
            logger.debug(f"Bing translate failed: {e}")
        return ''

    def _fallback_translate(self, text: str) -> str:
        """最終備用引擎: MyMemory API（免費無 key）。

        匿名限額約 5000 字元/天/IP，在 Render 共享 IP 上常被其他用戶用盡。
        設定環境變數 MYMEMORY_EMAIL（免費、無需註冊）可將額度提高到
        50000 字元/天，且配額改綁該 email 而非共享 IP。
        """
        try:
            self._throttle_translate()
            params = {'q': text[:500], 'langpair': 'en|zh-TW'}
            email = _os.environ.get('MYMEMORY_EMAIL', '').strip()
            if email:
                params['de'] = email
            resp = requests.get(
                'https://api.mymemory.translated.net/get',
                params=params,
                timeout=15,
            )
            data = resp.json()
            translated = (data.get('responseData') or {}).get('translatedText', '') or ''
            translated = html.unescape(translated).strip()
            # 驗證結果有效（非錯誤頁、含 CJK）
            if translated and not self._is_error_title(translated) and self._has_cjk(translated):
                return translated
            logger.warning(f"MyMemory fallback invalid result: {translated[:60]!r}")
        except Exception as e:
            logger.warning(f"MyMemory fallback failed: {e}")
        return ""

    # ── Pollinations 免 key LLM 端點（類變量）────────────────────────
    # Render 共享 IP 被 Google(429) / MyMemory(429) / Bing(401) /
    # Yandex(403) / Reverso(403) 全面封鎖後，實測唯一可用的免 key 途徑。
    _POLLI_URL = 'https://text.pollinations.ai/openai'
    _POLLI_MODEL = 'openai'
    _POLLI_FALLBACK_MODELS = ('openai-fast',)  # 主模型失敗時改用（實測可用清單）
    _POLLI_MIN_INTERVAL = 3.0   # 匿名端點限流：請求間隔至少 3 秒
    _last_polli_ts = 0.0
    _last_polli_error = None

    def _throttle_polli(self):
        """Pollinations 專用節流（匿名限流較嚴）。"""
        wait = NewsMonitor._POLLI_MIN_INTERVAL - (time.monotonic() - NewsMonitor._last_polli_ts)
        if wait > 0:
            time.sleep(wait)
        NewsMonitor._last_polli_ts = time.monotonic()

    @staticmethod
    def _to_traditional(text: str) -> str:
        """簡轉繁保險網：LLM 偶爾無視提示詞輸出簡體中文，統一轉為繁體。

        zhconv 為純 Python 輕量字典轉換（無 C 編譯依賴）；未安裝時原樣返回。
        """
        if not text:
            return text
        try:
            from zhconv import convert
            return convert(text, 'zh-hant')
        except Exception:
            return text

    @staticmethod
    def _clean_llm_output(raw: str) -> str:
        """清洗 LLM 輸出：去除引號、markdown、說明文字、尾註，並簡轉繁。"""
        if not raw:
            return ''
        s = raw.strip()
        # 去除 markdown code fence
        s = _re.sub(r'^```[a-zA-Z]*\s*|\s*```$', '', s).strip()
        # 去除常見前綴（"翻譯："、"Translation:" 等）
        s = _re.sub(r'^(?:翻譯|译文|譯文|translation|output)\s*[:：]\s*', '', s, flags=_re.I)
        # 去除包裹引號
        s = s.strip('"\'“”「」『』').strip()
        # 只取第一行（LLM 常附加說明）
        lines = [ln.strip() for ln in s.split('\n') if ln.strip()]
        s = lines[0] if lines else ''
        s = s.strip('"\'“”「」『』').strip()
        # 去除尾註式括號說明（如 "（此為翻譯）"）
        s = _re.sub(r'[（(]\s*(?:此為|這是|以下為)?(?:翻譯|譯文|translation)[^）)]*[）)]\s*$', '', s).strip()
        # 簡轉繁（LLM 偶爾輸出簡體，如「联发科」「资料中心」）
        s = NewsMonitor._to_traditional(s)
        return s

    def _pollinations_translate_batch(self, texts: List[str]) -> Dict[str, str]:
        """批次翻譯（一次 LLM 請求處理多個字串），回傳 {原文: 譯文}。

        單筆 LLM 翻譯需 8~20 秒，逐筆處理整份推播會過慢，故合併成批次請求，
        以編號行輸出後解析。解析失敗或數量不符時回傳空 dict（由呼叫端降級）。
        """
        items = [t for t in texts if t and t.strip()]
        if not items:
            return {}
        numbered = '\n'.join('%d. %s' % (i, t.replace('\n', ' ')[:300])
                             for i, t in enumerate(items, 1))
        # 提示詞保持精簡：實測過長的指示詞會讓模型輸出被截斷或加註說明，
        # 導致批次解析失敗（批次越大越明顯）。
        prompt = (
            "Translate each numbered English financial headline into Traditional Chinese "
            "using Taiwan financial terminology (聯準會 not 美聯儲). "
            "Output EXACTLY one line per item as \"N. translation\". No explanations.\n\n"
            + numbered
        )
        content = self._polli_raw_request(prompt, timeout=90, tag='batch')
        if not content:
            return {}

        mapping = {}
        for line in content.split('\n'):
            m = _re.match(r'\s*(\d+)\s*[.、)]\s*(.+)$', line)
            if not m:
                continue
            idx = int(m.group(1)) - 1
            if 0 <= idx < len(items):
                cleaned = self._clean_llm_output(m.group(2))
                if cleaned and self._has_cjk(cleaned) and not self._is_error_title(cleaned):
                    mapping[items[idx]] = cleaned
        if not mapping:
            NewsMonitor._last_polli_error = 'batch 解析失敗: %r' % content[:150]
        else:
            NewsMonitor._last_polli_error = None
        return mapping

    def _polli_raw_request(self, prompt: str, timeout: int = 60, tag: str = '') -> str:
        """呼叫 Pollinations 文字端點，回傳模型原始輸出（失敗回空字串）。

        依序嘗試主模型與備援模型（同一服務、不同後端），提高可用性。
        """
        for model in (NewsMonitor._POLLI_MODEL,) + tuple(NewsMonitor._POLLI_FALLBACK_MODELS):
            # 匿名端點偶有「HTTP 200 但 content 為空」的過載/限流情況，重試一次；
            # HTTP 429（限流）另加 15 秒退避後重試，避免瞬時限流被誤判為引擎失效
            for attempt in range(3):
                try:
                    self._throttle_polli()
                    resp = requests.post(
                        NewsMonitor._POLLI_URL,
                        json={'model': model,
                              'messages': [{'role': 'user', 'content': prompt}],
                              'temperature': 0.2},
                        timeout=timeout,
                    )
                    if resp.status_code == 429:
                        NewsMonitor._last_polli_error = '%s [%s] HTTP 429 (attempt %d)' % (
                            tag, model, attempt + 1)
                        if attempt < 2:
                            time.sleep(15)  # 限流退避後重試同一模型
                            continue
                        break
                    if resp.status_code != 200:
                        NewsMonitor._last_polli_error = '%s [%s] HTTP %d: %s' % (
                            tag, model, resp.status_code, resp.text[:130])
                        break
                    content = (resp.json().get('choices') or [{}])[0].get(
                        'message', {}).get('content', '') or ''
                    if content.strip():
                        return content
                    NewsMonitor._last_polli_error = '%s [%s] 空回應' % (tag, model)
                    if attempt == 0:
                        time.sleep(6)  # 過載多為暫時性，稍候重試同一模型
                except Exception as e:
                    NewsMonitor._last_polli_error = '%s [%s] %s: %s' % (
                        tag, model, type(e).__name__, str(e)[:130])
                    logger.debug(f"Pollinations request failed ({model}): {e}")
                    break
        return ''

    def _pollinations_translate(self, text: str) -> str:
        """單筆免 key LLM 翻譯（Pollinations 文字端點）。

        成功回傳譯文；失敗回傳空字串（呼叫端續用下一引擎）。
        """
        prompt = (
            "You are a professional financial translator for a Taiwanese audience. "
            "Translate the following English financial headline into Traditional "
            "Chinese using Taiwan financial media terminology (use 聯準會, 台積電, "
            "那斯達克, 自由現金流 etc.; do NOT use Simplified-Chinese wording such as "
            "美聯儲). Output ONLY the translation, with no quotes, notes or "
            "explanations:\n\n" + text[:600]
        )
        content = self._polli_raw_request(prompt, timeout=60, tag='single')
        if not content:
            return ''
        cleaned = self._clean_llm_output(content)
        if cleaned and self._has_cjk(cleaned) and not self._is_error_title(cleaned):
            NewsMonitor._last_polli_error = None
            return cleaned
        NewsMonitor._last_polli_error = '無效輸出: %r' % content[:150]
        return ''

    @staticmethod
    def _is_translatable(text: str, require_sentence: bool = True) -> bool:
        """判斷字串是否值得送翻譯（過濾 URL、代碼、純數字、已含中文者）。

        require_sentence=False 時放寬為「含英文字母的短名稱也可翻譯」，
        用於 13F 持倉公司名（如 "APPLE INC"、"STATE STR SPDR S&P 500 ETF T"）。
        """
        if not text or len(text.strip()) < 4:
            return False
        s = text.strip()
        if s.startswith('http') or '://' in s:
            return False
        if any('\u4e00' <= c <= '\u9fff' for c in s):
            return False
        ascii_letters = sum(1 for c in s if c.isascii() and c.isalpha())
        if ascii_letters < 3:
            return False
        if ascii_letters / max(len(s), 1) <= 0.5:
            return False
        if not require_sentence:
            return True
        # 至少 3 個英文字母開頭的單字才視為句子（避免翻譯代碼/代號）
        words = [w for w in _re.split(r'\s+', s) if len(w) >= 2 and w[0].isalpha()]
        return len(words) >= 3

    def prefetch_translations(self, texts, batch_size: int = 8, max_items: int = 200,
                              require_sentence: bool = True) -> int:
        """批次預翻譯並寫入快取（供 LLM 引擎使用，避免逐筆翻譯過慢）。

        回傳實際新增至快取的筆數。已快取、非英文、或不可翻譯者一律跳過。
        """
        pending, seen = [], set()
        for t in texts:
            if not isinstance(t, str):
                continue
            key = hashlib.md5(t.encode('utf-8')).hexdigest()
            if key in NewsMonitor._translate_cache or key in seen:
                continue
            if not self._is_translatable(t, require_sentence=require_sentence):
                continue
            seen.add(key)
            pending.append(t)
            if len(pending) >= max_items:
                break

        added = 0
        for i in range(0, len(pending), batch_size):
            chunk = pending[i:i + batch_size]
            mapping = self._pollinations_translate_batch(chunk)
            # 整批失敗（多為匿名端點暫時過載）→ 拆半重試一次，提高成功率
            if not mapping and len(chunk) > 1:
                time.sleep(4)
                half = max(1, len(chunk) // 2)
                for sub in (chunk[:half], chunk[half:]):
                    if sub:
                        mapping.update(self._pollinations_translate_batch(sub))
                        time.sleep(2)
            for src, dst in mapping.items():
                NewsMonitor._translate_cache[hashlib.md5(src.encode('utf-8')).hexdigest()] = dst
                added += 1
            if i + batch_size < len(pending):
                time.sleep(2.0)  # 批次間隔，降低限流風險
        if added:
            logger.info(f"Prefetched {added} translations via LLM batch ({len(pending)} candidates)")
        return added

    def translate_text(self, text: str, max_retries: int = 2) -> str:
        """翻譯為繁體中文（多引擎鏈 + 快取）。

        引擎順序: 快取 → DeepL → Azure → Bing → gtx → clients5
                  → deep_translator → Pollinations LLM → MyMemory。
        前七者互為備援：
          · DeepL / Azure 需設定環境變數 API key（配額以 key 計量，最可靠）
          · Bing 完全免 key／免註冊，且與 Google 無關，是 Render 共享 IP
            被 Google 封鎖(429)時的主力
          · gtx / clients5 / deep_translator 為不同配額池的 Google 端點
          · MyMemory 為最終防線
        任一引擎成功即返回；全部失敗才降級回原文（英文）。
        """
        if not text or not text.strip():
            return ""

        # 截断过长的文本
        if len(text) > 1000:
            text = text[:1000] + "..."

        # 已是純中文（無英文字母）→ 無需翻譯
        if not any(c.isascii() and c.isalpha() for c in text):
            return text

        # 快取命中（同一標題可能跨區塊重複出現）
        cache_key = hashlib.md5(text.encode('utf-8')).hexdigest()
        cached = NewsMonitor._translate_cache.get(cache_key)
        if cached:
            return cached

        result = ''

        # 註: 每個網路引擎都經過斷路器（_try_engine），連續失敗即本次執行停用，
        #     避免 Render 上失效的引擎每筆字串都浪費數秒重試。

        # ── 引擎 1: DeepL / 引擎 2: Azure（需 API key，配額以 key 計量）──
        result = self._deepl_translate(text) or self._azure_translate(text)

        # ── 引擎 3: Bing Translator（免 key，與 Google 無關）────────
        if not result:
            result = self._try_engine('bing', self._bing_translate, text)

        # ── 引擎 4: Google gtx 端點 ─────────────────────────────────
        if not result:
            result = self._try_engine('gtx', self._google_gtx_translate, text)

        # ── 引擎 5: Chrome 擴充端點 clients5（獨立配額池）────────────
        if not result:
            result = self._try_engine('clients5', self._google_clients5_translate, text)

        # ── 引擎 6: deep_translator Google ─────────────────────────
        if not result and time.time() >= NewsMonitor._google_throttled_until \
                and 'deep_translator' not in NewsMonitor._engine_dead:
            for attempt in range(max_retries):
                try:
                    self._throttle_translate()
                    r = self.translator.translate(text)
                    if r and not self._is_error_title(r) and (not self._is_mostly_ascii(text) or self._has_cjk(r)):
                        result = r
                        NewsMonitor._note_engine('deep_translator', True)
                        break
                except Exception as e:
                    is_rate_limited = 'TooManyRequests' in type(e).__name__ or 'too many requests' in str(e).lower()
                    logger.warning(f"deep_translator attempt {attempt + 1} failed: {e}")
                    if is_rate_limited:
                        # 進入冷卻期，後續直接跳過此引擎
                        NewsMonitor._google_throttled_until = time.time() + NewsMonitor._GOOGLE_THROTTLE_COOLDOWN
                        break
                    if attempt < max_retries - 1:
                        time.sleep(2 + attempt)
            if not result:
                NewsMonitor._note_engine('deep_translator', False)

        # ── 引擎 7: Pollinations LLM（免 key/免註冊，實測 Render 可用）──
        # Render 共享 IP 上 Google/Bing/MyMemory 全被擋時的主力
        if not result:
            result = self._try_engine('pollinations', self._pollinations_translate, text)

        # ── 引擎 8: MyMemory（最終防線，匿名限額 5000 字元/天/IP）────
        if not result:
            result = self._try_engine('mymemory', self._fallback_translate, text)

        # 全部失敗 → 降級回原文，但不寫入快取（下次仍可重試）
        if not result:
            logger.warning(f"All translation engines failed, using original: {text[:60]!r}")
            return text

        # 簡轉繁保險網（MyMemory/LLM 偶爾回簡體）
        result = self._to_traditional(result)
        NewsMonitor._translate_cache[cache_key] = result
        return result
    
    # ════════════════════════════════════════════════════════════════
    # ■ 美國勞工部(BLS) 官方經濟指標
    # ════════════════════════════════════════════════════════════════

    def fetch_bls_indicators(self) -> List[Dict]:
        """
        從 BLS 公開 API v1(無需 API Key) 抓取最新一期官方經濟數據:
          - 消費者物價指數 CPI(含核心 CPI)
          - 生產者物價指數 PPI
          - 失業率
          - 非農就業人數(千人)

        過濾規則:
          - 只顯示一週內(7天)新發布的數據
          - 7日去重:同一 series+period 不重複推播
          - 若無新數據,回傳快取中最後一期已知值(避免空白)

        每筆回傳格式:
        {
          'series_id':   str,
          'name_zh':     str,   # 中文名稱
          'name_en':     str,   # 英文名稱
          'value':       str,   # 指數/百分比/千人數值
          'period':      str,   # 期間(如 '2025M04' 表示 2025年4月)
          'period_zh':   str,   # 中文期間(如 '2025年4月')
          'year':        str,
          'prev_value':  str,   # 前期值(供比較)
          'change':      float, # 與前期差值
          'is_new':      bool,  # 是否為一週內新數據
          'category':    str,   # '通膨' / '就業'
          'unit':        str,
          'source_url':  str,   # BLS 官方連結
        }
        """
        now = datetime.now()

        # 快取命中(12小時)
        if (self._bls_cache_time and
                (now - self._bls_cache_time).total_seconds() < self._bls_cache_ttl_hours * 3600 and
                self._bls_cache):
            logger.info("  [BLS] Using cached data")
            return self._bls_cache

        # 清理超過 7 天的推播記錄
        self._bls_sent = {
            k: v for k, v in self._bls_sent.items()
            if (now - v).days < 7
        }

        results = []

        # BLS period 格式轉中文
        def _period_zh(period: str, year: str) -> str:
            """將 BLS period 轉為可讀中文,如 'M04' -> '2025年4月'"""
            if not period:
                return year
            if period.startswith('M') and len(period) == 3:
                month = int(period[1:])
                return f"{year}年{month}月"
            if period.startswith('Q'):
                q = period[1:]
                return f"{year}年第{q}季"
            if period == 'A01':
                return f"{year}年(全年)"
            return f"{year} {period}"

        for series in self.bls_series:
            sid = series['series_id']
            url = f"https://api.bls.gov/publicAPI/v1/timeseries/data/{sid}"
            try:
                resp = requests.get(url, timeout=15,
                                    headers={'User-Agent': 'WorkBuddy Monitor admin@workbuddy.com'})
                if not resp.ok:
                    logger.warning(f"  [BLS] {sid} HTTP {resp.status_code}")
                    continue
                data = resp.json()
                if data.get('status') != 'REQUEST_SUCCEEDED':
                    logger.warning(f"  [BLS] {sid} API status: {data.get('status')}")
                    continue
                series_data = data.get('Results', {}).get('series', [])
                if not series_data:
                    continue
                points = series_data[0].get('data', [])
                if not points:
                    continue

                # BLS 回傳最新在前
                latest = points[0]
                prev   = points[1] if len(points) > 1 else None

                lat_value  = latest.get('value', '')
                lat_period = latest.get('period', '')
                lat_year   = latest.get('year', '')
                prev_value = prev.get('value', '') if prev else ''

                # 計算差值
                try:
                    change = round(float(lat_value) - float(prev_value), 3) if prev_value else 0.0
                except Exception:
                    change = 0.0

                # 估算發布日期:BLS 通常月末/次月初發布,以 period 推算
                # M04 -> 2025-04-01 (簡化:以期間第一天估算,不影響邏輯)
                est_release = now  # 預設為今天
                try:
                    if lat_period.startswith('M') and len(lat_period) == 3:
                        month = int(lat_period[1:])
                        year_i = int(lat_year)
                        # BLS 通常在次月中旬發布,以 period+1 month 估算
                        from calendar import monthrange
                        if month == 12:
                            est_release = datetime(year_i + 1, 1, 15)
                        else:
                            est_release = datetime(year_i, month + 1, 15)
                except Exception:
                    pass

                dedup_key = f"{sid}_{lat_year}{lat_period}"
                is_new = (now - est_release).days <= 7 and dedup_key not in self._bls_sent

                source_url = (
                    f"https://www.bls.gov/cgi-bin/surveymost.pl?"
                    f"series={sid}"
                )

                item = {
                    'series_id':  sid,
                    'name_zh':    series['name_zh'],
                    'name_en':    series['name_en'],
                    'value':      lat_value,
                    'period':     lat_period,
                    'period_zh':  _period_zh(lat_period, lat_year),
                    'year':       lat_year,
                    'prev_value': prev_value,
                    'change':     change,
                    'is_new':     is_new,
                    'category':   series['category'],
                    'unit':       series['unit'],
                    'source_url': f"https://www.bls.gov/data/",
                }
                results.append(item)

                if is_new:
                    self._bls_sent[dedup_key] = now

                time.sleep(0.3)  # 避免過快請求 BLS API

            except Exception as e:
                logger.warning(f"  [BLS] {sid} fetch error: {e}")
                continue

        # 更新快取
        self._bls_cache = results
        self._bls_cache_time = now
        logger.info(f"[BLS] Fetched {len(results)} economic indicators")
        return results

    def fetch_economic_news(self) -> List[Dict]:
        """
        從財經媒體 RSS 抓取與經濟指標相關的新聞。
        來源: CNBC, WSJ, Bloomberg, MarketWatch, Yahoo Finance, FT, Seeking Alpha, TechNews, MacroMicro, Digitimes
        關鍵字: CPI, PPI, 失業率, 非農就業, 通膨, Fed, 聯準會, 利率, FOMC 等
        時間過濾: 一週內(7天)
        去重: 7日內相同標題不重複
        """
        import hashlib
        from datetime import timedelta
        
        now = datetime.now()
        
        # 清理超過 7 天的推播記錄
        if hasattr(self, "_economic_news_sent"):
            self._economic_news_sent = {
                k: v for k, v in self._economic_news_sent.items()
                if (now - v).days < 7
            }
        else:
            self._economic_news_sent = {}
        
        # 經濟指標相關新聞 RSS 來源 (改採與熱門財經新聞相同的 10 個媒體來源)
        economic_rss_sources = self.news_sources
        
        # 經濟指標關鍵字（英文 + 中文）
        economic_keywords = [
            # 英文關鍵字 - BLS 指標
            "cpi", "consumer price index", "inflation",
            "ppi", "producer price index",
            "unemployment rate", "jobless claims", "non-farm payroll",
            "nf payroll", "employment report", "jobs report",
            "labor department", "bureau of labor statistics",
            "bls", "inflation rate", "core cpi",
            # 英文關鍵字 - Fed / 聯準會
            "federal reserve", "fed", "fomc", "interest rate",
            "rate hike", "rate cut", "powell", "jerome powell",
            "monetary policy", "central bank", "rate decision",
            "fed meeting", "fed minutes", "dot plot",
            # 英文關鍵字 - 其他央行
            "ecb", "european central bank", "lagarde",
            "boj", "bank of japan", "kuroda", "ueda",
            "bank of england", "boe", "bailey",
            "pboc", "people's bank of china",
            # 中文關鍵字
            "消費者物價指數", "通膨", "通貨膨脹",
            "生產者物價指數",
            "失業率", "非農就業", "就業報告",
            "勞工部", "經濟數據", "經濟指標",
            "聯準會", "聯儲", "利率", "升息", "降息",
            "FOMC", "貨幣政策", "央行",
        ]
        
        results = []
        
        for source in economic_rss_sources:
            try:
                articles = self.fetch_rss_feed(source)
                for article in articles:
                    title = article.get("title", "").lower()
                    summary = article.get("summary", "").lower()
                    combined = title + " " + summary
                    
                    # 檢查是否包含經濟指標相關關鍵字
                    if not any(kw.lower() in combined for kw in economic_keywords):
                        continue
                    
                    # 時間過濾: 一週內
                    pub = article.get("published_parsed")
                    if pub:
                        try:
                            pub_dt = datetime(*pub[:6])
                            if (now - pub_dt).days > 7:
                                continue
                        except Exception:
                            pass
                    
                    # 去重
                    title_key = article.get("title", "")
                    dedup_key = hashlib.md5(title_key.encode("utf-8")).hexdigest()
                    if dedup_key in self._economic_news_sent:
                        continue
                    
                    results.append(article)
                    self._economic_news_sent[dedup_key] = now
                    
            except Exception as e:
                src_name = source.get("name", "unknown")
                logger.warning(f"[Economic News] {src_name} fetch error: {e}")
                continue

        # ── [2026-12-16] SemiAnalysis 免費文章做為來源之一 ────────────────
        # 與其他來源套用同一組 economic_keywords、7 日內、標題去重規則；
        # 通過過濾者才以一般新聞項目呈現（非額外附掛小節）。
        for it in self.fetch_semianalysis_free_articles():
            combined = (it['title'] + ' ' + it['summary']).lower()
            if not any(kw.lower() in combined for kw in economic_keywords):
                continue
            if (now - it['published']).days > 7:
                continue
            dedup_key = hashlib.md5(it['title'].encode("utf-8")).hexdigest()
            if dedup_key in self._economic_news_sent:
                continue
            self._economic_news_sent[dedup_key] = now
            results.append({
                'title':            it['title'],
                'title_zh':         it['title_zh'],
                'summary':          it['summary'],
                'summary_zh':       '',
                'source':           'SemiAnalysis',
                'link':             it['link'],
                'published':        it['published'].strftime('%Y-%m-%d %H:%M'),
                'published_parsed': it['published'].timetuple()[:6],
                'heat_score':       0,
            })

        # 排序: 最新的在前
        results.sort(key=lambda x: x.get("published_parsed", (0,)), reverse=True)

        # 在 fetch 階段預先翻譯前 12 篇（比照熱門新聞模式）。
        # 修正: 原本在 _format_economic_section 格式化時才 inline 翻譯,
        # 訊息組裝時連續 20 次呼叫 Google Translate 易被限流,失敗後直接殘留英文原文。
        # 再修正: 逐筆翻譯在 Render 上過慢，改為先用批次預翻譯填快取，
        #        之後逐筆讀取即命中快取（LLM 引擎一次可處理多筆）。
        # [2026-12-04] 使用者指定「只翻譯標題」：摘要不再送翻譯，
        # 顯示時經 _safe_summary_zh 降級回原文，節省 DeepL 一次性額度。
        _econ_texts = [article.get('title', '') for article in results[:12]]
        try:
            self.prefetch_translations(_econ_texts, batch_size=8)
        except Exception as e:
            logger.warning(f"[Economic News] prefetch error: {e}")

        for article in results[:12]:
            try:
                article['title_zh'] = self.translate_text(article.get('title', ''))
                article['summary_zh'] = ''
            except Exception as e:
                logger.warning(f"[Economic News] translate error: {e}")

        logger.info(f"[Economic News] Fetched {len(results)} related news articles")
        return results


    def _format_economic_section(self, indicators: List[Dict], economic_news: List[Dict] = None) -> str:
        """
        格式化經濟指標相關新聞區塊.
        從 10 個媒體 RSS 來源彙整經濟指標相關新聞.
        """
        section  = f"\n{'='*40}\n"
        section += "📊 <b>經濟指標相關新聞</b>\n"
        section += "(CPI / PPI / 失業率 / 非農就業 / Fed 利率決策 -- 媒體報導彙整)\n"
        section += f"{'='*40}\n\n"

        if indicators is None:
            section += "📭 目前無法取得 BLS 經濟數據(API 可能暫時無回應)\n"
            section += f"{'='*40}\n"
            return section

        # 按分類分組
        grouped: Dict[str, List[Dict]] = {}
        for item in indicators:
            grouped.setdefault(item['category'], []).append(item)

        cat_emoji = {'通膨': '📈', '就業': '👷'}
        for cat, items in grouped.items():
            emoji = cat_emoji.get(cat, '📊')
            section += f"{emoji} <b>【{cat}】</b>\n"
            for item in items:
                new_tag = " 🆕<b>最新發布</b>" if item['is_new'] else ""
                # 差值標記
                chg = item['change']
                if chg > 0:
                    chg_str = f"+{chg}"
                    chg_emoji = "⬆️"
                elif chg < 0:
                    chg_str = str(chg)
                    chg_emoji = "⬇️"
                else:
                    chg_str = "0"
                    chg_emoji = "➡️"
                unit = item['unit']
                val_display = (
                    f"{item['value']}%"   if unit == '%' else
                    f"{item['value']} 千人" if unit == '千人' else
                    item['value']
                )
                prev_display = (
                    f"{item['prev_value']}%" if unit == '%' and item['prev_value'] else
                    f"{item['prev_value']} 千人" if unit == '千人' and item['prev_value'] else
                    item['prev_value']
                ) if item['prev_value'] else 'N/A'

                section += (
                    f"  📌 <b>{item['name_zh']}</b>{new_tag}\n"
                    f"     期間: {item['period_zh']}  "
                    f"值: <b>{val_display}</b>  "
                    f"前期: {prev_display}  "
                    f"{chg_emoji} 變動: {chg_str}\n"
                    f"     英文: {item['name_en']}\n"
                )
            section += "\n"

        # 相關新聞 (來自財經媒體 RSS)
        if economic_news:
            section += f"{'='*40}\n"
            section += "📰 <b>經濟指標相關新聞</b>\n"
            section += f"{'='*40}\n\n"
            for article in economic_news[:10]:  # 最多顯示 10 篇
                link = article.get("link", "")
                published = article.get("published", "")
                summary = article.get("summary", "")[:200]

                # 使用 fetch 階段已翻譯的欄位（_safe_* 會自動過濾錯誤頁與翻譯失敗結果）
                title_zh = self._safe_title_zh(article)
                summary_zh = self._safe_summary_zh(article)

                section += f'  📌 <b><a href="{link}">{title_zh}</a></b>\n'
                if published:
                    section += f"     📅 {published}\n"
                if summary:
                    section += f"     📝 {summary_zh[:200]}...\n"
                section += "\n"
            section += "\n"

        section += f"{'='*40}\n"
        section += (
            "📰 資料來源: "
            "CNBC / WSJ / Bloomberg / MarketWatch / Yahoo Finance / "
            "FT / Seeking Alpha / TechNews / MacroMicro / Digitimes / SemiAnalysis\n"
        )
        section += "⚠️ 改採與熱門財經新聞相同的媒體 RSS 來源，不再使用官方 BLS API\n"
        return section

    # ── 每日熱門新聞:主題關鍵字白名單 ─────────────────────────────────────
    # 只保留標題或摘要中包含以下關鍵字的文章
    # 僅關注: 美股七巨頭 (Magnificent Seven)
    #         + OpenAI / SPCX(SpaceX) / ANT(Anthropic)
    # [2026-11-20] SPCX/ANT 追蹤以公司全名匹配（spacex/anthropic）；
    # 代碼 'spx'（S&P 500）與 'ant'（一般單字）易誤命中，不採用
    TOPIC_KEYWORDS = [
        # 七巨頭 - Apple
        'apple', 'aapl',
        # 七巨頭 - Microsoft
        'microsoft', 'msft',
        # 七巨頭 - NVIDIA
        'nvidia', 'nvda',
        # 七巨頭 - Google / Alphabet
        'google', 'alphabet', 'googl', 'goog',
        # 七巨頭 - Amazon
        'amazon', 'amzn',
        # 七巨頭 - Meta
        'meta', 'facebook',
        # 七巨頭 - Tesla
        'tesla', 'tsla',
        # OpenAI / SPCX(SpaceX) / ANT(Anthropic)
        'openai', 'spacex', 'anthropic',
    ]

    def _is_relevant_article(self, title: str, summary: str) -> bool:
        """判斷文章是否提及七巨頭或 OpenAI/SpaceX/Anthropic"""
        text = (title + ' ' + summary).lower()
        return any(kw in text for kw in self.TOPIC_KEYWORDS)

    def get_top_articles(self) -> List[Dict]:
        """獲取熱門文章 Top 10（僅限七巨頭 + OpenAI/SpaceX/Anthropic）"""
        all_articles = []

        # 从所有源获取文章
        for source in self.news_sources:
            articles = self.fetch_rss_feed(source)
            all_articles.extend(articles)

        # ── [2026-12-16] SemiAnalysis 免費文章做為來源之一 ─────────────────
        # 與其他 RSS 來源一樣轉成相同結構後，共用下方 TOPIC_KEYWORDS 過濾
        # （七巨頭 + OpenAI/SpaceX/Anthropic）與熱度排序，不另設附掛區塊。
        for it in self.fetch_semianalysis_free_articles():
            age_hours = (datetime.now() - it['published']).total_seconds() / 3600
            all_articles.append({
                'source':     'SemiAnalysis',
                'base_url':   'https://newsletter.semianalysis.com',
                'title':      it['title'],
                'title_zh':   it['title_zh'],
                'link':       it['link'],
                'summary':    it['summary'],
                'published':  it['published'],
                'heat_score': max(0, 100 - age_hours * 2)
                              + min(len(it['summary']) / 100, 50),
            })

        # ── 主題過濾:只保留相關文章 ───────────────────────────────────────
        before = len(all_articles)
        all_articles = [
            a for a in all_articles
            if self._is_relevant_article(a['title'], a.get('summary', ''))
        ]
        after = len(all_articles)
        logger.info(f"Topic filter: {before} → {after} articles (removed {before - after} off-topic)")

        # 按热度分数排序
        all_articles.sort(key=lambda x: x['heat_score'], reverse=True)

        # 取前10名
        top_10 = all_articles[:10]

        # 批次預翻譯填快取（Render 上逐筆翻譯需數百分鐘，必須先批次處理）
        try:
            self.prefetch_translations(
                [x for a in top_10 for x in (a.get('title', ''), a.get('summary', ''))])
        except Exception as e:
            logger.warning(f"Top articles prefetch failed: {e}")

        # 添加排名并翻译
        # [2026-12-04] 只翻譯標題；摘要顯示時降級回英文原文
        for i, article in enumerate(top_10, 1):
            article['rank'] = i
            article['title_zh'] = self.translate_text(article['title'])
            article['summary_zh'] = ''

        return top_10

    # 名人交易新聞的判定採三層：
    #   1) 命中排除語（貿易政策／關稅）→ 直接剔除
    #   2) 命中任一「揭露名詞」→ 通過
    #   3) 否則須「交易動詞 + 證券詞」同時命中 → 通過
    # 這樣可避免「money buys happiness」這類含動詞但非交易的標題誤入。
    VIP_DISCLOSURE_TERMS = [
        'discloses', 'disclosed', 'disclosure', 'filing', 'filings', '13f',
        'insider', 'portfolio', 'holdings', 'stake', 'ownership',
        'position in', 'stock trade', 'stock trades', 'stock holdings',
        'stock transaction', 'transaction',
    ]

    VIP_ACTION_VERBS = [
        'bought', 'sold', 'buys', 'sells', 'purchase', 'purchased',
        'acquires', 'acquired', 'divested', 'owns', 'invests', 'investing',
        'dumped', 'trims', 'trimmed', 'loads up', 'loading up', 'adds to',
    ]

    VIP_SECURITY_WORDS = [
        'stock', 'stocks', 'shares', 'share', 'etf', 'options', 'futures',
        'crypto', 'bitcoin', 'bond', 'equity', 'stake', 'portfolio',
        'warrant',
    ]

    # 命中即排除：關稅／貿易政策類用語（非個股交易）
    VIP_EXCLUDE_PHRASES = [
        'trade talks', 'trade talk', 'trade deal', 'trade deficit', 'trade war',
        'trade regime', 'trade policy', 'trade pact', 'trade agreement',
        'trade negotiation', 'trade surplus', 'trade dispute', 'trade barrier',
        'trade route', 'trade relationship', 'trade ties',
        'tariff', 'tariffs',
    ]

    def _norm_news_title(self, title: str) -> str:
        """Google News 標題格式為 'Title - Source'，去尾端來源並正規化，供去重使用"""
        t = _re.sub(r'\s*-\s*[^-]{2,60}$', '', (title or '').strip())
        return _re.sub(r'\s+', ' ', t).strip().lower()

    # LLM 譯名與本專案既有用語對齊（分類名為「裴洛西夫婦」、13F 區塊用「波克夏·哈薩威」）
    VIP_TERM_FIXES = [
        ('佩洛西', '裴洛西'),
        ('伯克希爾·哈撒韋', '波克夏·哈薩威'),
        ('伯克希爾哈撒韋', '波克夏·哈薩威'),
    ]

    def _localize_vip_terms(self, text: str) -> str:
        """統一推播中的常見譯名（避免同一人物在不同區塊名稱不一致）"""
        out = text or ''
        for src, dst in self.VIP_TERM_FIXES:
            out = out.replace(src, dst)
        return out

    def _vip_is_trade_news(self, text: str) -> bool:
        """判斷文字是否屬名人「交易揭露」性質（排除關稅／貿易政策類用語）"""
        low = (text or '').lower()
        if any(p in low for p in self.VIP_EXCLUDE_PHRASES):
            return False
        if any(t in low for t in self.VIP_DISCLOSURE_TERMS):
            return True
        if (any(v in low for v in self.VIP_ACTION_VERBS) and
                any(s in low for s in self.VIP_SECURITY_WORDS)):
            return True
        return False

    def _match_politician(self, text: str) -> Dict:
        """
        檢查文字是否包含追蹤名人,回傳匹配到的 {'name': ..., 'category': ...}
        未匹配則回傳空 dict
        """
        text_lower = text.lower()
        for target in self.vip_targets:
            for kw in target['keywords']:
                if kw in text_lower:
                    return {'name': target['name'], 'category': target['category']}
        return {}

    def _fetch_vip_google_news(self) -> List[Dict]:
        """以 Google News 查詢式 RSS 抓取名人交易新聞（每組一個分類查詢）

        查詢式來源可精準撈到特定名人的交易揭露報導（實測單一查詢可回 100 筆），
        遠優於在一般市場頭條 RSS 中被動等待關鍵字命中（實測命中率趨近 0）。
        """
        items: List[Dict] = []
        seen = set()
        for group, query in self.vip_news_queries:
            url = ('https://news.google.com/rss/search?q=' + urllib.parse.quote(query) +
                   '&hl=en-US&gl=US&ceid=US:en')
            try:
                feed = feedparser.parse(url)
            except Exception as e:
                logger.warning(f"  [GNews:{group}] feed error: {e}")
                continue
            logger.info(f"  [GNews:{group}] entries: {len(feed.entries)}")
            for entry in feed.entries[:100]:
                title = entry.get('title', '')
                if self._is_error_title(title):
                    continue
                # 僅以「去來源後綴」的標題判定：
                #   Google News 的 summary 多為標題複述易混入雜訊；
                #   標題尾端的來源名（如 - Business Insider）含 'insider' 會誤觸揭露詞。
                judge = self._norm_news_title(title)
                matched = self._match_politician(judge)
                if not matched:
                    continue
                if not self._vip_is_trade_news(judge):
                    continue
                published_raw = entry.get('published_parsed')
                if not published_raw:
                    continue
                try:
                    pub_date = datetime(*published_raw[:6])
                except Exception:
                    continue
                if (datetime.now() - pub_date).days > self.vip_max_age_days:
                    continue
                norm_key = (self._norm_news_title(title), matched['name'])
                if norm_key in seen:
                    continue
                seen.add(norm_key)
                src_name = 'Google News'
                try:
                    src_name = (entry.get('source') or {}).get('title') or 'Google News'
                except Exception:
                    pass
                items.append({
                    'source':     src_name,
                    'politician': matched['name'],
                    'category':   matched['category'],
                    'title':      title,
                    'title_zh':   '',
                    'link':       entry.get('link', ''),
                    'published':  pub_date,
                })
        logger.info(f"  [GNews] 名人交易命中: {len(items)}")
        return items

    def fetch_politician_trades(self) -> List[Dict]:
        """
        抓取名人交易相關新聞：Google News 查詢式來源 + 一般財經媒體 RSS 關鍵字過濾.
        
        來源:
          1. CNBC RSS(關鍵字過濾)
          2. Wall Street Journal RSS(關鍵字過濾)
        
        回傳每筆格式:
        {
          'source': str,
          'politician': str,   # 顯示名稱
          'category': str,     # 分類
          'title': str,
          'title_zh': str,    # 中文翻譯
          'link': str,        # 來源網址
          'published': datetime,
        }
        """
        logger.info("Fetching VIP trade news (Google News queries + media RSS)...")

        # ── 1. Google News 查詢式來源（主要來源，2026-10-12 新增）──────────
        # 舊版只掃一般市場頭條 RSS，名人交易屬低頻事件，實測命中率趨近 0。
        results = self._fetch_vip_google_news()
        seen_links = {it['link'] for it in results}
        seen_norm = {(self._norm_news_title(it['title']), it['politician']) for it in results}

        # ── 從所有新聞來源(CNBC、WSJ、Reuters、Morningstar、Schwab 等)抓取相關新聞 ──
        for src in self.news_sources:
            try:
                feed = feedparser.parse(src['rss_url'])
                logger.info(f"  [{src['name']}] entries: {len(feed.entries)}")
                
                for entry in feed.entries[:50]:
                    title = entry.get('title', '')
                    # ── 過濾錯誤頁標題 ──────────────────────────────────
                    if self._is_error_title(title):
                        logger.warning(f"  [{src['name']}] Skipping error-page entry: {title!r}")
                        continue
                    summary = self._clean_html(entry.get('summary', entry.get('description', '')))
                    link = entry.get('link', '')
                    combined = f"{title} {summary}"

                    # 檢查是否匹配追蹤的名人
                    matched = self._match_politician(combined)
                    if not matched:
                        continue

                    # 名人交易判定（揭露名詞、或交易動詞+證券詞；排除關稅類用語）
                    if not self._vip_is_trade_news(combined):
                        continue

                    # 去重（連結 + 標題正規化，避免同一則新聞多家媒體轉載重複）
                    norm_key = (self._norm_news_title(title), matched['name'])
                    if link in seen_links or norm_key in seen_norm:
                        continue
                    seen_links.add(link)
                    seen_norm.add(norm_key)

                    # 取得發布時間（限近 N 天，查詢式來源會回大量舊聞）
                    published_raw = entry.get('published_parsed')
                    pub_date = datetime(*published_raw[:6]) if published_raw else datetime.now()
                    if (datetime.now() - pub_date).days > self.vip_max_age_days:
                        continue
                    results.append({
                        'source':    src['name'],
                        'politician': matched['name'],
                        'category':  matched['category'],
                        'title':     title,
                        'title_zh':  '',  # 稍後翻譯
                        'link':      link,
                        'published': pub_date,
                    })
            except Exception as e:
                logger.warning(f"  [{src['name']}] keyword filter error: {e}")

        # ── [2026-12-16] SemiAnalysis 免費文章做為來源之一 ────────────────
        # 與其他來源相同：須通過 _match_politician 與 _vip_is_trade_news 過濾。
        for it in self.fetch_semianalysis_free_articles():
            title = it['title']
            combined = f"{title} {it['summary']}"
            matched = self._match_politician(combined)
            if not matched or not self._vip_is_trade_news(combined):
                continue
            link = it['link']
            norm_key = (self._norm_news_title(title), matched['name'])
            if link in seen_links or norm_key in seen_norm:
                continue
            seen_links.add(link)
            seen_norm.add(norm_key)
            if (datetime.now() - it['published']).days > self.vip_max_age_days:
                continue
            results.append({
                'source':     'SemiAnalysis',
                'politician': matched['name'],
                'category':   matched['category'],
                'title':      title,
                'title_zh':   it['title_zh'],
                'link':       link,
                'published':  it['published'],
            })

        # ── 補充 MacroMicro 財經M平方(科技名人/總經相關)──────────────────
        try:
            mm_feed = feedparser.parse('https://www.macromicro.me/feed')
            for entry in mm_feed.entries[:40]:
                title = entry.get('title', '')
                # ── 過濾錯誤頁標題 ──────────────────────────────────────
                if self._is_error_title(title):
                    continue
                combined = title.lower()
                matched = self._match_politician(combined)
                if not matched:
                    continue
                if not self._vip_is_trade_news(combined):
                    continue
                link = entry.get('link', '')
                norm_key = (self._norm_news_title(title), matched['name'])
                if link in seen_links or norm_key in seen_norm:
                    continue
                seen_links.add(link)
                seen_norm.add(norm_key)
                pub_date = now
                try:
                    if entry.get('published_parsed'):
                        pub_date = datetime(*entry.published_parsed[:6])
                except Exception:
                    pass
                if (datetime.now() - pub_date).days > self.vip_max_age_days:
                    continue
                results.append({
                    'source':    'MacroMicro 財經M平方',
                    'politician': matched['name'],
                    'category':  matched['category'],
                    'title':     title,
                    'title_zh':  '',
                    'link':      link,
                    'published': pub_date,
                })
        except Exception as e:
            logger.warning(f"  [MacroMicro VIP] error: {e}")

        # 按發布時間排序(最新優先)
        results.sort(key=lambda x: x['published'], reverse=True)

        # 每位名人限額，避免單一人物（如 Cathie Wood）洗版；取前 20 筆
        per_person: Dict[str, int] = {}
        limited: List[Dict] = []
        for item in results:
            cnt = per_person.get(item['politician'], 0)
            if cnt >= self.vip_max_per_person:
                continue
            per_person[item['politician']] = cnt + 1
            limited.append(item)
        results = limited[:20]

        # 批次預翻譯填快取
        try:
            self.prefetch_translations([it.get('title', '') for it in results])
        except Exception as e:
            logger.warning(f"VIP trade prefetch failed: {e}")

        # 翻譯標題
        for item in results:
            item['title_zh'] = self.translate_text(item['title'])

        logger.info(f"VIP trade news found: {len(results)}")
        return results

    def _format_politician_trades_section(self, trades: List[Dict]) -> str:
        """格式化名人金融交易揭露訊息區塊(按分類分組)"""
        section  = f"\n{'='*40}\n"
        section += "🌟 <b>名人金融交易動態揭露</b>\n"
        section += "(政界 ／ 國會交易 ／ 科技名人 ／ 政商名人 ／ 投資大師)\n"
        section += f"{'='*40}\n\n"

        if not trades:
            section += "📭 目前無名人金融交易相關資訊\n"
        else:
            # 按分類分組
            category_order = ['川普家族', '裴洛西夫婦', '國會交易', '科技名人', '政商名人', '投資大師']
            category_emoji = {
                '川普家族':  '🏛️',
                '裴洛西夫婦': '🏛️',
                '國會交易':  '🏛️',
                '科技名人':  '💻',
                '政商名人':  '🏢',
                '投資大師':  '💰',
            }

            # 收集各分類資料
            grouped: Dict[str, List[Dict]] = {}
            for item in trades:
                cat = item.get('category', '其他')
                grouped.setdefault(cat, []).append(item)

            # 依照預設順序輸出
            output_categories = [c for c in category_order if c in grouped]
            # 若有未預期分類,附加於末尾
            for cat in grouped:
                if cat not in output_categories:
                    output_categories.append(cat)

            idx = 1
            for cat in output_categories:
                emoji = category_emoji.get(cat, '📌')
                section += f"{emoji} <b>【{cat}】</b>\n"
                for item in grouped[cat]:
                    pub_str   = item['published'].strftime('%m/%d %H:%M')
                    title_zh  = self._localize_vip_terms(self._safe_title_zh(item))
                    section += (
                        f"  #{idx} 👤 <b>{html.escape(item['politician'])}</b>  "
                        f"[{html.escape(item['source'])}]  {pub_str}\n"
                        f"     📌 <a href=\"{html.escape(item['link'])}\">{html.escape(title_zh)}</a>\n"
                        f"     🔤 {html.escape(item['title'])}\n\n"
                    )
                    idx += 1

        section += f"{'='*40}\n"
        section += (
            "📊 資料來源: Google News 查詢（CNBC ／ 華爾街日報 ／ Bloomberg ／ "
            "MarketWatch ／ Yahoo Finance ／ Benzinga ／ MarketBeat ／ "
            "SemiAnalysis 等財經媒體／研究來源報導）\n"
        )
        section += f"🕐 收錄範圍: 近 {self.vip_max_age_days} 天內之名人交易相關報導\n"
        section += "📋 官方持倉數據: 詳見下方 SEC 13F 官方申報區塊\n"
        section += "⚠️ 註: 本區塊數據來自財經媒體報導,非官方交易揭露\n"
        return section

    def _match_13f_institution(self, text: str) -> Optional[Dict]:
        """
        檢查文字是否提及任何 13F 監控機構,回傳匹配到的機構資訊 dict,
        未匹配則回傳 None.
        """
        text_lower = text.lower()
        for inst in self.institutions_13f:
            for kw in inst.get('keywords', []):
                if kw in text_lower:
                    return inst
        return None

    def fetch_13f_media_news(self) -> List[Dict]:
        """
        從 CNBC 和 WSJ RSS 抓取與 13F 監控機構相關的媒體報導.

        篩選邏輯:
          1. 文章標題或摘要包含任一機構關鍵字(berkshire、buffett、cathie wood…)
          2. 同時包含投資 / 持倉 / 申報相關關鍵字
          3. 只保留 30 天內的文章(13F 報告季度性,新聞週期較長)
          4. 按發布時間降序,最多回傳 20 筆

        回傳每筆格式:
        {
          'source':        str,       # 'CNBC' / 'Wall Street Journal'
          'institution':   str,       # 機構顯示名稱(中文)
          'category':      str,       # 分類
          'title':         str,       # 英文標題
          'title_zh':      str,       # 中文翻譯標題
          'summary_zh':    str,       # 中文摘要(前150字)
          'link':          str,       # 文章 URL
          'published':     datetime,
        }
        """
        logger.info("Fetching 13F-related media news from CNBC, WSJ, Bloomberg, MarketWatch, FT, Seeking Alpha...")
        results = []
        seen_links: set = set()

        # 投資 / 持倉 / 13F 申報相關關鍵字
        invest_keywords = [
            '13f', 'filing', 'holdings', 'portfolio', 'position',
            'stake', 'buys', 'sells', 'bought', 'sold', 'invested',
            'invest', 'acquisition', 'divest', 'increased', 'decreased',
            'added', 'reduced', 'shares', 'quarter', 'fund', 'hedge fund',
            'sec filing', 'disclosure', 'owns', 'holding',
        ]

        for src in self.news_sources:
            try:
                feed = feedparser.parse(src['rss_url'])
                logger.info(f"  [13F Media] [{src['name']}] entries: {len(feed.entries)}")

                for entry in feed.entries[:50]:
                    title   = entry.get('title', '')
                    # ── 過濾錯誤頁標題 ──────────────────────────────────
                    if self._is_error_title(title):
                        logger.warning(f"  [13F Media] [{src['name']}] Skipping error-page entry: {title!r}")
                        continue
                    summary = self._clean_html(entry.get('summary', entry.get('description', '')))
                    link    = entry.get('link', '')
                    combined = f"{title} {summary}"

                    # ① 必須提及監控機構
                    matched_inst = self._match_13f_institution(combined)
                    if not matched_inst:
                        continue

                    # ② 必須含投資相關關鍵字
                    if not any(kw in combined.lower() for kw in invest_keywords):
                        continue

                    # ③ 去重
                    if link in seen_links:
                        continue
                    seen_links.add(link)


                    # ④ 取得發布時間(不限天數,永遠顯示最新內容)
                    published_raw = entry.get('published_parsed')
                    pub_date = datetime(*published_raw[:6]) if published_raw else datetime.now()

                    results.append({
                        'source':      src['name'],
                        'institution': matched_inst['display_name'],
                        'full_name':   matched_inst['name'],
                        'category':    matched_inst['category'],
                        'title':       title,
                        'title_zh':    '',    # 稍後翻譯
                        'summary':     summary[:300] if summary else '',
                        'summary_zh':  '',    # 稍後翻譯
                        'link':        link,
                        'published':   pub_date,
                    })

            except Exception as e:
                logger.warning(f"  [13F Media] [{src['name']}] error: {e}")

        # ── 補充 MacroMicro 財經M平方(13F 機構相關)───────────────────────
        try:
            mm_feed = feedparser.parse('https://www.macromicro.me/feed')
            for entry in mm_feed.entries[:40]:
                title    = entry.get('title', '')
                # ── 過濾錯誤頁標題 ──────────────────────────────────────
                if self._is_error_title(title):
                    continue
                combined = title.lower()
                matched_inst = self._match_13f_institution(combined)
                if not matched_inst:
                    continue
                if not any(kw in combined for kw in invest_keywords):
                    continue
                link = entry.get('link', '')
                if link in seen_links:
                    continue
                seen_links.add(link)
                pub_date = now
                try:
                    if entry.get('published_parsed'):
                        pub_date = datetime(*entry.published_parsed[:6])
                except Exception:
                    pass
                results.append({
                    'source':      'MacroMicro 財經M平方',
                    'institution': matched_inst['display_name'],
                    'full_name':   matched_inst['name'],
                    'category':    matched_inst['category'],
                    'title':       title,
                    'title_zh':    '',
                    'summary':     '',
                    'summary_zh':  '',
                    'link':        link,
                    'published':   pub_date,
                })
        except Exception as e:
            logger.warning(f"  [MacroMicro 13F] error: {e}")

        # 按發布時間降序,取前 20 筆
        results.sort(key=lambda x: x['published'], reverse=True)
        results = results[:20]

        # 批次預翻譯填快取
        try:
            self.prefetch_translations(
                [x for it in results for x in (it.get('title', ''), it.get('summary', ''))])
        except Exception as e:
            logger.warning(f"13F media prefetch failed: {e}")

        # 翻譯標題（[2026-12-04] 只翻標題，摘要保留原文；本區塊目前已停用）
        for item in results:
            item['title_zh']   = self.translate_text(item['title'])
            item['summary_zh'] = ''

        logger.info(f"13F media news found: {len(results)}")
        return results

    def _format_13f_media_section(self, media_news: List[Dict]) -> str:
        """
        格式化 CNBC / WSJ 對 13F 機構的媒體報導區塊(按機構分組).
        附中文標題、中文摘要、英文原標、發布時間與來源連結.
        """
        section  = f"\n{'─'*40}\n"
        section += "📰 <b>媒體追蹤報導</b>(CNBC ／ 華爾街日報 ／ Bloomberg ／ MarketWatch ／ FT ／ Seeking Alpha ／ MacroMicro)\n"
        section += f"{'─'*40}\n\n"

        if not media_news:
            section += "📭 目前無 13F 機構相關媒體報導\n"
            return section

        # 按機構分組
        grouped: Dict[str, List[Dict]] = {}
        for item in media_news:
            key = item['institution']
            grouped.setdefault(key, []).append(item)

        # 依照 institutions_13f 順序輸出
        inst_order = [i['display_name'] for i in self.institutions_13f]
        output_keys = [k for k in inst_order if k in grouped]
        for k in grouped:
            if k not in output_keys:
                output_keys.append(k)

        for inst_name in output_keys:
            articles = grouped[inst_name]
            section += f"  🏦 <b>{inst_name}</b>({len(articles)} 篇)\n"
            for idx, art in enumerate(articles, 1):
                pub_str   = art['published'].strftime('%m/%d %H:%M')
                title_zh  = self._safe_title_zh(art)
                summary_zh = self._safe_summary_zh(art)
                src_tag   = '📊' if art['source'] == 'CNBC' else '📰'

                section += (
                    f"  {src_tag} <b>#{idx}</b> [{html.escape(art['source'])}]  {pub_str}\n"
                    f"     <b><a href=\"{html.escape(art['link'])}\">{html.escape(title_zh)}</a></b>\n"
                )
                if summary_zh:
                    # 截取前100字避免訊息過長
                    excerpt = summary_zh[:100] + ('…' if len(summary_zh) > 100 else '')
                    section += f"     {html.escape(excerpt)}\n"
                section += (
                    f"     🔤 {html.escape(art['title'])}\n\n"
                )

        return section

    def _fetch_latest_13f_accession(self, cik: str) -> Optional[str]:
        """
        透過 SEC EDGAR submissions API 取得指定 CIK 最新一筆 13F-HR 的 accession number.
        回傳格式:'0001234567-25-000001';若找不到則回傳 None.
        """
        cik_padded = cik.lstrip('0').zfill(10)
        url = f"https://data.sec.gov/submissions/CIK{cik_padded}.json"
        headers = {'User-Agent': 'WorkBuddy Monitor admin@workbuddy.com'}
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            filings = data.get('filings', {}).get('recent', {})
            forms = filings.get('form', [])
            accessions = filings.get('accessionNumber', [])
            dates = filings.get('filingDate', [])
            # 依索引找最近一筆 13F-HR(非修正版 13F-HR/A 優先找原始版本)
            for i, form in enumerate(forms):
                if form == '13F-HR':
                    return accessions[i].replace('-', ''), dates[i]
            # 若無原始版本,嘗試找修正版
            for i, form in enumerate(forms):
                if form == '13F-HR/A':
                    return accessions[i].replace('-', ''), dates[i]
        except Exception as e:
            logger.warning(f"  [13F] Failed to get accession for CIK {cik}: {e}")
        return None, None

    def _parse_13f_xml(self, cik: str, accession_no: str) -> List[Dict]:
        """
        下載並解析 13F-HR 的 XML 持倉明細(infoTable),
        回傳持倉列表,每筆格式:
        {
          'ticker_name': str,   # 公司名稱
          'shares': int,        # 持股數量
          'value': int,         # 市值(千美元)
          'option_type': str,   # 'Put'/'Call'/'None'(選擇權)
          'transaction_type': str,  # 從比較前後期推算(若無則 'unknown')
        }
        """
        # 先取得文件索引,找到 XML 主文件 URL
        cik_num = cik.lstrip('0')
        idx_url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik_num}/"
            f"{accession_no[:10]}-{accession_no[10:12]}-{accession_no[12:]}/"
            f"{accession_no[:10]}-{accession_no[10:12]}-{accession_no[12:]}-index.htm"
        )
        # 標準化 accession_no 格式
        an = accession_no  # 已去除 '-',18 位
        an_fmt = f"{an[:10]}-{an[10:12]}-{an[12:]}"  # 格式:0001067983-25-000001
        base_url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{an}/"
        headers = {'User-Agent': 'WorkBuddy Monitor admin@workbuddy.com'}

        try:
            # ── 步驟1:從 EDGAR 文件索引取得所有 XML 連結 ────────────────────
            # SEC 13F-HR 包含兩個 XML:
            #   primary_doc.xml   → 封面頁(不含持倉)
            #   infotable / *.xml → 真正的持倉明細(infoTable)
            index_url = f"{base_url}{an_fmt}-index.htm"
            resp = requests.get(index_url, headers=headers, timeout=15)
            xml_filename = None

            if resp.ok:
                import re as _re2
                # 收集所有 .xml href(排除 xslt/stylesheet/xslForm 樣式表)
                all_xml_hrefs = _re2.findall(
                    r'href=["\']([^"\']+\.xml)["\']', resp.text, _re2.IGNORECASE
                )
                candidates = []
                for href in all_xml_hrefs:
                    fname = href.split('/')[-1].lower()
                    # 排除樣式表路徑(含 xslForm 目錄)
                    if 'xslt' in fname or 'stylesheet' in fname or 'xslform' in href.lower():
                        continue
                    # 排除封面頁
                    if fname == 'primary_doc.xml':
                        continue
                    candidates.append(href.split('/')[-1])

                if candidates:
                    # 優先選含 infotable / 13f 字樣的,否則取第一個
                    for c in candidates:
                        if 'infotable' in c.lower() or '13f' in c.lower():
                            xml_filename = c
                            break
                    if not xml_filename:
                        xml_filename = candidates[0]

            if not xml_filename:
                # Fallback:常見命名
                xml_filename = 'infotable.xml'

            xml_url = f"{base_url}{xml_filename}"
            xml_resp = requests.get(xml_url, headers=headers, timeout=20)
            if not xml_resp.ok:
                # 再試其他常見名稱
                for fallback in ['infotable.xml', 'form13fInfoTable.xml']:
                    xml_url = f"{base_url}{fallback}"
                    xml_resp = requests.get(xml_url, headers=headers, timeout=20)
                    if xml_resp.ok:
                        break

            if not xml_resp.ok:
                logger.warning(f"  [13F] Cannot download XML for {cik} {an_fmt}")
                return []

            holdings = []
            # ── namespace-aware XML 解析 ───────────────────────────────────
            # SEC 不同機構提交的 13F XML 命名空間格式不一致,
            # 用 namespace-aware 方式先嘗試,失敗再用移除命名空間的 fallback
            _NS13F = 'http://www.sec.gov/edgar/document/thirteenf/informationtable'

            try:
                root = ET.fromstring(xml_resp.content)
            except ET.ParseError:
                # fallback:移除命名空間後再解析
                import re as _re_fb
                xml_text = _re_fb.sub(r'\sxmlns(?::\w+)?="[^"]*"', '', xml_resp.text)
                xml_text = _re_fb.sub(r'<(\w+):', '<', xml_text)
                xml_text = _re_fb.sub(r'</(\w+):', '</', xml_text)
                root = ET.fromstring(xml_text)

            # 找 infoTable(先用命名空間,再用無前綴)
            entries = root.findall(f'.//{{{_NS13F}}}infoTable')
            if not entries:
                entries = list(root.iter('infoTable'))

            def _find_text(entry, tag):
                # 依序嘗試:命名空間直接子節點 → 無命名空間直接子節點
                #          → 命名空間遞迴 → 無命名空間遞迴
                # (sshPrnamt 巢狀於 shrsOrPrnAmt 之下,必須遞迴才能找到)
                for path in (f'{{{_NS13F}}}{tag}', tag,
                             f'.//{{{_NS13F}}}{tag}', f'.//{tag}'):
                    el = entry.find(path)
                    if el is not None:
                        return el.text.strip() if el.text else ''
                return ''

            for entry in entries:
                name = _find_text(entry, 'nameOfIssuer')
                try:
                    value = int(_find_text(entry, 'value').replace(',', ''))
                except Exception:
                    value = 0
                try:
                    shares = int(_find_text(entry, 'sshPrnamt').replace(',', ''))
                except Exception:
                    shares = 0
                option_type = _find_text(entry, 'putCall')
                if name and (value > 0 or shares > 0):
                    holdings.append({
                        'ticker_name': name,
                        'shares': shares,
                        'value': value,       # 千美元
                        'option_type': option_type,
                    })
            return holdings

        except Exception as e:
            logger.warning(f"  [13F] XML parse error for {cik}: {e}")
            return []

    def fetch_all_13f_trades(self) -> List[Dict]:
        """
        抓取所有監控機構的最新 13F 申報,
        取得前5大持倉(按市值)並標記增減倉(本期 vs 上期對比).

        回傳每筆格式:
        {
          'institution': str,       # 機構顯示名稱
          'category': str,          # 分類
          'filing_date': str,       # 申報日期
          'report_period': str,     # 報告截止日(季度末)
          'top_holdings': [         # 前5大持倉
            {
              'rank': int,
              'ticker_name': str,
              'value_usd_k': int,   # 市值(千美元)
              'shares': int,
              'option_type': str,
            }
          ],
          'total_holdings_count': int,
          'source_url': str,
        }
        """
        # 快取機制:避免同一天多次重複爬取
        now = datetime.now()
        if (self._13f_cache_time and
                (now - self._13f_cache_time).total_seconds() < self._13f_cache_ttl_hours * 3600 and
                self._13f_cache):
            logger.info("  [13F] Using cached data")
            return list(self._13f_cache.values())

        logger.info("Fetching 13F filings from SEC EDGAR...")
        results = []

        for inst in self.institutions_13f:
            cik = inst['cik']
            name = inst['display_name']
            logger.info(f"  [13F] Fetching {name} (CIK: {cik})...")
            try:
                accession, filing_date = self._fetch_latest_13f_accession(cik)
                if not accession:
                    logger.warning(f"  [13F] No 13F found for {name}")
                    continue

                cik_num = cik.lstrip('0')
                an_fmt = f"{accession[:10]}-{accession[10:12]}-{accession[12:]}"
                source_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik_num}&type=13F&dateb=&owner=include&count=5"

                holdings = self._parse_13f_xml(cik, accession)
                if not holdings:
                    logger.warning(f"  [13F] No holdings parsed for {name}")
                    continue

                # 按市值降序排序,取前5
                holdings.sort(key=lambda x: x['value'], reverse=True)
                top5 = holdings[:5]
                for i, h in enumerate(top5, 1):
                    h['rank'] = i
                    # 翻譯延後到機構迴圈結束後批次處理（見下方），
                    # 避免在 Render 上逐筆翻譯拖慢整體抓取。

                # 計算申報距今天數(供顯示用,不再作為跳過依據)
                filing_age_days = None
                is_recent_filing = True
                if filing_date:
                    try:
                        fd = datetime.strptime(filing_date, '%Y-%m-%d')
                        filing_age_days = (datetime.now() - fd).days
                    except Exception:
                        pass

                # 組成 accession 格式連結(直接指向 SEC 申報文件索引頁)
                an_url = f"{accession[:10]}-{accession[10:12]}-{accession[12:]}"
                filing_url = (
                    f"https://www.sec.gov/cgi-bin/browse-edgar?"
                    f"action=getcompany&CIK={cik_num}&type=13F&dateb=&owner=include&count=5"
                )
                direct_filing_url = (
                    f"https://www.sec.gov/Archives/edgar/data/{cik_num}/"
                    f"{accession}/{an_url}-index.htm"
                )

                results.append({
                    'institution': inst['display_name'],
                    'full_name': inst['name'],
                    'category': inst['category'],
                    'filing_date': filing_date or '未知',
                    'filing_age_days': filing_age_days,
                    'is_recent_filing': is_recent_filing,
                    'top_holdings': top5,
                    'total_holdings_count': len(holdings),
                    'source_url': source_url,
                    'direct_filing_url': direct_filing_url,
                    'cik': cik_num,
                })

                # 避免請求太頻繁
                time.sleep(0.5)

            except Exception as e:
                logger.error(f"  [13F] Error processing {name}: {e}")
                continue

        # 批次翻譯所有持倉公司名稱（先填快取，再逐筆取用即命中快取）
        _all_names = [h.get('ticker_name', '') for r in results
                      for h in r.get('top_holdings', [])]
        if _all_names:
            try:
                self.prefetch_translations(_all_names, require_sentence=False)
            except Exception as e:
                logger.warning(f"[13F] holdings prefetch failed: {e}")
        for r in results:
            for h in r.get('top_holdings', []):
                try:
                    h['ticker_name_zh'] = self._translate_company_name(h.get('ticker_name', ''))
                except Exception:
                    h['ticker_name_zh'] = h.get('ticker_name', '')

        # 更新快取
        self._13f_cache = {r['cik']: r for r in results}
        self._13f_cache_time = now

        logger.info(f"13F fetch done -- {len(results)} institutions")
        return results

    def _format_13f_section(self, filings_13f: List[Dict],
                             media_news: List[Dict] = None) -> str:
        """格式化 SEC 官方 13F 持倉揭露 + 媒體報導整合區塊"""
        section  = f"\n{'='*40}\n"
        section += "📋 <b>SEC 官方 13F 機構持倉揭露</b>\n"
        section += "(每季申報,數據來自美國證管會 EDGAR 官方)\n"
        section += f"{'='*40}\n\n"

        if not filings_13f:
            section += "📭 目前無法取得 13F 持倉資料(SEC 伺服器可能暫時無回應)\n"
        else:
            category_order = ['投資大師', '科技名人', '主權基金']
            category_emoji = {'投資大師': '💰', '科技名人': '💻', '主權基金': '🏛️'}

            # 超過 180 天（半年）的機構先分離出來，不顯示持倉
            STALE_DAYS = 180
            stale_institutions = []
            for item in filings_13f:
                age = item.get('filing_age_days')
                if age is not None and age > STALE_DAYS:
                    stale_institutions.append(item)
            active_filings = [x for x in filings_13f if x not in stale_institutions]

            # 重新分組（只用 active_filings）
            grouped = {}
            for item in active_filings:
                cat = item.get('category', '其他')
                grouped.setdefault(cat, []).append(item)

            output_cats = [c for c in category_order if c in grouped]
            for cat in grouped:
                if cat not in output_cats:
                    output_cats.append(cat)

            for cat in output_cats:
                emoji = category_emoji.get(cat, '📌')
                section += f"{emoji} <b>【{cat}】</b>\n"
                for inst in grouped[cat]:
                    # 機構標題行:名稱 + 申報日(附距今天數)+ 持倉總數 + 直達申報文件連結
                    direct_url = inst.get('direct_filing_url') or inst.get('source_url', '#')
                    age_days = inst.get('filing_age_days')
                    age_note = f"(距今 {age_days} 天)" if age_days is not None else ""
                    section += (
                        f"  🏦 <b><a href=\"{html.escape(direct_url)}\">{html.escape(inst['institution'])}</a></b>  "
                        f"申報日: <b>{inst['filing_date']}</b> {age_note}  "
                        f"共 {inst['total_holdings_count']} 檔\n"
                    )
                    # 前5大持倉
                    for h in inst['top_holdings']:
                        rank_emoji = (
                            "🥇" if h['rank'] == 1 else
                            "🥈" if h['rank'] == 2 else
                            "🥉" if h['rank'] == 3 else
                            f"  #{h['rank']}"
                        )
                        # 市值格式化
                        value_b = h['value'] / 1_000_000  # 千美元 → 十億美元
                        value_str = (
                            f"${value_b:.2f}B" if value_b >= 1
                            else f"${h['value'] / 1000:.0f}M" if h['value'] >= 1000
                            else f"${h['value']}K"
                        )
                        # 選擇權標籤
                        opt_tag = f" 【{h['option_type']}】" if h.get('option_type') else ''
                        # 中文名稱(命中對照表)與英文原文
                        zh_name = h.get('ticker_name_zh', '')
                        en_name = h['ticker_name']
                        if zh_name and zh_name != en_name:
                            name_display = f"<b>{zh_name}</b>({en_name})"
                        else:
                            # 未能翻譯,僅顯示英文原文
                            name_display = f"<b>{en_name}</b>"

                        section += (
                            f"  {rank_emoji} {name_display}{opt_tag}\n"
                            f"       市值: {value_str}  股數: {h['shares']:,}\n"
                        )
                    section += "\n"

            # 若有機構申報超過半年，列出清單提示
            if stale_institutions:
                section += "⏳ <b>【申報超過 180 天，暫時隱藏】</b>\n"
                for inst in stale_institutions:
                    age = inst.get('filing_age_days', '?')
                    section += (
                        f"  ⚠️ {html.escape(inst['institution'])}  "
                        f"最後申報: {inst['filing_date']}（距今 {age} 天）\n"
                    )
                section += "   ↳ 等待新一期 13F 申報後將自動恢復顯示\n\n"

            # 若所有機構都超過半年
            if not active_filings and not stale_institutions:
                pass  # 已由 not filings_13f 分支處理
            elif not active_filings and stale_institutions:
                # active 為空時補一行說明
                section += "📭 目前所有追蹤機構的 13F 申報均已超過半年，等待新申報\n"

        # ── 媒體報導子區塊 ──────────────────────────────────────────────
        if media_news is not None:
            section += self._format_13f_media_section(media_news)

        # ── 來源聲明 ────────────────────────────────────────────────────
        section += f"{'='*40}\n"
        section += (
            "📊 官方數據: <a href=\"https://www.sec.gov/cgi-bin/browse-edgar"
            "?action=getcompany&type=13F&dateb=&owner=include&count=40\">"
            "SEC EDGAR 官方 13F 申報</a>(美國證券交易委員會)\n"
        )
        section += (
            "📰 媒體報導: "
            "<a href=\"https://www.cnbc.com\">CNBC</a> ／ "
            "<a href=\"https://www.wsj.com\">華爾街日報</a> ／ "
            "<a href=\"https://www.bloomberg.com\">Bloomberg</a> ／ "
            "<a href=\"https://www.marketwatch.com\">MarketWatch</a> ／ "
            "<a href=\"https://www.ft.com\">Financial Times</a> ／ "
            "<a href=\"https://seekingalpha.com\">Seeking Alpha</a>\n"
        )
        section += "⚠️ 注意: 13F 每季申報一次,數據有最多 45 天延遲,僅揭露多頭持倉\n"
        section += "ℹ️ 顯示各機構最近一期持倉揭露,申報日後括號標註距今天數\n"
        return section


    # ════════════════════════════════════════════════════════════════
    # ■ [2026-06-25] IPO  IPO 重要訊息
    # ════════════════════════════════════════════════════════════════

    def fetch_ipo_news(self) -> List[Dict]:
        """
        從主流財媒 RSS 抓取最新 IPO 訊息:
          1. CNBC Markets RSS
          2. WSJ Markets RSS
          3. Bloomberg Markets RSS
          4. MarketWatch Top Stories RSS
          5. Yahoo Finance RSS（[2026-11-09] 補上）
          6. Financial Times Markets RSS
          7. Seeking Alpha RSS
          8. 科技新報 TechNews RSS（繁體中文）
          9. MacroMicro 財經M平方 RSS（繁體中文）
          10. Digitimes RSS（中文科技產業）

        以 IPO 關鍵字過濾,7 日內同一標題(SHA256 前16位)不重複推播.

        每筆回傳格式:
        {
          'title':      str,
          'title_zh':   str,   # 中文翻譯
          'summary':    str,
          'summary_zh': str,
          'source':     str,   # 來源名稱
          'link':       str,
          'published':  datetime,
          'key':        str,   # 去重 key
        }
        """
        import hashlib as _hs

        now = datetime.now()

        # 快取命中
        if (self._ipo_cache_time and
                (now - self._ipo_cache_time).total_seconds() < self._ipo_cache_ttl_hours * 3600 and
                self._ipo_cache):
            logger.info("  [IPO] Using cached data")
            return self._ipo_cache

        # 清理超過 7 天已發送記錄
        self._ipo_sent = {
            k: v for k, v in self._ipo_sent.items()
            if (now - v).days < 7
        }

        headers = {'User-Agent': 'Mozilla/5.0 (compatible; WorkBuddyMonitor/1.0; +https://workbuddy.com)'}
        results = []
        seen_keys: set = set()

        # ── 六大財媒 RSS 來源(關鍵字 IPO 過濾)──────────────────────
        ipo_rss_sources = [
            {
                'name': 'CNBC',
                'url':  'https://www.cnbc.com/id/100003114/device/rss/rss.html',  # CNBC Markets
            },
            {
                'name': 'WSJ',
                'url':  'https://feeds.a.dj.com/rss/RSSMarketsMain.xml',          # WSJ Markets
            },
            {
                'name': 'Bloomberg',
                'url':  'https://feeds.bloomberg.com/markets/news.rss',            # Bloomberg Markets
            },
            {
                'name': 'MarketWatch',
                'url':  'https://feeds.marketwatch.com/marketwatch/topstories/',   # MarketWatch Top
            },
            {
                'name': 'Yahoo Finance',
                'url':  'https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EGSPC&region=US&lang=en-US',
                # [2026-11-09] finance.yahoo.com/rss/* 已 404，改用 feeds headline 端點
            },
            {
                'name': 'Financial Times',
                'url':  'https://www.ft.com/rss/home/us',                          # FT US Edition
            },
            {
                'name': 'Seeking Alpha',
                'url':  'https://seekingalpha.com/feed.xml',                       # Seeking Alpha
            },
            {
                'name': '科技新報 TechNews',
                'url':  'https://technews.tw/feed/',                               # 繁體中文科技財經
            },
            {
                'name': 'MacroMicro 財經M平方',
                'url':  'https://www.macromicro.me/feed',                        # 台灣總經數據平台新聞
            },
            {
                'name': 'Digitimes 科技媒體',
                'url':  'https://gb-www.digitimes.com.tw/tech/rss/xml/xmlrss_10_0_cn.xml',
            },
        ]

        ipo_keywords = [
            'ipo', 'initial public offering', 'goes public', 'debut on',
            'listed on nasdaq', 'listed on nyse', 'priced its ipo',
            'filed for ipo', 's-1 filing', 'stock market debut',
            'trading debut', 'public listing', 'ipo pricing',
            # 科技新報中文關鍵字(繁體)
            'ipo', '上市', '首次公開募股', '掛牌', '公開發行',
        ]

        # [2026-12-16] SemiAnalysis 免費文章做為來源之一：沿用下方相同的
        # IPO 關鍵字、7 日去重與標題翻譯流程。
        ipo_rss_sources = list(ipo_rss_sources) + [
            {'name': 'SemiAnalysis', 'url': '', 'sa': True}]

        for src in ipo_rss_sources:
            try:
                if src.get('sa'):
                    entries = [{
                        'title':            it['title'],
                        'summary':          it['summary'],
                        'link':             it['link'],
                        'published_parsed': it['published'].timetuple()[:6],
                    } for it in self.fetch_semianalysis_free_articles()]
                else:
                    resp = requests.get(src['url'], headers=headers, timeout=15)
                    feed = feedparser.parse(resp.text if resp.ok else src['url'])
                    entries = feed.entries[:40]
                logger.debug(f"  [IPO] {src['name']}: fetched {len(entries)} entries")
                for entry in entries:
                    try:
                        title_raw = entry.get('title', '')
                        # ── 過濾錯誤頁標題 ──────────────────────────────
                        if self._is_error_title(title_raw):
                            logger.warning(f"  [IPO] [{src['name']}] Skipping error-page entry: {title_raw!r}")
                            continue
                        summary   = self._clean_html(entry.get('summary', entry.get('description', '')))
                        link      = entry.get('link', '')
                        combined  = (title_raw + ' ' + summary).lower()
                        # 只保留 IPO 相關
                        if not any(kw in combined for kw in ipo_keywords):
                            continue
                        try:
                            pub_dt = datetime(*entry.published_parsed[:6])
                        except Exception:
                            pub_dt = now
                        key = _hs.sha256(title_raw.encode()).hexdigest()[:16]
                        if key in seen_keys or key in self._ipo_sent:
                            continue
                        seen_keys.add(key)
                        try:
                            title_zh   = self.translate_text(title_raw)
                            # [2026-12-04] 只翻標題，摘要保留原文
                            summary_zh = ''
                        except Exception:
                            title_zh   = title_raw
                            summary_zh = ''
                        results.append({
                            'title':      title_raw,
                            'title_zh':   title_zh,
                            'summary':    summary[:300],
                            'summary_zh': summary_zh,
                            'source':     src['name'],
                            'link':       link,
                            'published':  pub_dt,
                            'key':        key,
                        })
                        self._ipo_sent[key] = now
                    except Exception as e:
                        logger.debug(f"  [IPO {src['name']}] entry error: {e}")
            except Exception as e:
                logger.warning(f"  [IPO] {src['name']} RSS error: {e}")

        # ── 補充 MacroMicro 財經M平方 IPO 相關文章 ───────────────────────
        try:
            mm_feed = feedparser.parse('https://www.macromicro.me/feed')
            for entry in mm_feed.entries[:40]:
                title_raw = entry.get('title', '')
                # ── 過濾錯誤頁標題 ──────────────────────────────────────
                if self._is_error_title(title_raw):
                    continue
                combined  = title_raw.lower()
                if not any(kw in combined for kw in ipo_keywords):
                    continue
                key = _hs.sha256(title_raw.encode()).hexdigest()[:16]
                if key in seen_keys or key in self._ipo_sent:
                    continue
                seen_keys.add(key)
                try:
                    title_zh = self.translate_text(title_raw)
                except Exception:
                    title_zh = title_raw
                pub_dt = now
                try:
                    if entry.get('published_parsed'):
                        pub_dt = datetime(*entry.published_parsed[:6])
                except Exception:
                    pass
                results.append({
                    'title':      title_raw,
                    'title_zh':   title_zh,
                    'summary':    '',
                    'summary_zh': '',
                    'source':     'MacroMicro 財經M平方',
                    'link':       entry.get('link', ''),
                    'published':  pub_dt,
                    'key':        key,
                })
                self._ipo_sent[key] = now
        except Exception as e:
            logger.warning(f"  [MacroMicro IPO] error: {e}")

        # 按時間降序
        results.sort(key=lambda x: x['published'], reverse=True)

        self._ipo_cache = results
        self._ipo_cache_time = now
        logger.info(f"[IPO] Fetched {len(results)} IPO news items")
        return results

    def _format_ipo_section(self, ipo_news: List[Dict]) -> str:
        """格式化 IPO 重要訊息區塊"""
        section  = f"\n{'='*40}\n"
        section += "🚀 <b>IPO 重要訊息</b>(新上市 ／ 上市動態)\n"
        section += f"{'='*40}\n\n"

        if not ipo_news:
            section += "📭 目前無重大 IPO 新聞\n"
            section += f"{'='*40}\n"
            return section

        for idx, item in enumerate(ipo_news, 1):
            pub_str    = item['published'].strftime('%m/%d %H:%M')
            title_show = self._safe_title_zh(item)
            sum_show   = self._safe_summary_zh(item)
            section += (
                f"#{idx} 📌 <b><a href=\"{html.escape(item['link'])}\">{html.escape(title_show)}</a></b>\n"
                f"   🔤 {html.escape(item['title'])}\n"
            )
            if sum_show:
                section += f"   📝 {html.escape(sum_show[:180])}\n"
            section += (
                f"   🕐 {pub_str}  ▪  來源: {html.escape(item['source'])}\n\n"
            )

        section += f"{'='*40}\n"
        section += (
            "📋 資料來源: "
            "<a href=\"https://www.cnbc.com/markets/\">CNBC</a> ／ "
            "<a href=\"https://www.wsj.com/markets\">WSJ</a> ／ "
            "<a href=\"https://www.bloomberg.com/markets\">Bloomberg</a> ／ "
            "<a href=\"https://www.marketwatch.com/\">MarketWatch</a> ／ "
            "<a href=\"https://finance.yahoo.com\">Yahoo Finance</a> ／ "
            "<a href=\"https://www.ft.com/\">Financial Times</a> ／ "
            "<a href=\"https://seekingalpha.com/\">Seeking Alpha</a> ／ "
            "<a href=\"https://technews.tw/\">科技新報</a> ／ "
            "<a href=\"https://www.macromicro.me/\">財經M平方</a> ／ "
            "<a href=\"https://www.digitimes.com.tw/\">Digitimes</a> ／ "
            "<a href=\"https://semianalysis.substack.com/\">SemiAnalysis（免費文章）</a>\n"
        )
        section += "⚠️ 同一 IPO 訊息不重複推播\n"
        return section

    # ■ [2026-06-25] 美股財報  美股財報公布(科技七巨頭)
    # ════════════════════════════════════════════════════════════════

    def fetch_earnings_news(self) -> List[Dict]:
        """
        從主流財媒 RSS 抓取美股財報公布訊息,特別關注科技七巨頭:
          1. CNBC Markets RSS
          2. WSJ Markets RSS
          3. Bloomberg Markets RSS
          4. MarketWatch Top Stories RSS
          5. Yahoo Finance RSS（[2026-11-09] 補上）
          6. Financial Times Markets RSS
          7. Seeking Alpha RSS
          8. 科技新報 TechNews RSS（繁體中文）
          9. MacroMicro 財經M平方 RSS（繁體中文）
          10. Digitimes RSS（中文科技產業）
        [2026-11-09] 確認中文三來源（8/9/10）均納入主抓取清單，
        並移除原本重複抓取 MacroMicro 的補充區塊。

        以財報關鍵字 + 科技七巨頭名稱過濾,7 日內同一標題不重複推播.

        每筆回傳格式:
        {
          'title':      str,
          'title_zh':   str,   # 中文翻譯
          'summary':    str,
          'summary_zh': str,
          'source':     str,   # 來源名稱
          'link':       str,
          'published':  datetime,
          'key':        str,   # 去重 key
          'company':    str,   # 匹配到的公司代碼(如 AAPL)
        }
        """
        import hashlib as _hs

        now = datetime.now()

        # 快取命中
        if (self._earnings_cache_time and
                (now - self._earnings_cache_time).total_seconds() < self._earnings_cache_ttl_hours * 3600 and
                self._earnings_cache):
            logger.info("  [Earnings] Using cached data")
            return self._earnings_cache

        # 清理超過 7 天已發送記錄
        self._earnings_sent = {
            k: v for k, v in self._earnings_sent.items()
            if (now - v).days < 7
        }

        headers = {'User-Agent': 'Mozilla/5.0 (compatible; WorkBuddyMonitor/1.0; +https://workbuddy.com)'}
        results = []
        seen_keys: set = set()

        # ── 六大財媒 RSS 來源(關鍵字財報過濾)──────────────────────
        earnings_rss_sources = [
            {
                'name': 'CNBC',
                'url':  'https://www.cnbc.com/id/100003114/device/rss/rss.html',
            },
            {
                'name': 'WSJ',
                'url':  'https://feeds.a.dj.com/rss/RSSMarketsMain.xml',
            },
            {
                'name': 'Bloomberg',
                'url':  'https://feeds.bloomberg.com/markets/news.rss',
            },
            {
                'name': 'MarketWatch',
                'url':  'https://feeds.marketwatch.com/marketwatch/topstories/',
            },
            {
                'name': 'Yahoo Finance',
                'url':  'https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EGSPC&region=US&lang=en-US',
                # [2026-11-09] finance.yahoo.com/rss/* 已 404，改用 feeds headline 端點
                #（^GSPC 大盤頭條，常含 Reuters/AP 財報電訊）
            },
            {
                'name': 'Financial Times',
                'url':  'https://www.ft.com/rss/home/us',
            },
            {
                'name': 'Seeking Alpha',
                'url':  'https://seekingalpha.com/feed.xml',
            },
            {
                'name': '科技新報 TechNews',
                'url':  'https://technews.tw/feed/',                    # 繁體中文科技財報
            },
            {
                'name': 'MacroMicro 財經M平方',
                'url':  'https://www.macromicro.me/feed',               # 台灣總經數據平台新聞
            },
            {
                'name': 'Digitimes 科技媒體',
                'url':  'https://gb-www.digitimes.com.tw/tech/rss/xml/xmlrss_10_0_cn.xml',
            },
        ]

        # 財報相關關鍵字
        earnings_keywords = [
            'earnings', 'earnings report', 'quarterly results', 'quarterly earnings',
            'beats estimates', 'misses estimates', 'profit rises', 'profit falls',
            'revenue rises', 'revenue falls', 'eps', 'revenue growth', 'profit margin',
            'guidance', 'outlook', 'forecast', 'earnings call', 'q1 earnings',
            'q2 earnings', 'q3 earnings', 'q4 earnings', 'fiscal year',
            # 科技新報中文關鍵字(繁體)
            '財報', '季報', '營收', '獲利', '每股盈餘', '營業利益', '業績',
            '超越預期', '優於預期', '低於預期', '年增', '季增',
        ]

        # 科技七巨頭＋追蹤對象(SPCX/ANT，均已上市) 名稱/代碼(用於匹配)
        # [2026-11-20] 條目若提供 patterns 覆寫則優先採用，
        # 避免 'ant' 等短代碼在一般文字中誤命中（want/plant/contract…）
        company_patterns = {}
        for ticker, info in self.magnificent7.items():
            if info.get('patterns'):
                patterns = list(info['patterns'])
            else:
                patterns = [ticker.lower(), info['name'].lower()]
                if info['zh']:
                    patterns.append(info['zh'].lower())
            company_patterns[ticker] = patterns

        # [2026-12-16] SemiAnalysis 免費文章做為來源之一：沿用下方完全相同的
        # 財報關鍵字、七巨頭匹配、7 日內、標題去重與翻譯流程。
        earnings_rss_sources = list(earnings_rss_sources) + [
            {'name': 'SemiAnalysis', 'url': '', 'sa': True}]

        for src in earnings_rss_sources:
            try:
                if src.get('sa'):
                    entries = [{
                        'title':            it['title'],
                        'summary':          it['summary'],
                        'link':             it['link'],
                        'published_parsed': it['published'].timetuple()[:6],
                    } for it in self.fetch_semianalysis_free_articles()]
                else:
                    resp = requests.get(src['url'], headers=headers, timeout=15)
                    feed = feedparser.parse(resp.text if resp.ok else src['url'])
                    entries = feed.entries[:40]
                logger.debug(f"  [Earnings] {src['name']}: fetched {len(entries)} entries")
                for entry in entries:
                    try:
                        title_raw = entry.get('title', '')
                        # ── 過濾錯誤頁標題 ──────────────────────────────
                        if self._is_error_title(title_raw):
                            logger.warning(f"  [Earnings] [{src['name']}] Skipping error-page entry: {title_raw!r}")
                            continue
                        summary   = self._clean_html(entry.get('summary', entry.get('description', '')))
                        link      = entry.get('link', '')
                        combined  = (title_raw + ' ' + summary).lower()

                        # 必須包含財報關鍵字
                        if not any(kw in combined for kw in earnings_keywords):
                            continue

                        # 匹配科技七巨頭(優先顯示)
                        matched_company = None
                        for ticker, patterns in company_patterns.items():
                            if any(p in combined for p in patterns):
                                matched_company = ticker
                                break

                        try:
                            pub_dt = datetime(*entry.published_parsed[:6])
                        except Exception:
                            pub_dt = now

                        # 發佈超過 7 天的財報新聞不再顯示
                        if (now - pub_dt).days > 7:
                            continue

                        key = _hs.sha256(title_raw.encode()).hexdigest()[:16]
                        if key in seen_keys or key in self._earnings_sent:
                            continue
                        seen_keys.add(key)

                        try:
                            title_zh   = self.translate_text(title_raw)
                            # [2026-12-04] 只翻標題，摘要保留原文
                            summary_zh = ''
                        except Exception:
                            title_zh   = title_raw
                            summary_zh = ''

                        results.append({
                            'title':      title_raw,
                            'title_zh':   title_zh,
                            'summary':    summary[:300],
                            'summary_zh': summary_zh,
                            'source':     src['name'],
                            'link':       link,
                            'published':  pub_dt,
                            'key':        key,
                            'company':    matched_company,
                        })
                        self._earnings_sent[key] = now
                    except Exception as e:
                        logger.debug(f"  [Earnings {src['name']}] entry error: {e}")
            except Exception as e:
                logger.warning(f"  [Earnings] {src['name']} RSS error: {e}")

        # [2026-11-09] 原補充抓取 MacroMicro 的區塊已移除——
        # MacroMicro 財經M平方已列入上方 earnings_rss_sources 主清單，避免重複請求。

        # 按時間降序,優先顯示科技七巨頭相關
        results.sort(key=lambda x: (x['company'] is None, x['published']), reverse=True)

        self._earnings_cache = results
        self._earnings_cache_time = now
        logger.info(f"[Earnings] Fetched {len(results)} earnings news items")
        return results

    def _format_earnings_section(self, earnings_news: List[Dict]) -> str:
        """格式化美股財報公布區塊"""
        section  = f"\n{'='*40}\n"
        section += "📊 <b>美股財報公布</b>(重點財報)\n"
        section += f"{'='*40}\n\n"

        if not earnings_news:
            section += "📭 目前無重大財報新聞\n"
            section += f"{'='*40}\n"
            return section

        # 分類顯示:科技七巨頭優先
        # [2026-11-09] 依用戶指示取消「其他重要財報」，僅保留重點財報（科技七巨頭）
        mag7_news = [n for n in earnings_news if n['company']]

        if not mag7_news:
            section += "📭 今日無重點財報（科技七巨頭）新聞\n"
            section += f"{'='*40}\n"
            return section

        if mag7_news:
            section += "🌟 <b>【科技七巨頭】</b>\n"
            for idx, item in enumerate(mag7_news, 1):
                pub_str    = item['published'].strftime('%m/%d %H:%M')
                title_show = self._safe_title_zh(item)
                sum_show   = self._safe_summary_zh(item)
                company_zh = self.magnificent7.get(item['company'], {}).get('zh', item['company'])
                section += (
                    f"#{idx} 📌 <b>{company_zh} ({item['company']})</b>\n"
                    f"   <b><a href=\"{html.escape(item['link'])}\">{html.escape(title_show)}</a></b>\n"
                    f"   🔤 {html.escape(item['title'])}\n"
                )
                if sum_show:
                    section += f"   📝 {html.escape(sum_show[:180])}\n"
                section += (
                    f"   🕐 {pub_str}  ▪  來源: {html.escape(item['source'])}\n\n"
                )

        section += f"{'='*40}\n"
        section += (
            "📋 資料來源: "
            "<a href=\"https://www.cnbc.com/markets/\">CNBC</a> ／ "
            "<a href=\"https://www.wsj.com/markets\">WSJ</a> ／ "
            "<a href=\"https://www.bloomberg.com/markets\">Bloomberg</a> ／ "
            "<a href=\"https://www.marketwatch.com/\">MarketWatch</a> ／ "
            "<a href=\"https://finance.yahoo.com\">Yahoo Finance</a> ／ "
            "<a href=\"https://www.ft.com/\">Financial Times</a> ／ "
            "<a href=\"https://seekingalpha.com/\">Seeking Alpha</a> ／ "
            "<a href=\"https://technews.tw/\">科技新報</a> ／ "
            "<a href=\"https://www.macromicro.me/\">財經M平方</a> ／ "
            "<a href=\"https://www.digitimes.com.tw/\">Digitimes</a> ／ "
            "<a href=\"https://semianalysis.substack.com/\">SemiAnalysis（免費文章）</a>\n"
        )
        section += "⚠️ 同一財報訊息不重複推播\n"
        return section

    # ════════════════════════════════════════════════════════════════
    # ■ AI 動能觀察:AI 資本支出 & Token 需求變化
    # ════════════════════════════════════════════════════════════════

    def fetch_semianalysis_free_articles(self, force: bool = False) -> List[Dict]:
        """[2026-12-15] SemiAnalysis 免費文章共用抓取（Substack RSS）。

        供 07:00／08:00 所有新聞區塊作為補充資料來源：
          - RSS 內文含 'paying subscribers only' 者為完全付費文章 → 排除
          - 僅收錄近 SEMIANALYSIS_MAX_AGE_DAYS 天內文章，新→舊排序
          - 標題英翻中（title_zh），無法翻譯時退回原文標題
        結果快取 30 分鐘，各區塊共用同一次抓取與翻譯。
        """
        import hashlib as _hs
        now = datetime.now()
        if (not force and self._sa_cache_time and
                (now - self._sa_cache_time).total_seconds() < self._sa_cache_ttl_minutes * 60):
            return self._sa_cache

        items: List[Dict] = []
        try:
            headers = {
                'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                               'AppleWebKit/537.36 (KHTML, like Gecko) '
                               'Chrome/126.0.0.0 Safari/537.36')
            }
            resp = requests.get(SEMIANALYSIS_FEED_URL, headers=headers, timeout=20)
            if not resp.ok:
                logger.warning(f"[SemiAnalysis] feed HTTP {resp.status_code}")
                self._sa_cache_time = now
                return self._sa_articles or []
            feed = feedparser.parse(resp.text)
            for entry in feed.entries[:25]:
                try:
                    title_raw = (entry.get('title') or '').strip()
                    if not title_raw or self._is_error_title(title_raw):
                        continue
                    _content_html = ''
                    _cl = entry.get('content') or []
                    if _cl:
                        _content_html = _cl[0].get('value', '') or ''
                    # 完全付費文章（無免費內容）不收錄
                    if 'paying subscribers only' in _content_html.lower():
                        continue
                    try:
                        pub_dt = datetime(*entry.published_parsed[:6])
                    except Exception:
                        pub_dt = now
                    if (now - pub_dt).days > SEMIANALYSIS_MAX_AGE_DAYS:
                        continue
                    items.append({
                        'title':     title_raw,
                        'title_zh':  title_raw,
                        'summary':   self._clean_html(entry.get('summary', ''))[:300],
                        'link':      entry.get('link', ''),
                        'published': pub_dt,
                        'source':    'SemiAnalysis',
                        'key':       _hs.sha256(title_raw.encode()).hexdigest()[:16],
                    })
                except Exception as e:
                    logger.debug(f"[SemiAnalysis] entry error: {e}")

            items.sort(key=lambda x: x['published'], reverse=True)

            # 標題英翻中：先批次預翻填快取，再逐筆取用（Translate 快取命中）
            if items:
                try:
                    self.prefetch_translations([it['title'] for it in items],
                                               batch_size=6)
                except Exception as e:
                    logger.warning(f"[SemiAnalysis] prefetch translate error: {e}")
                for it in items:
                    try:
                        if not self._is_translatable(it['title']):
                            continue
                        zh = self.translate_text(it['title'])
                        if zh and self._has_cjk(zh) and not self._is_error_title(zh):
                            it['title_zh'] = zh
                    except Exception:
                        pass

            self._sa_articles = items
            self._sa_cache = items
            self._sa_cache_time = now
            logger.info(f"[SemiAnalysis] 免費文章 {len(items)} 篇（近 "
                        f"{SEMIANALYSIS_MAX_AGE_DAYS} 天）")
        except Exception as e:
            logger.warning(f"[SemiAnalysis] feed error: {e}")
            self._sa_cache_time = now
            return self._sa_articles or []
        return items

    def fetch_ai_momentum_news(self) -> List[Dict]:
        """
        從與熱門財經新聞相同媒體來源抓取 AI 動能觀察相關報導,
        另加抓 SemiAnalysis 免費文章（[2026-11-18] 新增）,
        篩選 AI 資本支出(capex)及 Token 需求變化主題,
        並匹配台積電、AVGO、CRWV、AMZN、MSFT、GOOGL、NVDA、LITE 等重要科技企業.

        過濾規則:
          - 文章發布超過 7 天則不再顯示
          - 7 日內同一標題不重複推播(以標題 hash 去重)
          - 必須同時包含 AI 關鍵字 + 至少一家追蹤企業
            （SemiAnalysis 例外：主題即 AI 基建，命中關鍵字即收錄）
          - SemiAnalysis 完全付費文章（RSS 無免費內容）不收錄

        每筆回傳格式:
        {
          'title':      str,     # 原文標題
          'title_zh':   str,     # 中文翻譯
          'summary':    str,     # 原文摘要
          'summary_zh': str,     # 中文摘要
          'source':     str,     # 來源名稱
          'link':       str,     # 文章連結
          'published':  datetime,
          'key':        str,     # 去重 key (標題 hash)
          'company':    str,     # 匹配到的企業 ticker (如 'NVDA')
        }
        """
        import hashlib as _hs

        now = datetime.now()

        # 快取命中
        if (self._ai_momentum_cache_time and
                (now - self._ai_momentum_cache_time).total_seconds() < self._ai_momentum_cache_ttl_hours * 3600 and
                self._ai_momentum_cache):
            logger.info("  [AI Momentum] Using cached data")
            return self._ai_momentum_cache

        # 清理超過 7 天已發送記錄
        self._ai_momentum_sent = {
            k: v for k, v in self._ai_momentum_sent.items()
            if (now - v).days < 7
        }

        headers = {'User-Agent': 'Mozilla/5.0 (compatible; WorkBuddyMonitor/1.0; +https://workbuddy.com)'}
        results = []
        seen_keys: set = set()

        # 使用與熱門財經新聞相同的 RSS 來源
        for source in self.news_sources:
            src_name = source['name']
            rss_url = source['rss_url']
            try:
                resp = requests.get(rss_url, headers=headers, timeout=15)
                if resp.status_code >= 500:
                    logger.warning(f"  [AI Momentum] {src_name} HTTP {resp.status_code}, skipping")
                    continue
                feed = feedparser.parse(resp.text if resp.ok else rss_url)
                entries = feed.entries[:40]
                logger.debug(f"  [AI Momentum] {src_name}: fetched {len(entries)} entries")

                for entry in entries:
                    try:
                        title_raw = entry.get('title', '')
                        if self._is_error_title(title_raw):
                            continue

                        summary = self._clean_html(entry.get('summary', entry.get('description', '')))
                        link = entry.get('link', '')
                        combined = (title_raw + ' ' + summary).lower()

                        # 必須包含 AI 關鍵字
                        if not any(kw in combined for kw in self.ai_momentum_keywords):
                            continue

                        # 必須匹配至少一家追蹤企業
                        matched_company = None
                        for ticker, info in self.ai_momentum_companies.items():
                            if any(p in combined for p in info['patterns']):
                                matched_company = ticker
                                break

                        # 若無企業匹配,但有強 AI 關鍵字仍可收錄(降級為 general)
                        if not matched_company:
                            # 只有在極強的 AI capex/token 訊號時才收錄無企業關聯文
                            strong_signals = ['capex', 'capital expenditure', 'token demand',
                                              'ai infrastructure', 'data center spending',
                                              '資本支出', 'AI 基礎建設', '算力']
                            if not any(s in combined for s in strong_signals):
                                continue

                        try:
                            pub_dt = datetime(*entry.published_parsed[:6])
                        except Exception:
                            pub_dt = now

                        # 發佈超過 7 天的文章不再顯示
                        if (now - pub_dt).days > 7:
                            continue

                        key = _hs.sha256(title_raw.encode()).hexdigest()[:16]
                        if key in seen_keys or key in self._ai_momentum_sent:
                            continue
                        seen_keys.add(key)

                        # 翻譯(科技新報/MacroMicro/Digitimes 已為中文,跳過)
                        is_chinese_source = src_name in ('科技新報 TechNews', 'MacroMicro 財經M平方', 'Digitimes 科技媒體')
                        if is_chinese_source or len(title_raw) >= 200:
                            title_zh = title_raw
                            summary_zh = summary[:300] if summary else ''
                        else:
                            try:
                                title_zh = self.translate_text(title_raw)
                                # [2026-12-04] 只翻標題，摘要保留原文
                                summary_zh = ''
                            except Exception:
                                title_zh = title_raw
                                summary_zh = ''

                        results.append({
                            'title':      title_raw,
                            'title_zh':   title_zh,
                            'summary':    summary[:300],
                            'summary_zh': summary_zh,
                            'source':     src_name,
                            'link':       link,
                            'published':  pub_dt,
                            'key':        key,
                            'company':    matched_company,
                        })
                        self._ai_momentum_sent[key] = now
                    except Exception as e:
                        logger.debug(f"  [AI Momentum {src_name}] entry error: {e}")
            except Exception as e:
                logger.warning(f"  [AI Momentum] {src_name} RSS error: {e}")

        # ── [2026-11-18] SemiAnalysis 免費文章來源 ────────────────────────
        # SemiAnalysis 已遷移至 Substack（newsletter.semianalysis.com）。
        # RSS 內容結尾含 "paying subscribers only" 者為完全付費文章 → 排除；
        # 僅收錄免費（含免費預覽＋bonus 提示）文章。
        # 該站主題高度集中在 AI 基礎建設/capex/推理需求，
        # 故命中 ai_momentum_keywords 即收錄，不需強制企業匹配。
        try:
            sa_headers = {
                'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                               'AppleWebKit/537.36 (KHTML, like Gecko) '
                               'Chrome/126.0.0.0 Safari/537.36')
            }
            sa_resp = requests.get(
                'https://semianalysis.substack.com/feed',
                headers=sa_headers, timeout=20)
            if sa_resp.ok:
                sa_feed = feedparser.parse(sa_resp.text)
                for entry in sa_feed.entries[:25]:
                    try:
                        title_raw = entry.get('title', '')
                        if self._is_error_title(title_raw):
                            continue
                        sa_content = ''
                        _cl = entry.get('content') or []
                        if _cl:
                            sa_content = _cl[0].get('value', '')
                        # 完全付費文章（無任何免費內容）不收錄
                        if 'paying subscribers only' in sa_content.lower():
                            continue
                        summary = self._clean_html(entry.get('summary', ''))
                        link = entry.get('link', '')
                        # 全文掃描（SemiAnalysis 關鍵訊號常在後半段）
                        combined = (title_raw + ' ' + summary
                                    + ' ' + sa_content).lower()

                        # SemiAnalysis 文章主題即 AI 基建／capex／推理需求，
                        # 與本區塊高度相關 → 近 7 天免費文章全收錄，不需
                        # 再做 ai_momentum_keywords 過濾（7 天窗口自然限量）

                        matched_company = None
                        for ticker, info in self.ai_momentum_companies.items():
                            if any(p in combined for p in info['patterns']):
                                matched_company = ticker
                                break

                        try:
                            pub_dt = datetime(*entry.published_parsed[:6])
                        except Exception:
                            pub_dt = now
                        if (now - pub_dt).days > 7:
                            continue

                        key = _hs.sha256(title_raw.encode()).hexdigest()[:16]
                        if key in seen_keys or key in self._ai_momentum_sent:
                            continue
                        seen_keys.add(key)

                        # SemiAnalysis 為英文來源，標題英翻中
                        # [2026-12-04] 只翻標題，摘要保留原文
                        title_zh = title_raw
                        summary_zh = summary[:300] if summary else ''
                        if len(title_raw) < 200:
                            try:
                                title_zh = self.translate_text(title_raw)
                            except Exception:
                                pass

                        results.append({
                            'title':      title_raw,
                            'title_zh':   title_zh,
                            'summary':    summary[:300],
                            'summary_zh': summary_zh,
                            'source':     'SemiAnalysis',
                            'link':       link,
                            'published':  pub_dt,
                            'key':        key,
                            'company':    matched_company,
                        })
                        self._ai_momentum_sent[key] = now
                    except Exception as e:
                        logger.debug(f"  [AI Momentum SemiAnalysis] entry error: {e}")
                logger.info(f"  [AI Momentum] SemiAnalysis feed fetched "
                            f"({len(sa_feed.entries)} entries)")
            else:
                logger.warning(f"  [AI Momentum] SemiAnalysis HTTP {sa_resp.status_code}")
        except Exception as e:
            logger.warning(f"  [AI Momentum] SemiAnalysis feed error: {e}")

        # 按時間降序,有企業匹配的優先
        results.sort(key=lambda x: (x['company'] is None, x['published']), reverse=True)

        self._ai_momentum_cache = results
        self._ai_momentum_cache_time = now
        logger.info(f"[AI Momentum] Fetched {len(results)} AI momentum news items")
        return results

    def _format_ai_momentum_section(self, ai_momentum_news: List[Dict],
                                    ai_bond_data: Dict = None) -> str:
        """格式化 AI 動能觀察區塊"""
        section  = f"\n{'='*40}\n"
        section += "🤖 <b>AI 動能觀察</b>(資本支出 & Token 需求)\n"
        section += f"{'='*40}\n\n"

        if not ai_momentum_news:
            section += "📭 目前無 AI 動能相關新聞\n"
            section += f"{'='*40}\n"
            return section

        # 分類顯示:有企業匹配的優先
        company_news = [n for n in ai_momentum_news if n['company']]
        general_news = [n for n in ai_momentum_news if not n['company']]

        if company_news:
            section += "🏢 <b>【追蹤企業 AI 動態】</b>\n"
            for idx, item in enumerate(company_news, 1):
                pub_str    = item['published'].strftime('%m/%d %H:%M')
                title_show = self._safe_title_zh(item)
                sum_show   = self._safe_summary_zh(item)
                company_zh = self.ai_momentum_companies.get(item['company'], {}).get('zh', item['company'])
                section += (
                    f"#{idx} 📌 <b>{company_zh} ({item['company']})</b>\n"
                    f"   <b><a href=\"{html.escape(item['link'])}\">{html.escape(title_show)}</a></b>\n"
                    f"   \U0001f524 {html.escape(item['title'])}\n"
                )
                if sum_show:
                    section += f"   \U0001f4dd {html.escape(sum_show[:180])}\n"
                section += (
                    f"   \U0001f550 {pub_str}  \u25aa  \u4f86\u6e90: {html.escape(item['source'])}\n\n"
                )

        if general_news:
            section += "🌐 <b>【AI 產業趨勢】</b>\n"
            for idx, item in enumerate(general_news, 1):
                pub_str    = item['published'].strftime('%m/%d %H:%M')
                title_show = self._safe_title_zh(item)
                sum_show   = self._safe_summary_zh(item)
                section += (
                    f"#{idx} \U0001f4cc <b><a href=\"{html.escape(item['link'])}\">{html.escape(title_show)}</a></b>\n"
                    f"   \U0001f524 {html.escape(item['title'])}\n"
                )
                if sum_show:
                    section += f"   \U0001f4dd {html.escape(sum_show[:180])}\n"
                section += (
                    f"   \U0001f550 {pub_str}  \u25aa  \u4f86\u6e90: {html.escape(item['source'])}\n\n"
                )

        # [2026-10-20] AI 相關公司債：殖利率>10% 的公司名稱及美股代號
        try:
            import ai_bond_monitor
            section += ai_bond_monitor.format_section(ai_bond_data)
        except Exception as e:
            logger.warning("AI bond section failed: %s", e)

        section += f"{'='*40}\n"
        section += (
            "\U0001f4cb \u8ffd\u8e64\u4f01\u696d: "
            "\u53f0\u7a4d\u96fb(TSMC) / AVGO / CRWV / AMZN / MSFT / GOOGL / NVDA / LITE\n"
        )
        section += (
            "\U0001f4f0 \u4f86\u6e90: CNBC / WSJ / Bloomberg / MarketWatch / FT / Yahoo Finance / Seeking Alpha / \u79d1\u6280\u65b0\u5831 / MacroMicro / Digitimes / SemiAnalysis\uff08\u514d\u8cbb\u6587\u7ae0\uff09\n"
        )
        section += "\u26a0\ufe0f \u6587\u7ae0\u767c\u4f48\u8d85\u904e\u4e00\u9031\u5247\u4e0d\u518d\u91cd\u8907\u63a8\u64ad\n"
        return section

    # ── 財經行事曆（未來 30 天）───────────────────────────────────────
    def fetch_financial_calendar(self, days: int = 30) -> List[Dict]:
        """取得未來 N 天內的財經行事曆事件（由近到遠排序）。

        事件類型: FOMC 利率決議 / CPI / 非農就業 / 追蹤公司財報。
        """
        events: List[Dict] = []
        today = datetime.now().date()
        cutoff = today + timedelta(days=days)
        for ev in FINANCIAL_CALENDAR:
            try:
                ev_date = datetime.strptime(ev['date'], '%Y-%m-%d').date()
            except (ValueError, KeyError):
                continue
            if today <= ev_date <= cutoff:
                item = dict(ev)
                item['days_left'] = (ev_date - today).days
                item['weekday'] = _WEEKDAY_ZH[ev_date.weekday()]
                item['date_display'] = ev_date.strftime('%m/%d')
                events.append(item)
        events.sort(key=lambda x: x['date'])
        return events

    def _format_financial_calendar_section(self, calendar_events: List[Dict]) -> str:
        """格式化財經行事曆區塊（未來 30 天）"""
        section  = f"\n{'='*40}\n"
        section += "📅 <b>財經行事曆</b>（未來 30 天，台灣時間）\n"
        section += f"{'='*40}\n\n"

        if not calendar_events:
            section += "📭 未來 30 天內暫無已排定的財經事件\n"
            section += f"{'='*40}\n"
            return section

        taipei_fmt = datetime.strftime(
            datetime.now(ZoneInfo('Asia/Taipei')), '%Y/%m/%d %H:%M')

        cat_emoji = {'FOMC': '🏦', 'CPI': '🏷️', '非農就業': '📊', '財報': '💰'}
        for idx, ev in enumerate(calendar_events, 1):
            emoji = cat_emoji.get(ev['category'], '📌')
            days = ev['days_left']
            when = '今天' if days == 0 else f'剩 {days} 天'
            ticker = f"（{ev['ticker']}）" if ev.get('ticker') else ''
            note = f" · {ev['note']}" if ev.get('note') else ''
            section += (
                f"{emoji} {ev['date_display']}（{ev['weekday']}）"
                f"<b>{html.escape(ev['title'])}</b>{ticker}\n"
            )
            section += f"    ⏳ {when}{note}\n\n"

        section += f"{'='*40}\n"
        section += (
            "📋 追蹤: FOMC / CPI / 非農就業 + "
            "TSMC / TESLA / NVIDIA / MSFT / AMZN / GOOGL / AVGO / SPCX / ANT 財報\n"
        )
        section += "🕐 以上時間均為台灣時間（Asia/Taipei）\n"
        section += f"🗓 台灣時間基準: {taipei_fmt}\n"
        section += "⚠️ 財報日期為預估值，以公司公告為準\n"
        return section

    # ■ [2026-09-30] 投資熱門話題  Reddit 美股×AI 當日熱門前 10
    # ════════════════════════════════════════════════════════════════
    @staticmethod
    def _short_us_name(name: str) -> str:
        """'Cerebras Systems Inc.' → 'Cerebras Systems'；去掉 Inc./Corp./Company 等尾綴"""
        s = str(name or '').strip()
        if not s:
            return ''
        s = s.replace(',', ' ')
        for suf in (' Incorporated', ' Inc.', ' Inc', ' Corporation', ' Corp.',
                    ' Corp', ' Company', ' Co.', ' Ltd.', ' Ltd', ' Limited',
                    ' Holdings', ' Holding', ' plc', ' S.A.', ' N.V.', ' SE'):
            if s.endswith(suf):
                s = s[:-len(suf)].strip()
        if s.lower().startswith('the '):
            s = s[4:]
        return s[:20]

    def _format_hot_topics_section(self, topics: Dict) -> str:
        """格式化投資熱門話題區塊

        [2026-11-16] 依用戶指示取消「美股熱門搜尋 Top 8」子區塊，保留：
          ① 社群／財經熱議（Google News：Reddit 華爾街板＋中文財經）
          ② Reddit 直連（備援，2026-11 起多為空）
        """
        topics = topics or {}
        news = topics.get('news') or []
        reddit = topics.get('reddit') or []

        section = f"\n{'='*40}\n"
        section += "🔥 <b>投資熱門話題</b>\n"
        section += f"{'='*40}\n"

        if news:
            section += "\n💬 <b>社群／財經熱議</b>\n"
            for idx, it in enumerate(news, 1):
                zh = it.get('title_zh')
                display = zh or it.get('title') or '(無標題)'
                if len(display) > 48:
                    display = display[:47] + '…'
                display = html.escape(display, quote=False)
                src = html.escape(str(it.get('source') or ''), quote=False)
                section += (f"{idx}. <a href=\"{html.escape(it.get('url') or '')}\">"
                            f"{display}</a>")
                section += f"（{src}）\n" if src else "\n"

        if reddit:
            section += "\n🗣 <b>Reddit 華爾街板熱門</b>\n"
            for idx, it in enumerate(reddit, 1):
                zh = it.get('title_zh')
                display = html.escape(zh or it.get('title') or '(無標題)', quote=False)
                sub_tag = html.escape(str(it.get('sub') or 'reddit'), quote=False)
                section += (f"{idx}. <a href=\"{html.escape(it.get('url') or '')}\">"
                            f"{display}</a>（r/{sub_tag}）\n")

        if not (news or reddit):
            section += "\n📭 今日無資料（來源暫時失效或遭封鎖）\n"

        section += f"{'='*40}\n"
        section += ("📋 來源: Google News（Reddit 華爾街板＋中文財經）＋ SemiAnalysis 免費文章"
                    "｜過濾: 美股七巨頭 + SpaceX(SPCX) + Anthropic(ANT) 相關文章\n")
        return section

    # ■ [2026-11-06] 費半表現  SOX 指數收盤＋成分股漲跌幅前五名
    # ════════════════════════════════════════════════════════════════
    def _format_sox_section(self, data: Dict) -> str:
        """格式化費半表現區塊（SOX 指數收盤＋成分股漲跌幅各前五名與股價）"""
        import sox_monitor
        return sox_monitor.format_sox_section(data)

    # ■ [2026-10-16] 台指期多空指標  三大法人臺股期貨未平倉淨部位
    # ════════════════════════════════════════════════════════════════
    TAIFEX_FUT_URL = (
        "https://openapi.taifex.com.tw/v1/"
        "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
    )
    # 備援來源: FinMind(匿名可查,數值與期交所一致,實測 Render 雲端 IP 可連)
    FINMIND_FUT_URL = (
        "https://api.finmindtrade.com/api/v4/data"
        "?dataset=TaiwanFuturesInstitutionalInvestors&data_id=TX&start_date={start}"
    )
    TAIFEX_SENTIMENT_ORDER = ['外資及陸資', '投信', '自營商']
    _TF_HEADERS = {
        'User-Agent': 'Mozilla/5.0 (compatible; WorkBuddyMonitor/1.0)',
        'Accept': 'application/json, text/plain, */*',
    }

    @staticmethod
    def _tf_int(val) -> int:
        """外部 API 的數字欄位可能為字串,轉為 int(失敗回 0)"""
        try:
            return int(str(val).replace(',', '').replace(' ', '').strip())
        except (TypeError, ValueError):
            return 0

    def _tf_set_date(self, out: Dict, date_raw: str) -> None:
        """設定資料日期(接受 YYYYMMDD 或 YYYY-MM-DD)"""
        raw = (date_raw or '').replace('-', '').strip()
        if len(raw) != 8:
            out['date'] = date_raw or None
            return
        try:
            d = datetime.strptime(raw, '%Y%m%d')
            out['date'] = d.strftime('%Y/%m/%d')
            out['weekday'] = _WEEKDAY_ZH[d.weekday()]
        except ValueError:
            out['date'] = date_raw

    def _taifex_from_openapi(self, out: Dict) -> None:
        """主要來源: 期交所 OpenAPI 三大法人期貨留倉"""
        resp = requests.get(self.TAIFEX_FUT_URL, headers=self._TF_HEADERS, timeout=30)
        dbg = out['debug']
        dbg['taifex_status'] = resp.status_code
        dbg['taifex_ctype'] = resp.headers.get('Content-Type', '')
        dbg['taifex_len'] = len(resp.content)
        if resp.status_code != 200:
            out['error'] = f"期交所 OpenAPI HTTP {resp.status_code}"
            dbg['taifex_body'] = resp.text[:300]
            return

        # 期交所同一端點會依環境回不同格式：本機(經代理)得到 JSON,
        # Render 實測得到 CSV(application/octet-stream),故兩種都解析。
        body = resp.content.decode('utf-8-sig', errors='replace')
        dbg['taifex_head'] = body[:120]
        stripped = body.lstrip()
        if stripped[:1] in ('[', '{'):
            try:
                data = resp.json()
            except ValueError:
                data = None
            if data is not None:
                rows, date_raw = {}, None
                for it in data:
                    if str(it.get('ContractCode', '')).strip() != '臺股期貨':
                        continue
                    if not date_raw:
                        date_raw = str(it.get('Date', '')).strip()
                    rows[str(it.get('Item', '')).strip()] = it
                if rows:
                    for name in self.TAIFEX_SENTIMENT_ORDER:
                        row = rows.get(name)
                        if not row:
                            continue
                        out['items'].append({
                            'name': name,
                            'net': self._tf_int(row.get('OpenInterest(Net)')),
                            'long': self._tf_int(row.get('OpenInterest(Long)')),
                            'short': self._tf_int(row.get('OpenInterest(Short)')),
                            'day_net': self._tf_int(row.get('TradingVolume(Net)')),
                        })
                    self._tf_set_date(out, date_raw)
                    out['source'] = '期交所 OpenAPI(JSON)'
                    return
        self._taifex_parse_csv(out, body)

    def _taifex_parse_csv(self, out: Dict, text: str) -> None:
        """解析期交所 OpenAPI 的 CSV 回應(雲端環境實測格式).

        欄位順序: 日期,商品名稱,身份別,多方交易口數,…,多空交易口數淨額,
                  多方未平倉口數,…,空方未平倉口數,…,多空未平倉口數淨額,…
        """
        import csv as _csv
        import io as _io
        rows, date_raw = {}, None
        try:
            reader = _csv.reader(_io.StringIO(text))
            first = True
            for rec in reader:
                if not rec:
                    continue
                if first:
                    first = False  # 標頭列
                    continue
                if len(rec) < 14:
                    continue
                if rec[1].strip() != '臺股期貨':
                    continue
                if not date_raw:
                    date_raw = rec[0].strip()
                rows[rec[2].strip()] = rec
        except Exception as e:
            out['error'] = f"期交所 CSV 解析失敗 {type(e).__name__}: {e}"
            return

        if not rows:
            out['error'] = '期交所 OpenAPI 查無臺股期貨三大法人資料'
            return

        for name in self.TAIFEX_SENTIMENT_ORDER:
            rec = rows.get(name)
            if not rec:
                continue
            out['items'].append({
                'name': name,
                'net': self._tf_int(rec[13]),      # 多空未平倉口數淨額
                'long': self._tf_int(rec[9]),      # 多方未平倉口數
                'short': self._tf_int(rec[11]),    # 空方未平倉口數
                'day_net': self._tf_int(rec[7]),   # 多空交易口數淨額
            })
        self._tf_set_date(out, date_raw)
        out['source'] = '期交所 OpenAPI(CSV)'

    def _taifex_from_finmind(self, out: Dict) -> None:
        """備援來源: FinMind TaiwanFuturesInstitutionalInvestors(匿名)

        雲端 IP(如 Render)對期交所 OpenAPI 曾實測回應非 JSON,故加此備援;
        實測數值與期交所完全一致(2026/10/15 外資 -97,582 口)。
        """
        start = (datetime.now() - timedelta(days=12)).strftime('%Y-%m-%d')
        url = self.FINMIND_FUT_URL.format(start=start)
        resp = requests.get(url, headers=self._TF_HEADERS, timeout=30)
        dbg = out['debug']
        dbg['finmind_status'] = resp.status_code
        dbg['finmind_len'] = len(resp.content)
        if resp.status_code != 200:
            dbg['finmind_body'] = resp.text[:300]
            return
        try:
            rows = (resp.json() or {}).get('data') or []
        except ValueError:
            dbg['finmind_body'] = resp.text[:300]
            return
        if not rows:
            return

        latest = max(str(r.get('date', '')) for r in rows)
        name_map = {'外資': '外資及陸資', '外資及陸資': '外資及陸資',
                    '投信': '投信', '自營商': '自營商'}
        picked = {}
        for r in rows:
            if str(r.get('date', '')) != latest:
                continue
            nm = name_map.get(str(r.get('institutional_investors', '')).strip())
            if nm:
                picked[nm] = r
        if not picked:
            return

        items = []
        for name in self.TAIFEX_SENTIMENT_ORDER:
            r = picked.get(name)
            if not r:
                continue
            lng = self._tf_int(r.get('long_open_interest_balance_volume'))
            sht = self._tf_int(r.get('short_open_interest_balance_volume'))
            items.append({
                'name': name,
                'net': lng - sht,
                'long': lng,
                'short': sht,
                'day_net': (self._tf_int(r.get('long_deal_volume'))
                            - self._tf_int(r.get('short_deal_volume'))),
            })
        if items:
            out['items'] = items
            self._tf_set_date(out, latest)
            out['source'] = 'FinMind'
            out['error'] = None

    def fetch_taifex_sentiment(self) -> Dict:
        """取得三大法人臺股期貨未平倉部位(台指期多空指標).

        來源鏈: 期交所 OpenAPI(主要) -> FinMind(備援).
        回傳 dict:
            date / weekday / items[{name,net,long,short,day_net}]
            total_net / source / error / debug
        """
        out = {'date': None, 'weekday': None, 'items': [],
               'total_net': None, 'source': None, 'error': None, 'debug': {}}

        try:
            self._taifex_from_openapi(out)
        except Exception as e:
            out['error'] = f"期交所 OpenAPI {type(e).__name__}: {e}"
            out['debug']['taifex_error'] = f"{type(e).__name__}: {e}"

        if not out['items']:
            try:
                self._taifex_from_finmind(out)
            except Exception as e:
                out['debug']['finmind_error'] = f"{type(e).__name__}: {e}"
                if not out.get('error'):
                    out['error'] = f"FinMind {type(e).__name__}: {e}"

        if out['items']:
            out['total_net'] = sum(i['net'] for i in out['items'])
        return out

    def _format_taifex_sentiment_section(self, sentiment: Dict) -> str:
        """格式化台指期多空指標區塊(三大法人臺股期貨未平倉淨部位)"""
        section  = f"\n{'='*40}\n"
        section += "📉 <b>台指期多空指標</b>（三大法人未平倉）\n"
        section += f"{'='*40}\n\n"

        if not sentiment or not sentiment.get('items'):
            section += "📭 目前無法取得三大法人期貨留倉資料\n"
            if sentiment and sentiment.get('error'):
                section += f"⚠️ {html.escape(str(sentiment['error']))[:120]}\n"
            section += f"{'='*40}\n"
            return section

        date_txt = sentiment.get('date') or '—'
        wd = sentiment.get('weekday')
        section += f"🗓 資料日期: {date_txt}"
        section += f"（{wd}）\n\n" if wd else "\n\n"

        icon = {'外資及陸資': '🏦', '投信': '🏢', '自營商': '🏛️'}
        for item in sentiment['items']:
            net = item['net']
            trend = '偏多 🔴' if net >= 0 else '偏空 🟢'
            section += f"{icon.get(item['name'], '📌')} <b>{item['name']}</b>\n"
            section += (
                f"   淨部位: <b>{net:+,} 口</b>（{trend}）\n"
                f"   多單 {item['long']:,} ／ 空單 {item['short']:,} 口\n"
                f"   當日進出: {item['day_net']:+,} 口\n\n"
            )

        total = sentiment.get('total_net')
        if total is not None:
            section += "────────────\n"
            section += (
                f"📊 三大法人合計淨部位: <b>{total:+,} 口</b>"
                f" → {'偏多 🔴' if total >= 0 else '偏空 🟢'}\n"
            )

        section += f"{'='*40}\n"
        section += "📋 來源: 台灣期貨交易所 三大法人期貨留倉（盤後公布）\n"
        section += "📐 契約: 臺股期貨（TX）；淨部位 = 未平倉多單 − 未平倉空單\n"
        section += "🔴 偏多 ／ 🟢 偏空（台股慣例）；單位: 口\n"
        return section

    # ■ [2026-10-16] 自訂多空評分指標  五項指標合計分數(使用者自訂)
    # ════════════════════════════════════════════════════════════════
    def _format_sentiment_index_section(self, idx: Dict) -> str:
        """格式化自訂多空評分指標區塊(七項指標，合計 >75 做多 / <65 做空)"""
        try:
            import sentiment_index as senti_mod
            return senti_mod.format_section(idx)
        except Exception as e:
            logger.warning(f"sentiment index format failed: {e}")
            return ""

    # ■ [2026-06-25] ICT/AI 活動  ICT/AI 活動資訊(美/中/台,未來 30 天)
    # ════════════════════════════════════════════════════════════════
    def _scrape_accupass_events(self, keywords: List[str] = None) -> List[Dict]:
        """
        從 ACCUPASS 活動通平台搜尋 ICT/AI 相關活動。
        針對指定關鍵字搜尋並解析事件標題、日期、地點、連結。

        Args:
            keywords: 搜尋關鍵字列表,預設 ICT_EVENT_KEYWORDS（8 組）

        Returns:
            與 fetch_ict_ai_events() 相同格式的活動列表
        """
        import hashlib as _hs
        import re
        from datetime import timedelta

        if keywords is None:
            keywords = ICT_EVENT_KEYWORDS

        headers = {'User-Agent': 'Mozilla/5.0 (compatible; WorkBuddyMonitor/1.0)'}
        results = []
        seen_ids: set = set()

        taiwan_cities = [
            '台北市', '台中市', '高雄市', '桃園市', '新北市', '屏東縣',
            '台南市', '新竹市', '彰化縣', '雲林縣', '嘉義市', '基隆市',
            '宜蘭縣', '花蓮縣', '台東縣', '苗栗縣', '南投縣', '澎湖縣', '金門縣',
            '線上活動',
        ]
        city_pattern = '(' + '|'.join(taiwan_cities) + ')'

        for kw in keywords:
            try:
                url = 'https://www.accupass.com/search?q=' + kw
                resp = requests.get(url, headers=headers, timeout=15)
                if not resp.ok:
                    logger.debug('  [ACCUPASS] ' + kw + ': HTTP ' + str(resp.status_code))
                    continue
                resp.encoding = 'utf-8'

                # 解析 event-banner alt 屬性中的活動標題,以及附近的日期和 event ID
                for m in re.finditer(r'alt="event-banner-([^"]+?)"', resp.text):
                    title = m.group(1)
                    start = max(0, m.start() - 300)
                    end = min(len(resp.text), m.end() + 1200)
                    ctx = resp.text[start:end]

                    id_m = re.search(r'/event/(\d{15,30})', ctx)
                    if not id_m:
                        continue
                    event_id = id_m.group(1)

                    if event_id in seen_ids:
                        continue

                    date_m = re.search(r'(\d{4}\.\d{2}\.\d{2})', ctx)
                    loc_m = re.search(city_pattern, ctx)

                    event_date_raw = date_m.group(1) if date_m else ''
                    # 從完整 context 或 type tag 判斷線上/線下
                    location_label = loc_m.group(1) if loc_m else '台灣地區'
                    if location_label == '線上活動':
                        location_label = '線上活動'

                    # 解析活動日期
                    event_date = None
                    if event_date_raw:
                        try:
                            event_date = datetime.strptime(event_date_raw, '%Y.%m.%d')
                        except Exception:
                            pass

                    # 時間過濾: 僅保留未來 ICT_EVENT_MAX_AGE_DAYS 天內的活動,過期不列入
                    if event_date:
                        if event_date < datetime.now() or event_date > datetime.now() + timedelta(days=ICT_EVENT_MAX_AGE_DAYS):
                            continue
                    else:
                        # 無日期的事件跳過
                        continue

                    # 關鍵字過濾: 標題必須包含目標關鍵字
                    title_lower = title.lower()
                    if not any(kw.lower() in title_lower for kw in keywords):
                        continue

                    # 去重 key
                    key_raw = title + '|' + event_id
                    key = _hs.sha256(key_raw.encode('utf-8', errors='replace')).hexdigest()[:16]

                    seen_ids.add(event_id)

                    summary_text = '[ACCUPASS 活動通] ' + kw + ' 相關活動'
                    loc_display = location_label
                    if loc_display == '線上活動':
                        loc_display = '線上'

                    results.append({
                        'title':         title,
                        'title_zh':      title,  # ACCUPASS 已是中文,無需翻譯
                        'summary':       summary_text,
                        'summary_zh':    summary_text,
                        'source':        'ACCUPASS 活動通',
                        'link':          'https://www.accupass.com/event/' + event_id,
                        'published':     datetime.now(),
                        'event_date_raw': event_date_raw,
                        'event_date':    event_date,
                        'location':      '台灣地區' if loc_display != '線上' else '線上',
                        'is_online':    location_label == '線上活動',
                        'key':           key,
                    })

                logger.debug('  [ACCUPASS] ' + kw + ': ' + str(len([r for r in results if r['source'] == 'ACCUPASS 活動通'])) + ' events (cumulative)')

            except Exception as e:
                logger.warning('  [ACCUPASS] ' + kw + ': ' + str(e))
                continue

        # 依活動日期排序
        results.sort(key=lambda x: x['event_date'] or datetime.max)
        logger.info('  [ACCUPASS] Total unique events: ' + str(len(results)))
        return results

    def _scrape_digitimes_eventplus(self) -> List[Dict]:
        """
        從 DIGITIMES EventPlus (https://www.digitimes.com.tw/eventplus/) 抓取所有活動。
        頁面內嵌 JSON (recentActivities) 包含完整的 title/place/start_date/activity_url。

        Returns:
            與 fetch_ict_ai_events() 相同格式的活動列表
        """
        import hashlib as _hs
        import re
        import html as _html
        from datetime import timedelta

        headers = {'User-Agent': 'Mozilla/5.0 (compatible; WorkBuddyMonitor/1.0)'}
        results = []
        seen_keys: set = set()

        try:
            resp = requests.get('https://www.digitimes.com.tw/eventplus/', headers=headers, timeout=15)
            if not resp.ok:
                logger.warning('  [EventPlus] HTTP ' + str(resp.status_code))
                return results
            resp.encoding = 'utf-8'
            text = resp.text

            # 從內嵌 JSON (recentActivities) 提取每個活動物件
            # 格式: {&quot;unique_id&quot;:&quot;...&quot;,&quot;title&quot;:&quot;...&quot;,...,&quot;activity_url&quot;:&quot;...&quot;}
            # JSON 中的 / 被轉義為 \/
            event_blocks = re.findall(
                r'\{(?:[^{}]|\{[^{}]*\})*?&quot;unique_id&quot;(?:[^{}]|\{[^{}]*\})*?&quot;activity_url&quot;(?:[^{}]|\{[^{}]*\})*?\}',
                text
            )

            for block in event_blocks:
                # 提取各欄位（注意 JSON 中 / 被轉義為 \/）
                title_m = re.search(r'&quot;title&quot;:&quot;([^&]+?)&quot;', block)
                if not title_m:
                    continue
                # 解碼 HTML entities 和 Unicode (\uXXXX)
                title_raw = _html.unescape(title_m.group(1)).strip()
                # Python \uXXXX 轉義需要 encode/decode
                title = title_raw.encode('utf-8').decode('unicode_escape') if '\\u' in title_raw else title_raw

                uid_m = re.search(r'&quot;unique_id&quot;:&quot;([^&]+?)&quot;', block)
                _event_uid = uid_m.group(1) if uid_m else ''

                date_m = re.search(r'&quot;start_date&quot;:&quot;(\d{4}\\\/\d{2}\\\/\d{2})&quot;', block)
                date_raw = date_m.group(1).replace('\\/', '/') if date_m else ''

                url_m = re.search(r'&quot;activity_url&quot;:&quot;\s*(https?:\\\/\\\/[^&]+?)&quot;', block)
                url = url_m.group(1).replace('\\/', '/').strip() if url_m else ''

                place_m = re.search(r'&quot;place&quot;:&quot;([^&]+?)&quot;', block)
                place_raw = _html.unescape(place_m.group(1)).strip() if place_m else ''
                place = place_raw.encode('utf-8').decode('unicode_escape') if '\\u' in place_raw else place_raw

                loc_m = re.search(r'&quot;location&quot;:&quot;([^&]+?)&quot;', block)
                loc_raw = _html.unescape(loc_m.group(1)).strip() if loc_m else ''
                loc_region = loc_raw.encode('utf-8').decode('unicode_escape') if '\\u' in loc_raw else loc_raw

                status_m = re.search(r'&quot;attend_status&quot;:&quot;([^&]+?)&quot;', block)
                status_raw = _html.unescape(status_m.group(1)).strip() if status_m else ''
                status = status_raw.encode('utf-8').decode('unicode_escape') if '\\u' in status_raw else status_raw

                if not title or not url or not date_raw:
                    continue
                # 用 title+url 去重（同活動可能出現在多個區塊）
                dedup_key = title + '|' + url
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                # 解析日期
                event_date = None
                try:
                    event_date = datetime.strptime(date_raw, '%Y/%m/%d')
                except Exception:
                    pass

                # 時間過濾：僅保留未來 ICT_EVENT_MAX_AGE_DAYS 天內的活動,過期不列入
                if event_date:
                    if event_date < datetime.now() or event_date > datetime.now() + timedelta(days=ICT_EVENT_MAX_AGE_DAYS):
                        continue
                else:
                    continue

                # 判斷線上/線下
                location_label = place if place else ('線上活動' if '線上' in title else '台灣地區')
                is_online = '線上' in location_label or 'online' in location_label.lower()

                # 去重 key
                key_raw = title + '|' + url
                key = _hs.sha256(key_raw.encode('utf-8', errors='replace')).hexdigest()[:16]

                summary_text = '[DIGITIMES EventPlus] ' + location_label

                results.append({
                    'title':          title,
                    'title_zh':       title,  # 已是中文
                    'summary':        summary_text,
                    'summary_zh':     summary_text,
                    'source':         'DIGITIMES EventPlus',
                    'link':           url,
                    'published':      datetime.now(),
                    'event_date_raw': date_raw,
                    'event_date':     event_date,
                    'location':       '台灣地區' if not is_online else '線上',
                    'is_online':      is_online,
                    'key':            key,
                })

            # 依活動日期排序
            results.sort(key=lambda x: x['event_date'] or datetime.max)
            logger.info('  [EventPlus] Total unique events: ' + str(len(results)))

        except Exception as e:
            logger.warning('  [EventPlus] ' + str(e))
            return results

        return results

    def _scrape_huodongxing_events(self, keywords: List[str] = None) -> List[Dict]:
        """
        從活動行 (huodongxing.com) 搜尋並解析活動。
        使用搜尋端點 /search?qs={kw}&list=list&st=1,4 進行關鍵字過濾,
        直接取得伺服器端篩選後的結果（非 SSR 全量列表）。
        僅保留未來 30 天內即將到來的活動（7 天連續推播去重在 fetch_ict_ai_events 中統一處理）。

        /search 頁面 HTML 結構 (search-tab-content-item-mesh):
          <a href="/event/{ID}?...">
            <img class="item-logo" src="..." alt="TITLE">
          </a>
          <div class="item-mesh-conter">
            <p class="date-pp">05月13日<span>08:00</span></p>
            <a class="item-title" href="/event/{ID}?..." title="TITLE">TITLE</a>
            <div class="item-dress flex">
              <p class="item-dress-pp">線上活動 / 城市</p>
            </div>
          </div>

        Args:
            keywords: 搜尋關鍵字列表,預設 ICT_EVENT_KEYWORDS（8 組）

        Returns:
            與 fetch_ict_ai_events() 相同格式的活動列表
        """
        import hashlib as _hs
        import re as _re
        import html as _html
        import time as _time
        import random as _random
        from datetime import timedelta

        if keywords is None:
            keywords = ICT_EVENT_KEYWORDS

        # 使用手機 UA 繞過 WAF；若需綁定特定網路接口(BSSID/IP)可在 session.proxies 或
        # 自定義 HTTPAdapter(source_address=...) 中指定。
        # 手機熱點連線時請停用 Ethernet 確保流量從 Wi-Fi 接口出去。
        headers = {
            'User-Agent': 'Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'zh-TW,zh;q=0.9,en;q=0.8',
            'Accept-Encoding': 'gzip, deflate, br',
        }
        results = []
        seen_ids: set = set()
        now = datetime.now()
        cutoff = now + timedelta(days=ICT_EVENT_MAX_AGE_DAYS)

        def _parse_hdx_date(time_str: str) -> Optional[datetime]:
            """解析活動行日期格式,失敗回傳 None.

            格式（/search 頁面）:
              - '05月13日<span>08:00</span>'  → 5/13
              - '05月13日 ~ 06月13日'        → 5/13 ~ 6/13（取開始日期）
            格式（/events 頁面 fallback）:
              - '明天 HH:MM'     → today + 1d
              - '后天 HH:MM'     → today + 2d
              - '今天 HH:MM'     → today
              - 'MM/DD 周X HH:MM' → MM/DD
            """
            if not time_str:
                return None
            # 先去除 HTML 標籤
            ts = _re.sub(r'<[^>]+>', '', time_str).strip()

            # 相對日期
            if ts.startswith('明天'):
                return now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            if ts.startswith('后天'):
                return now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=2)
            if ts.startswith('今天'):
                return now.replace(hour=0, minute=0, second=0, microsecond=0)

            # 中文日期: MM月DD日 (取第一個)
            m_cn = _re.search(r'(\d{1,2})月(\d{1,2})日', ts)
            if m_cn:
                month = int(m_cn.group(1))
                day = int(m_cn.group(2))
                try:
                    d = datetime(now.year, month, day)
                except ValueError:
                    return None
                # 跨年判斷: 若解析出來的日期「比今天早超過 60 天」,
                # 且月分小於當前月, 才視為跨年(明年)。
                # 這樣可避免把「今年已過期的活動」誤判為明年。
                delta_days = (now - d).days
                if delta_days > 60 and month < now.month:
                    try:
                        d = datetime(now.year + 1, month, day)
                    except ValueError:
                        pass
                return d

            # 斜線日期 MM/DD
            m = _re.search(r'(\d{1,2})/(\d{1,2})', ts)
            if m:
                month = int(m.group(1))
                day = int(m.group(2))
                try:
                    d = datetime(now.year, month, day)
                except ValueError:
                    return None
                if d < now - timedelta(days=1) and month < now.month:
                    try:
                        d = datetime(now.year + 1, month, day)
                    except ValueError:
                        pass
                return d

            return None

        waf_blocked = False

        for kw in keywords:
            if waf_blocked:
                logger.debug('  [Huodongxing] Skipping ' + kw + ' (WAF block active)')
                continue

            try:
                # 使用 /search 端點（伺服器端關鍵字過濾）
                url = ('https://www.huodongxing.com/search'
                       + '?ps=100&pi=0&list=list'
                       + '&qs=' + kw
                       + '&st=1,4')
                resp = requests.get(url, headers=headers, timeout=15)
                if not resp.ok:
                    logger.debug('  [Huodongxing] ' + kw + ': HTTP ' + str(resp.status_code))
                    continue
                resp.encoding = 'utf-8'
                text = resp.text

                # 偵測 WAF / GeeTest CAPTCHA 封鎖
                # 注意: 'gt3' 可能出現在合法頁面的 GeeTest SDK 載入腳本中,
                # 必須檢查是否為真正的封鎖頁面（透過多重特徵確認）
                is_blocked = (
                    '操作过于频繁' in text or '操作過於頻繁' in text
                    or 'verify.huodongxing.com' in text
                    or ('gt3' in text[:500] and 'search-tab-content' not in text[:2000])
                )
                if is_blocked:
                    logger.warning(
                        '  [Huodongxing] WAF/CAPTCHA blocked (IP-level). '
                        'All Huodongxing keywords will be skipped this run.'
                    )
                    waf_blocked = True
                    continue

                if len(text) < 10000 and 'search-tab-content' not in text:
                    logger.warning(
                        '  [Huodongxing] Response too small (' + str(len(text))
                        + ' bytes), likely blocked. Skipping all keywords.'
                    )
                    waf_blocked = True
                    continue

                # 找出所有活動 mesh 區塊（/search 頁面用 mesh 區塊為單位解析）
                mesh_blocks = list(_re.finditer(
                    r'class="search-tab-content-item-mesh',
                    text
                ))
                logger.debug('  [Huodongxing] ' + kw + ': found ' + str(len(mesh_blocks)) + ' mesh blocks')

                for mesh_m in mesh_blocks:
                    start = mesh_m.start()
                    end = min(len(text), start + 3000)
                    block = text[start:end]

                    # 活動 ID + 標題: <a class="item-title" href="/event/{ID}?..." title="TITLE">TITLE</a>
                    title_link = _re.search(
                        r'class="item-title"\s+href="/event/(\d+)\?[^"]*"\s*(?:target="[^"]*"\s*)?title="([^"]*)"',
                        block
                    )
                    if not title_link:
                        # 嘗試寬鬆匹配
                        title_link = _re.search(
                            r'item-title.*?href="/event/(\d+)\?',
                            block
                        )
                        if title_link:
                            event_id = title_link.group(1)
                            # 取 a 標籤內的純文字
                            title_a = _re.search(
                                r'item-title[^>]*>(.*?)</a>',
                                block, _re.DOTALL
                            )
                            title = _html.unescape(title_a.group(1)).strip() if title_a else ''
                            title = _re.sub(r'<[^>]+>', '', title).strip()
                        else:
                            continue
                    else:
                        event_id = title_link.group(1)
                        title = _html.unescape(title_link.group(2)).strip()

                    if not title or not event_id:
                        continue

                    # 去重 by event ID
                    if event_id in seen_ids:
                        continue

                    # 日期: <p class="date-pp">05月13日<span>08:00</span></p>
                    time_str = ''
                    date_p = _re.search(
                        r'class="date-pp"\s*>\s*(.*?)\s*</p>',
                        block, _re.DOTALL
                    )
                    if date_p:
                        time_str = date_p.group(1).strip()
                    if not time_str:
                        # Fallback: 一般 <p> 標籤
                        date_p2 = _re.search(r'<p[^>]*>\s*(\d{1,2}[月/].*?)\s*</p>', block, _re.DOTALL)
                        if date_p2:
                            time_str = date_p2.group(1).strip()

                    # 地點: <p class="item-dress-pp"> 或 <span class="item-dress-pp">
                    location_label = '線上活動'
                    loc_m = _re.search(
                        r'class="item-dress-pp"\s*>\s*(.*?)\s*</(?:p|span)>',
                        block, _re.DOTALL
                    )
                    if loc_m:
                        raw_loc = loc_m.group(1).strip()
                        raw_loc = _re.sub(r'<[^>]+>', '', raw_loc).strip()
                        if raw_loc:
                            location_label = raw_loc
                    is_online = '線上' in location_label

                    event_date = _parse_hdx_date(time_str)
                    if not event_date:
                        continue

                    # 30 天過濾: 用 .date() 比較,避免把「今天活動」濾掉
                    if event_date.date() < now.date() or event_date > cutoff:
                        continue

                    # /search 端點已由伺服器過濾關鍵字,無需本地過濾;
                    # 仍保留關鍵字過濾作為安全網（避免全站搜尋漏網之魚）
                    title_lower = title.lower()
                    if not any(k.lower() in title_lower for k in keywords):
                        continue

                    seen_ids.add(event_id)

                    key_raw = title + '|' + event_id
                    key = _hs.sha256(key_raw.encode('utf-8', errors='replace')).hexdigest()[:16]

                    summary_text = '[活動行] ' + kw + ' 相關活動'

                    results.append({
                        'title':         title,
                        'title_zh':      title,
                        'summary':       summary_text,
                        'summary_zh':    summary_text,
                        'source':        '活動行 Huodongxing',
                        'link':          'https://www.huodongxing.com/event/' + event_id,
                        'published':     now,
                        'event_date_raw': time_str[:60],
                        'event_date':    event_date,
                        'location':      '中國內地' if not is_online else '線上',
                        'is_online':     is_online,
                        'key':           key,
                    })

                logger.debug('  [Huodongxing] ' + kw + ': '
                             + str(len([r for r in results
                                        if r['source'] == '活動行 Huodongxing']))
                             + ' events (cumulative)')

            except Exception as e:
                logger.warning('  [Huodongxing] ' + kw + ': ' + str(e))
                continue

            # 避免頻繁請求被限流
            _time.sleep(2 + _random.random() * 3)

        # 依活動日期排序
        results.sort(key=lambda x: x['event_date'] or datetime.max)
        if waf_blocked and not results:
            logger.info(
                '  [Huodongxing] BLOCKED by WAF/CAPTCHA - 0 events. '
                '活動行使用 GeeTest 極驗驗證，目前伺服器 IP 被全站封鎖，無法爬取。'
            )
        else:
            if waf_blocked:
                logger.info('  [Huodongxing] Some keywords blocked by WAF, collected {} events'.format(len(results)))
            else:
                logger.info('  [Huodongxing] Total unique events: ' + str(len(results)))
        return results

    # ── allevents.in 搜尋（關鍵字: 拍, 棚）────────────────────────────
    def _scrape_allevents_events(self) -> List[Dict]:
        """
        從 https://allevents.in/taipei/photography 抓取台北攝影活動。
        過濾: 僅週一至週五
        排序: 活動日期由近到遠（ascending）
        來源標記: Allevents.in
        """
        import hashlib as _hs

        now = datetime.now()
        headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/126.0.0.0 Safari/537.36'
            ),
            'Accept-Language': 'zh-TW,zh;q=0.9,en;q=0.8',
        }
        results = []
        seen_keys: set = set()

        try:
            url = ALLEVENTS_URL
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code != 200:
                logger.debug(f'  [Allevents] Taipei: HTTP {resp.status_code}')
                return results

            soup = BeautifulSoup(resp.text, 'html.parser')
            cards = soup.find_all('li', class_='event-card')
            logger.debug(f'  [Allevents] Taipei: found {len(cards)} cards')

            for card in cards:
                try:
                    # ── 基本欄位 ──────────────────────────────
                    e_id    = card.get('data-e-id', '')
                    link    = card.get('data-link', '')
                    title   = card.get('data-name', '').strip()
                    if not title or not link:
                        continue

                    # ── 活動日期（div.date）────────────────────
                    date_div  = card.find('div', class_='date')
                    date_raw = date_div.get_text(strip=True) if date_div else ''
                    event_date = None
                    if date_raw:
                        # 格式範例: "Fri, 05 Jun 2026 06:00 PM"
                        # 或跨日:  "Fri, 05 Jun - Sun, 07 Jun 2026"
                        first_part = date_raw.split(' - ')[0]
                        for fmt in [
                            '%a, %d %b, %Y - %I:%M %p',   # Sat, 06 Jun, 2026 - 09:00 AM
                            '%a, %d %b, %Y',               # Sat, 06 Jun, 2026
                            '%a, %d %b %Y %I:%M %p',
                            '%a, %d %b %Y',
                            '%a, %d %b %Y %I%p',
                        ]:
                            try:
                                event_date = datetime.strptime(
                                    first_part, fmt
                                )
                                break
                            except Exception:
                                continue

                    # ── 週六日過濾（僅週一至週五）──────────
                    # weekday(): Mon=0 … Sat=5, Sun=6
                    if event_date and event_date.weekday() >= 5:
                        continue

                    # ── 地點（div.location）──────────────────
                    loc_div  = card.find('div', class_='location')
                    location = loc_div.get_text(strip=True) if loc_div else ''

                    # ── 去重 key ────────────────────────────
                    key = _hs.sha256(
                        f'{e_id}_{title}'.encode()
                    ).hexdigest()[:16]
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)

                    # ── 地點分類 ────────────────────────────
                    loc_lower = location.lower()
                    is_online = any(
                        w in loc_lower
                        for w in ['online', 'virtual', 'webinar', 'live stream',
                                  '線上', '網路', '遠端']
                    )
                    if is_online:
                        loc_tag = '線上'
                    else:
                        # URL 已限定台北攝影活動，預設標記為台灣地區
                        loc_tag = '台灣地區'

                    results.append({
                        'title':        title,
                        'title_zh':     title,
                        'summary':      location,
                        'summary_zh':   location,
                        'source':       'Allevents.in',
                        'link':         link,
                        'published':    event_date or now,
                        'event_date_raw': date_raw,
                        'event_date':   event_date,
                        'location':     loc_tag,
                        'is_online':   is_online,
                        'key':          key,
                    })

                except Exception as e:
                    logger.debug(f'  [Allevents] Parse error: {e}')
                    continue

        except Exception as e:
            logger.warning(f'  [Allevents] Taipei: {e}')

        # ── 排序：活動日期由近到遠 ─────────────────────────────
        results.sort(
            key=lambda x: x['event_date'] or datetime.max
        )
        logger.debug(f'  [Allevents] Total: {len(results)} events')
        return results

    def fetch_ict_ai_events(self) -> List[Dict]:
        """
        從四個活動平台爬蟲抓取 ICT/AI 活動資訊(會議/展覽/論壇/線上研討會),
        涵蓋: 美國矽谷、中國內地、台灣地區,未來 30 天內。
        來源: ACCUPASS 活動通(關鍵字: 8 組,見 ICT_EVENT_KEYWORDS),
               DIGITIMES EventPlus(https://www.digitimes.com.tw/eventplus/),
               活動行 Huodongxing(關鍵字: 8 組,見 ICT_EVENT_KEYWORDS),
               Allevents.in(搜尋 Taipei 地點 → 標題過濾「拍」「棚」任一；僅週一至週五)
        ```
        {
          'title':         str,
          'title_zh':      str,    # 中文翻譯
          'summary':       str,
          'summary_zh':    str,
          'source':        str,    # 來源名稱
          'link':          str,    # 活動/報名網址
          'published':     datetime,# 文章發布時間
          'event_date_raw':str,    # 原始活動日期字串
          'event_date':    datetime,# 解析後活動日期(無法解析則 None)
          'location':      str,    # 地點標記: '矽谷'/'中國'/'台灣'/'線上'/'其他'
          'is_online':    bool,   # 是否線上活動
          'key':           str,    # 去重 key(SHA256 前16位)
        }
        """
        import hashlib as _hs
        from datetime import timedelta

        now = datetime.now()

        # 確保 _events_sent 和 _event_push_days 始終存在
        if not hasattr(self, '_events_sent'):
            self._events_sent: Dict[str, datetime] = {}
        if not hasattr(self, '_event_push_days'):
            self._event_push_days: Dict[str, set] = {}

        # 快取命中
        if (self._ipo_cache_time and   # 重用 IPO 快取變數(若無則另建)
                (now - self._ipo_cache_time).total_seconds() < self._ipo_cache_ttl_hours * 3600 and
                self._ipo_cache):
            # 注意: 此處故意用 IPO 快取變數名稱,實際上應獨立;見下方 __init__ 補充
            pass

        # 確保有獨立的 events 快取變數(若 __init__ 尚未定義)
        if not hasattr(self, '_events_cache'):
            self._events_cache = []
            self._events_cache_time = None
            self._events_cache_ttl_hours = 12

        if (self._events_cache_time and
                (now - self._events_cache_time).total_seconds() < self._events_cache_ttl_hours * 3600 and
                self._events_cache):
            logger.info("  [Events] Using cached data")
            return self._events_cache

        # 清理超過 7 天已發送記錄
        self._events_sent = {
            k: v for k, v in self._events_sent.items()
            if (now - v).days < 7
        }

        results = []
        # ■ ACCUPASS 活動通 ────────────────────────────────────────────
        try:
            accupass_events = self._scrape_accupass_events()
            results.extend(accupass_events)
            logger.info(f"  [Events] ACCUPASS: fetched {len(accupass_events)} events")
        except Exception as e:
            logger.warning(f"  [Events] ACCUPASS: {e}")

        # ■ DIGITIMES EventPlus ─────────────────────────────────────────
        try:
            eventplus_events = self._scrape_digitimes_eventplus()
            results.extend(eventplus_events)
            logger.info(f"  [Events] EventPlus: fetched {len(eventplus_events)} events")
        except Exception as e:
            logger.warning(f"  [Events] EventPlus: {e}")

        # ■ 活動行 Huodongxing ─────────────────────────────────────────
        try:
            huodongxing_events = self._scrape_huodongxing_events()
            results.extend(huodongxing_events)
            logger.info(f"  [Events] Huodongxing: fetched {len(huodongxing_events)} events")
        except Exception as e:
            logger.warning(f"  [Events] Huodongxing: {e}")

        # ■ Allevents.in 搜尋（關鍵字: 拍, 棚）─────────────────────────────
        try:
            allevents_items = self._scrape_allevents_events()
            results.extend(allevents_items)
            logger.info(f"  [Events] Allevents.in: fetched {len(allevents_items)} events")
        except Exception as e:
            logger.warning(f"  [Events] Allevents.in: {e}")

        # 翻譯標題與摘要(中文來源跳過)
        zh_translate_sources = {
            'Digitimes 科技媒體', '科技新報 TechNews', 'MacroMicro 財經M平方',
            'ACCUPASS 活動通', 'DIGITIMES EventPlus', '活動行 Huodongxing',
            'Allevents.in',
        }
        # 批次預翻譯填快取（僅英文來源；[2026-12-04] 只翻標題）
        try:
            _ev_pending = []
            for it in results:
                if it.get('source') in zh_translate_sources:
                    continue
                if it.get('title'):
                    _ev_pending.append(it['title'][:200])
            if _ev_pending:
                self.prefetch_translations(_ev_pending)
        except Exception as e:
            logger.warning(f"[Events] prefetch failed: {e}")

        for item in results:
            try:
                if item['source'] not in zh_translate_sources:
                    if item['title']:
                        item['title_zh'] = self.translate_text(item['title'][:200])
                else:
                    item['title_zh'] = item['title']
                # [2026-12-04] 只翻標題；摘要顯示時經 _safe_summary_zh 降級回原文
                if item['source'] in zh_translate_sources:
                    item['summary_zh'] = item['summary']
                else:
                    item['summary_zh'] = ''
            except Exception:
                pass

        # ── [2026-12-22] 連續推播去重（7 天；原 14 天）────────────────
        # 同一活動若已連續推播 ICT_EVENT_DEDUP_DAYS 天,隔日起不再列入顯示內容
        today_str = now.strftime('%Y-%m-%d')
        cutoff_dedup = (now - timedelta(days=ICT_EVENT_DEDUP_DAYS)).strftime('%Y-%m-%d')
        # 清理超過去重天數的舊記錄
        for k in list(self._event_push_days.keys()):
            self._event_push_days[k] = {
                d for d in self._event_push_days[k] if d >= cutoff_dedup
            }
            if not self._event_push_days[k]:
                del self._event_push_days[k]
        # 過濾：已推播 >= ICT_EVENT_DEDUP_DAYS 天的活動跳過
        filtered = []
        skipped_push = 0
        for item in results:
            key = item.get('key', '')
            if key and key in self._event_push_days and len(self._event_push_days[key]) >= ICT_EVENT_DEDUP_DAYS:
                skipped_push += 1
                continue
            filtered.append(item)
        if skipped_push > 0:
            logger.info(f"  [Events] Skipped {skipped_push} events "
                        f"(pushed >= {ICT_EVENT_DEDUP_DAYS} days)")
        results = filtered
        # 標記今天已推播的活動
        for item in results:
            key = item.get('key', '')
            if key:
                self._event_push_days.setdefault(key, set()).add(today_str)

        # 排序: 優先用活動日期,其次用文章發布日期(由近到遠 = 最早發生的活動排最前面)
        results.sort(key=lambda x: x['event_date'] or x['published'])

        # 寫入快取
        self._events_cache = results[:ICT_EVENT_MAX_ITEMS]
        self._events_cache_time = now

        logger.info(f"  [Events] Total collected: {len(results)} ICT/AI events")
        return results[:ICT_EVENT_MAX_ITEMS]

    def _format_ict_ai_events_section(self, events: List[Dict]) -> str:
        """格式化 ICT/AI 活動資訊區塊"""
        now = datetime.now()
        section  = f"\n{'='*40}\n"
        section += f"🗓️ <b>ICT/AI 活動資訊</b>(未來 {ICT_EVENT_MAX_AGE_DAYS} 天)\n"
        section += "(美國矽谷 ／ 中國內地 ／ 台灣地區 ｜ 線上+線下)\n"
        section += f"{'='*40}\n\n"

        if not events:
            section += "📭 目前無即將到來的 ICT/AI 活動資訊\n"
            section += f"{'='*40}\n"
            section += "📋 資料來源: ACCUPASS 活動通 / DIGITIMES EventPlus / 活動行 Huodongxing / Allevents.in\n"
            return section

        # 依月份分組
        month_groups: Dict[str, List[Dict]] = {}
        for item in events:
            dt = item['event_date'] or item['published']
            month_key = dt.strftime('%Y-%m')
            month_groups.setdefault(month_key, []).append(item)

        # 地點 emoji 映射
        loc_emoji = {
            '矽谷/美國':   '🇺🇸',
            '中國內地':    '🇨🇳',
            '台灣地區':    '🇹🇼',
            '線上':        '🌐',
            '其他':        '📍',
        }

        for month_key in sorted(month_groups.keys()):
            items = month_groups[month_key]
            month_dt = datetime.strptime(month_key + '-01', '%Y-%m-%d')
            month_label = month_dt.strftime('%Y年%m月')
            section += '📅 <b>【' + month_label + '】</b>\n'
            for item in items:
                pub_str    = (item['event_date'] or item['published']).strftime('%m/%d')
                loc_mark  = loc_emoji.get(item['location'], '\U0001f4cd')
                title_show = self._safe_title_zh(item)
                raw_sum    = self._safe_summary_zh(item)
                sum_show   = raw_sum[:150] if raw_sum else ''
                section += (
                    f"  {loc_mark} <b><a href=\"{html.escape(item['link'])}\">{html.escape(title_show)}</a></b>\n"
                )
                if sum_show:
                    section += f"   \U0001f4dd {html.escape(sum_show)}...\n"
                section += (
                    f"   \U0001f4c5 {pub_str}  \u25aa  \u5730\u9ede: {html.escape(item['location'])}\n\n"
                )

        section += f"{'='*40}\n"
        section += (
            "\U0001f4cb \u8cc7\u6599\u4f86\u6e90: "
            "ACCUPASS 活動通 / DIGITIMES EventPlus / 活動行 Huodongxing / Allevents.in\n"
        )
        section += "\u26a0\ufe0f \u540c\u4e00\u6d3b\u52d5\u8a0a\u606f\u4e0d\u91cd\u8907\u63a8\u64ad\uff1b\u540c\u4e00\u6d3b\u52d5\u6700\u591a\u9023\u7e8c\u63a8\u64ad14\u5929\uff0c\u7b2c15\u5929\u8d77\u4e0d\u518d\u5217\u5165\n"
        return section


    def generate_telegram_message(self, top_articles: List[Dict],
                                  politician_trades: List[Dict] = None,
                                  filings_13f: List[Dict] = None,
                                  media_13f: List[Dict] = None,
                                  ipo_news: List[Dict] = None,
                                  earnings_news: List[Dict] = None,
                                  economic_indicators: List[Dict] = None,
                                  economic_news: List[Dict] = None,
                                  ict_ai_events: List[Dict] = None,
                                  mag7_events: List[Dict] = None,
                                  ai_momentum_news: List[Dict] = None,
                                  ai_bond_data: Dict = None,
                                  financial_calendar: List[Dict] = None,
                                  taifex_sentiment: Dict = None,
                                  sentiment_index: Dict = None,
                                  hot_topics: Dict = None,
                                  sox_data: Dict = None,
                                  etf_holdings: Dict = None,
                                  part: str = "all") -> str:
        """生成Telegram消息。

        part="all"：全部區塊（預設，相容舊行為）
        part="morning"：07:00 早鳥推播（熱門財經／13F 官方＋媒體報導／美股財報／
                        投資熱門話題／費半表現 SOX＋成分股漲跌幅各前五名／
                        台股與美股規模前三大 ETF 換股與前十大持股異動）
        part="main"：08:00 主推播（VIP 交易揭露／IPO／AI 動能＋公司債＋CDS／
                     經濟指標／財經行事曆／自訂多空評分指標）
                     [2026-11-02] 台指期多空指標（三大法人未平倉）已自推播移除，
                     診斷端點 /api/taifex-test 保留可用。
        """
        send_morning = part in ("all", "morning")
        send_main = part in ("all", "main")
        current_time = datetime.now()

        date_str = current_time.strftime('%Y年%m月%d日')
        time_str = current_time.strftime('%H:%M')

        # ── 批次預翻譯 ────────────────────────────────────────────
        # Render 共享 IP 上逐筆翻譯會因限流失敗；改為先掃描所有區塊的英文
        # 字串，用免 key LLM 引擎批次翻譯並寫入快取，之後各區塊格式化時即
        # 直接命中快取，不重複呼叫外部服務。
        try:
            _pending = []
            for _lst in (top_articles, politician_trades,
                         filings_13f, media_13f,
                         ipo_news, earnings_news, economic_news, mag7_events,
                         ai_momentum_news) + tuple(
                             v for _k in ('news', 'reddit')
                             for v in ((hot_topics or {}).get(_k),)
                             if isinstance(v, list)):
                if not isinstance(_lst, list):
                    continue
                for _it in _lst:
                    if not isinstance(_it, dict):
                        continue
                    # [2026-12-04] 使用者指定「只翻譯標題」：摘要不再送翻譯
                    for _k in ('title', 'headline', 'company', 'name'):
                        _v = _it.get(_k)
                        if isinstance(_v, str):
                            _pending.append(_v)
            if _pending:
                self.prefetch_translations(_pending)
        except Exception as e:
            logger.warning(f"Translation prefetch skipped: {e}")

        # ── 回填 *_zh 欄位（預翻譯完成後執行，命中快取幾乎零成本）──────
        # 修正: 抓取階段若翻譯失敗，title_zh/summary_zh 會殘留空值或英文，
        # 格式化時便降級顯示英文原文。此處在快取已填好後統一回填。
        # [2026-12-04] 兩輪回填＋第二輪先批次補翻：07:00／08:00 實測仍有殘留
        # 英文標題（LLM 批次部分失敗＋免費引擎當日配額耗盡），第二輪把
        # 剩餘未譯標題重新批次預翻後再逐筆回填，上限 60→150。
        try:
            _zh_lists = ((top_articles, ipo_news, earnings_news, economic_news,
                          mag7_events, ai_momentum_news, politician_trades,
                          filings_13f, media_13f) + tuple(
                              v for _k in ('news', 'reddit')
                              for v in ((hot_topics or {}).get(_k),)
                              if isinstance(v, list)))

            def _collect_untranslated():
                out = []
                for _lst in _zh_lists:
                    if not isinstance(_lst, list):
                        continue
                    for _it in _lst:
                        if not isinstance(_it, dict):
                            continue
                        # [2026-12-04] 只回填標題；摘要一律顯示原文
                        for _src_k, _zh_k in (('title', 'title_zh'),):
                            _src = _it.get(_src_k)
                            _zh = _it.get(_zh_k)
                            if not isinstance(_src, str) or not _src.strip():
                                continue
                            if isinstance(_zh, str) and NewsMonitor._has_cjk(_zh) \
                                    and not self._is_error_title(_zh):
                                continue
                            if not self._is_translatable(_src):
                                continue
                            out.append((_it, _src_k, _zh_k, _src))
                return out

            _filled = 0
            for _round in range(2):
                _todo = _collect_untranslated()
                if not _todo:
                    break
                if _round > 0:
                    # 第二輪：把第一輪翻譯失敗的標題重新批次送 LLM 預翻
                    self.prefetch_translations(
                        [t for _, _, _, t in _todo], batch_size=6)
                for _it, _src_k, _zh_k, _src in _todo:
                    if _filled >= 150:
                        break
                    _new = self.translate_text(_src)
                    if _new and NewsMonitor._has_cjk(_new) and not self._is_error_title(_new):
                        _it[_zh_k] = _new
                        _filled += 1
                if _filled >= 150:
                    break
            if _filled:
                logger.info(f"[translate] 回填 {_filled} 個 *_zh 欄位")
            _miss = _collect_untranslated()
            if _miss:
                logger.warning(
                    f"[translate] 回填後仍有 {len(_miss)} 個欄位無中文譯文"
                    f"（引擎全失效或配額耗盡），樣本: "
                    f"{[t for _, _, _, t in _miss[:3]]!r}")
        except Exception as e:
            logger.warning(f"Translation backfill skipped: {e}")

        # ── [2026-10-20] 依推播時段分段：07:00 早鳥 / 08:00 主推播 ──────
        if part == "morning":
            message = ('\n\U0001f305 <b>早鳥財經推播（07:00）</b>\n'
                       '\U0001f4f0 <b>七巨頭 + OpenAI/SpaceX/Anthropic 熱門新聞 Top10</b>\n')
        elif part == "main":
            message = '\n\U0001f4ca <b>財經主推播（08:00）</b>\n'
        else:
            message = '\n\U0001f4f0 <b>七巨頭 + OpenAI/SpaceX/Anthropic 熱門新聞 Top10</b>\n'
        message += '\U0001f4c5 ' + date_str + ' EST\n'
        message += '\U0001f550 生成時間: ' + time_str + '\n'
        message += '========================================\n\n'

        for article in (top_articles if send_morning else []):
            # ── 最終防線: 只有 title（原文）是錯誤頁才跳過整篇；
            #    title_zh 翻譯結果是錯誤頁時，改回傳原文 title，不跳過 ──
            if self._is_error_title(article.get('title', '')):
                logger.warning(f"  [generate_msg] Skipping error-page article (title): {article.get('title','')!r}")
                continue
            if self._is_error_title(article.get('title_zh', '')):
                logger.warning(f"  [generate_msg] title_zh is error-page, fallback to original title: {article.get('title_zh','')!r}")
                article['title_zh'] = article.get('title', '')
            if self._is_error_title(article.get('summary_zh', '')):
                article['summary_zh'] = article.get('summary', '')
            r = article['rank']
            if r == 1:
                rank_emoji = "\U0001f947"
            elif r == 2:
                rank_emoji = "\U0001f948"
            elif r == 3:
                rank_emoji = "\U0001f949"
            else:
                rank_emoji = '#' + str(r)
            source_emoji = "\U0001f4ca" if article['source'] == 'CNBC' else "\U0001f4f0"
            
            message += rank_emoji + ' <b><a href="' + html.escape(article['link']) + '">' + html.escape(article['title_zh']) + '</a></b>\n'
            message += '   來源: ' + html.escape(article['source']) + '\n'
            # [2026-12-04] 摘要不再翻譯，title_zh 缺失時降級原文；摘要直接用原文
            _sum_disp = article.get('summary_zh') or article.get('summary') or ''
            message += '   摘要: ' + html.escape(_sum_disp[:150]) + '...\n\n'

        # 附加政治人物交易揭露(媒體報導來源)
        if politician_trades is not None and send_main:
            message += self._format_politician_trades_section(politician_trades)

        # 附加 SEC 官方 13F 持倉揭露 + CNBC/WSJ 媒體報導(合併在同一區塊)
        # ―― [2026-11-18] 依用戶指示取消 13F 官方＋媒體報導區塊推播 ――
        
        # ―― [2026-06-25] IPO:IPO 重要訊息 ―――――――――――――――――――――――――――――――――
        if ipo_news is not None and send_main:
            message += self._format_ipo_section(ipo_news)
        
        # ―― [2026-06-25] 美股財報:美股財報公布(科技七巨頭)――――――――――――――――――――――
        if earnings_news is not None and send_morning:
            message += self._format_earnings_section(earnings_news)
        
        # ―― [2026-08-17] AI 動能:AI 動能觀察(資本支出 & Token 需求)―――――――
        # ―― [2026-10-20] AI 相關公司債:殖利率>10% 的公司(併入 AI 動能區塊)――
        # （SemiAnalysis 免費文章已做為本區塊來源之一，在 fetch 階段即併入）
        if ai_momentum_news is not None and send_main:
            message += self._format_ai_momentum_section(ai_momentum_news,
                                                        ai_bond_data=ai_bond_data)
        
        # ―― [2026-06-27] 經濟指標:美國勞工部(BLS) 官方經濟指標 ―――――――――――――――
        if (economic_indicators is not None or economic_news) and send_main:
            message += self._format_economic_section(economic_indicators, economic_news=economic_news)

        # ―― [2026-06-25] ICT/AI 活動:ICT/AI 活動資訊(美/中/台,未來 30 天) ――――――
        if ict_ai_events is not None and send_main:
            message += self._format_ict_ai_events_section(ict_ai_events)
        
        # ―― [2026-09-01] 財經行事曆:財經行事曆(未來 30 天) ―――――――――――――――
        if financial_calendar is not None and send_main:
            message += self._format_financial_calendar_section(financial_calendar)

        # ―― [2026-10-16] 台指期多空指標:三大法人臺股期貨未平倉淨部位 ――――――
        # ―― [2026-11-02] 依用戶指示自 08:00 主推播移除此區塊（保留診斷端點）―

        # ―― [2026-10-16] 自訂多空評分指標:五項指標合計分數(做多/做空)――――
        if sentiment_index is not None and send_main:
            message += self._format_sentiment_index_section(sentiment_index)

        # ―― [2026-09-30] 投資熱門話題:Reddit 美股×AI 當日熱門前 10 ―――――――
        if hot_topics is not None and send_morning:
            message += self._format_hot_topics_section(hot_topics)

        # ―― [2026-11-06] 費半表現:SOX 指數收盤＋成分股漲跌幅各前五名 ――――
        if sox_data is not None and send_morning:
            message += self._format_sox_section(sox_data)

        # ―― [2026-12-29] 台股與美股規模前三大 ETF：換股＋前十大持股異動 ――
        #    07:00 早鳥；每日快照比對，資料未更新時如實顯示「本次無異動」
        if etf_holdings is not None and send_morning:
            try:
                import etf_holdings_monitor
                message += etf_holdings_monitor.format_etf_holdings_section(etf_holdings)
            except Exception as e:
                logger.warning(f"ETF holdings section failed: {e}")

        # 統一的結尾（兩個時段各自收尾）
        message += '\n========================================\n'
        message += '\U0001f916 由 WorkBuddy 新聞監控系統自動生成\n'
        message += '\U0001f4f0 新聞來源: CNBC & Wall Street Journal 等（含 SemiAnalysis 免費文章，皆通過各區塊過濾條件）'

        return message

    def send_telegram_message(self, message: str, discord_webhook: str = None) -> bool:
        """發送通知訊息(超過4000字元自動分段)，並記錄推播歷史"""
        logger.info(f"Total message length: {len(message)} chars")
        # 超過 4000 字元時使用分段發送,否則走 send_to_all 一次搞定
        if len(message) > 4000:
            logger.info("Message too long, using chunked sending...")
            sent = self.notification_sender.send_long_message(message, discord_webhook=discord_webhook)
            _results = {"telegram": sent, "discord": sent, "email": None}
        else:
            _results = self.notification_sender.send_to_all(message, discord_webhook=discord_webhook)
            sent = any(_results.values())
        # [2026-10-21] 新聞/活動推播也寫入 push_history，供線上診斷
        try:
            from notification_sender import _log_push_history
            _log_push_history(message, _results)
        except Exception as _e:
            logger.warning(f"push history log failed: {_e}")
        return sent
    
    def run_news_only(self, part: str = "all"):
        """執行一次新聞監控檢查。

        part="all"：全部區塊（預設，相容舊行為）
        part="morning"：07:00 早鳥（熱門財經／13F 官方＋媒體／美股財報／投資熱門話題／
                        費半表現 SOX 指數＋成分股漲跌幅各前五名／
                        台股與美股規模前三大 ETF 換股與前十大持股異動）
        part="main"：08:00 主推播（VIP／IPO／AI 動能＋公司債＋CDS／經濟指標／
                     財經行事曆／自訂多空評分指標）[2026-11-02 台指期多空指標已移除]
        """
        do_morning = part in ("all", "morning")
        do_main = part in ("all", "main")
        logger.info("="*50)
        logger.info(f"Starting news-only monitor check (part={part})...")
        logger.info("="*50)

        # 重置翻譯引擎斷路器（上一輪失效的引擎可能已恢復）
        NewsMonitor.reset_engine_state()

        # 獲取熱門文章（僅早鳥時段需要）
        top_articles = self.get_top_articles() if do_morning else []

        # [2026-10-21] 修復：熱門文章抓取失敗（回空）時，原先直接 return 會
        # 中止整個早鳥推播且 worker 仍標記當日已執行 → 補發也不觸發。
        # 改為繼續推送其餘區塊（13F／美股財報／熱門話題）。
        if do_morning and not top_articles:
            logger.warning("No top articles available — continuing with other morning sections")

        # 顯示文章結果
        logger.info("\n" + "="*50)
        logger.info("Top 10 Articles:")
        logger.info("="*50)
        for article in top_articles:
            logger.info(f"#{article['rank']} [{article['source']}] {article['title']}")

        # 抓取名人交易揭露(媒體報導來源,獨立容錯) —— 08:00 主推播
        politician_trades = []
        if do_main:
            try:
                logger.info("Fetching VIP trade disclosures (media sources)...")
                politician_trades = self.fetch_politician_trades()
            except Exception as e:
                logger.error(f"VIP trade fetch failed, will skip: {e}")

        # ── [2026-11-18] 依用戶指示取消「13F 官方＋媒體報導」區塊推播 ─────
        # 停止抓取與推播；fetch_all_13f_trades / fetch_13f_media_news 及
        # 診斷端點保留，未來要恢復時直接將此處改回抓取即可。
        filings_13f = None
        media_13f = None

        # ── [2026-06-25] IPO:IPO 重要訊息 ──────── 08:00 主推播 ───────────
        ipo_news = []
        if do_main:
            try:
                logger.info("Fetching IPO news...")
                ipo_news = self.fetch_ipo_news()
            except Exception as e:
                logger.error(f"IPO news fetch failed, will skip: {e}")

        # ── [2026-06-25] 美股財報:美股財報公布(科技七巨頭) ── 07:00 早鳥 ──
        earnings_news = []
        if do_morning:
            try:
                logger.info("Fetching US earnings news (Magnificent 7)...")
                earnings_news = self.fetch_earnings_news()
            except Exception as e:
                logger.error(f"Earnings news fetch failed, will skip: {e}")

        # ── [2026-08-17] AI 動能:AI 動能觀察(資本支出 & Token 需求)───
        #    08:00 主推播
        ai_momentum_news = []
        if do_main:
            try:
                logger.info("Fetching AI momentum news (capex & token demand)...")
                ai_momentum_news = self.fetch_ai_momentum_news()
            except Exception as e:
                logger.error(f"AI momentum news fetch failed, will skip: {e}")

        # ── [2026-10-20] AI 相關公司債:殖利率>10% 的公司（BondTerminal）──
        #    08:00 主推播
        ai_bond_data = None
        if do_main:
            try:
                logger.info("Fetching AI corporate bond high yields (BondTerminal)...")
                import ai_bond_monitor
                ai_bond_data = ai_bond_monitor.fetch_ai_high_yield_bonds()
                logger.info("AI bond data: source=%s, companies=%d",
                            ai_bond_data.get('source'),
                            len(ai_bond_data.get('companies') or {}))
            except Exception as e:
                logger.error(f"AI bond fetch failed, will skip: {e}")

        # ── [2026-06-27] 經濟指標:經濟指標相關新聞 ───── 08:00 主推播 ──
        # 改採與熱門財經新聞相同媒體來源，不再使用官方 BLS API
        economic_indicators = []
        economic_news = []
        if do_main:
            try:
                logger.info("Fetching BLS-related news from financial media (same sources as hot news)...")
                economic_news = self.fetch_economic_news()
            except Exception as e:
                logger.error(f"BLS news fetch failed, will skip: {e}")

        # ── [2026-09-01] 財經行事曆:財經行事曆(未來 30 天)── 08:00 主推播 ─
        financial_calendar = []
        if do_main:
            try:
                logger.info("Fetching financial calendar (next 30 days)...")
                financial_calendar = self.fetch_financial_calendar(days=30)
            except Exception as e:
                logger.error(f"Financial calendar fetch failed, will skip: {e}")

        # ── [2026-09-30] 投資熱門話題:Reddit 美股×AI 當日熱門前 10 ──
        #    07:00 早鳥
        hot_topics = None
        if do_morning:
            try:
                logger.info("Fetching hot topics (Reddit US stocks x AI)...")
                from topics_monitor import fetch_hot_topics
                # [2026-12-16] 傳入 SemiAnalysis 免費文章做為來源之一；
                # 是否收錄由 topics_monitor 的追蹤對象關鍵字過濾決定。
                hot_topics = fetch_hot_topics(
                    sa_items=self.fetch_semianalysis_free_articles())
            except Exception as e:
                logger.error(f"Hot topics fetch failed, will skip: {e}")

        # ── [2026-11-06] 費半表現:SOX 指數收盤＋成分股漲跌幅各前五名 ─────
        #    07:00 早鳥
        sox_data = None
        if do_morning:
            try:
                logger.info("Fetching SOX index & component performance...")
                import sox_monitor
                sox_data = sox_monitor.fetch_sox_performance()
                if not sox_monitor.has_sox_content(sox_data):
                    logger.warning("SOX performance data insufficient, will skip section")
                    sox_data = None
            except Exception as e:
                logger.error(f"SOX performance fetch failed, will skip: {e}")

        # ── [2026-12-29] 台股與美股規模前三大 ETF：換股＋前十大持股異動 ──
        #    07:00 早鳥；每日快照比對，狀態檔經 state_persist 跨部署保留
        etf_holdings = None
        if do_morning:
            try:
                logger.info("Fetching top-3 ETF holdings & rebalance changes...")
                import etf_holdings_monitor
                etf_holdings = etf_holdings_monitor.build_etf_report()
                if not etf_holdings_monitor.has_etf_content(etf_holdings):
                    logger.warning("ETF holdings data insufficient, will skip section")
                    etf_holdings = None
            except Exception as e:
                logger.error(f"ETF holdings fetch failed, will skip: {e}")

        # ── [2026-10-16] 台指期多空指標:三大法人臺股期貨未平倉淨部位 ─────
        #    [2026-11-02] 已自 08:00 主推播移除（不再抓取、不再隨訊息發送）；
        #    fetch_taifex_sentiment() 保留供 WebUI /api/taifex-test 診斷使用。

        # ── [2026-10-16] 自訂多空評分指標:五項指標合計分數(做多/做空)─────
        #    08:00 主推播；同時寫入 sentiment_index_state.json，
        #    供 11:30 台股推播比對命中率
        sentiment_index = None
        if do_main:
            try:
                logger.info("Fetching custom sentiment index (5 user-defined indicators)...")
                import sentiment_index as senti_mod
                sentiment_index = senti_mod.fetch_sentiment_index()
                senti_mod.save_signal(sentiment_index)
                logger.info("Sentiment index: %s 分 → %s",
                            sentiment_index.get('total'), sentiment_index.get('direction'))
            except Exception as e:
                logger.error(f"Sentiment index fetch failed, will skip: {e}")

        # [2026-10-21] 內容全空時不發送（回傳 False 讓 worker 於補發窗口內重試），
        # 避免只發出標題的空推播
        has_morning_content = bool(
            top_articles or earnings_news
            or any((hot_topics or {}).get(k) for k in ('news', 'reddit'))
            or sox_data or etf_holdings)
        has_main_content = bool(
            politician_trades or ipo_news or ai_momentum_news
            or (ai_bond_data or {}).get('companies')
            or economic_news or financial_calendar
            or sentiment_index)
        if part == 'morning' and not has_morning_content:
            logger.warning("Morning part has no content at all; skip send (worker will retry)")
            return False
        if part == 'main' and not has_main_content:
            logger.warning("Main part has no content at all; skip send (worker will retry)")
            return False

        # 發送整合通知(不含[2026-06-25] ICT/AI 活動)
        logger.info(f"Sending notification report (part={part})...")
        try:
            notification_message = self.generate_telegram_message(
                top_articles,
                politician_trades=politician_trades,
                filings_13f=filings_13f,
                media_13f=media_13f,
                ipo_news=ipo_news,
                earnings_news=earnings_news,
                economic_indicators=economic_indicators,
                economic_news=economic_news,
                ict_ai_events=None,  # [2026-06-25] ICT/AI 活動 獨立發送
                ai_momentum_news=ai_momentum_news,
                ai_bond_data=ai_bond_data,
                financial_calendar=financial_calendar,
                taifex_sentiment=None,  # [2026-11-02] 已自推播移除
                sentiment_index=sentiment_index,
                hot_topics=hot_topics,
                sox_data=sox_data,
                etf_holdings=etf_holdings,
                part=part,
            )
        except Exception as e:
            # [2026-10-21] 訊息產生失敗回傳 False，讓 worker 於窗口內重試
            logger.error(f"generate_telegram_message (part={part}) failed: {e}", exc_info=True)
            return False
        sent = self.send_telegram_message(notification_message)

        logger.info(f"News-only monitor check completed (part={part}, sent={sent})!")
        logger.info("="*50 + "\n")
        return bool(sent)

    def run_events_only(self):
        """執行一次活動監控檢查([2026-06-25] ICT/AI 活動 獨立)"""
        logger.info("="*50)
        logger.info("Starting events-only monitor check (block 11)...")
        logger.info("="*50)

        # ── [2026-06-25] ICT/AI 活動:ICT/AI 活動資訊(美/中/台,未來 30 天) ─────
        ict_ai_events = []
        try:
            logger.info("Fetching ICT/AI events (US/China/Taiwan, next 3 months)...")
            ict_ai_events = self.fetch_ict_ai_events()
        except Exception as e:
            logger.error(f"ICT/AI events fetch failed, will skip: {e}")

        if not ict_ai_events:
            logger.info("No ICT/AI events to send.")
            logger.info("Events-only monitor check completed (no data).")
            logger.info("="*50 + "\n")
            return

        # 發送活動通知(僅[2026-06-25] ICT/AI 活動)
        logger.info("Sending events notification (block 11 only)...")
        events_message = self._format_ict_ai_events_section(ict_ai_events)
        events_discord_webhook = self.config.get('discord', {}).get('events_webhook_url')
        self.send_telegram_message(events_message, discord_webhook=events_discord_webhook)

        logger.info("Events-only monitor check completed!")
        logger.info("="*50 + "\n")

    def run_monitor(self):
        """執行一次完整監控檢查(新聞 + 活動, 為相容性保留)"""
        logger.info("="*50)
        logger.info("Starting full monitor check (news + events)...")
        logger.info("="*50)

        # 執行新聞推播各區塊
        self.run_news_only()

        # 執行 ICT/AI 活動推播
        self.run_events_only()

    def run_daily(self, target_hour: int = 6):
        """每天定时执行监控(默认早上6点)"""
        logger.info(f"Starting daily news monitor at {target_hour}:00 AM...")
        
        while True:
            try:
                now = datetime.now()
                
                # 检查是否到了目标时间
                if now.hour == target_hour and now.minute < 5:
                    self.run_monitor()
                    
                    # 等待1小时避免重复执行
                    time.sleep(3600)
                else:
                    # 计算到下一个目标时间的等待时间
                    if now.hour < target_hour:
                        next_run = now.replace(hour=target_hour, minute=0, second=0, microsecond=0)
                    else:
                        next_run = (now.replace(hour=target_hour, minute=0, second=0, microsecond=0) + timedelta(days=1))
                    
                    wait_seconds = (next_run - now).total_seconds()
                    logger.info(f"Next run at {next_run.strftime('%Y-%m-%d %H:%M')} EST, waiting {wait_seconds/3600:.1f} hours")
                    time.sleep(min(wait_seconds, 3600))
                
            except KeyboardInterrupt:
                logger.info("\nStopping monitor...")
                break
            except Exception as e:
                logger.error(f"Error in daily loop: {e}")
                time.sleep(300)  # 出错后等待5分钟再重试


def main():
    """主函数"""
    try:
        print("""
╔═══════════════════════════════════════════════════════╗
║                                                       ║
║        每日热门财经新闻监控系统                       ║
║        Daily Popular News Monitor                     ║
║                                                       ║
╚═══════════════════════════════════════════════════════╝
        """)
    except:
        pass
    
    monitor = NewsMonitor()
    
    # 运行一次测试
    monitor.run_monitor()
    
    # 如果需要每天定时运行,取消下面的注释
    # monitor.run_daily(target_hour=6)


if __name__ == "__main__":
    main()

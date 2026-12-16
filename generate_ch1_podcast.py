import os
import re
import glob
import json
import time
import html
import asyncio
import datetime
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
from email.utils import format_datetime, parsedate_to_datetime
import edge_tts
from google import genai

# === 設定エリア ===
# 前半：主要AIサービス定点監視ソース（旧Ch1）
OFFICIAL_AI_FEEDS = [
    ("OpenAI公式", "https://openai.com/news/rss.xml"),
    ("Google AI公式", "https://blog.google/technology/ai/rss/"),
    ("OpenAI動向", "https://news.google.com/rss/search?q=OpenAI+OR+ChatGPT+when:1d&hl=ja&gl=JP&ceid=JP:ja"),
    ("Anthropic・Claude動向", "https://news.google.com/rss/search?q=Anthropic+OR+Claude+when:1d&hl=ja&gl=JP&ceid=JP:ja"),
    ("Google・Gemini動向", "https://news.google.com/rss/search?q=Gemini+OR+%22Google+AI%22+when:1d&hl=ja&gl=JP&ceid=JP:ja"),
    ("Notion・Apple動向", "https://news.google.com/rss/search?q=%22Notion+AI%22+OR+Notion+OR+%22Apple+Intelligence%22+when:1d&hl=ja&gl=JP&ceid=JP:ja"),
]

# 後半：エンジニア・テック系ニュースソース（旧Ch3）
TECH_NEWS_FEEDS = [
    ("Zennトレンド", "https://zenn.dev/feed"),
    ("はてなブックマークIT", "https://b.hatena.ne.jp/hotentry/it.rss"),
    ("Publickey", "https://www.publickey1.jp/atom.xml"),
    ("Hacker News", "https://news.ycombinator.com/rss"),
]

KEEP_EPISODES = 10
VOICE_NAME = "ja-JP-KeitaNeural"  # 男性アナウンサーボイス
MODEL_NAME = "gemini-3.8-flash"
FALLBACK_MODEL = "gemini-3.5-flash-lite"

JST = datetime.timezone(datetime.timedelta(hours=9))
REPO_OWNER, REPO_NAME = os.environ["GITHUB_REPOSITORY"].split("/")
BASE_URL = f"https://{REPO_OWNER}.github.io/{REPO_NAME}"
DOCS_DIR = "docs"
EPISODES_DIR = os.path.join(DOCS_DIR, "episodes_ch1")
FEED_PATH = os.path.join(DOCS_DIR, "feed_ch1.xml")
HTML_PATH = os.path.join(DOCS_DIR, "ch1_text.html")
SEEN_FILE = os.path.join(DOCS_DIR, "seen_ch1.json")
META_FILE = os.path.join(DOCS_DIR, "meta_ch1.json")
TMP_DIR = "tmp_audio_ch1"

os.makedirs(EPISODES_DIR, exist_ok=True)
os.makedirs(TMP_DIR, exist_ok=True)


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def clean_html(raw_text):
    if not raw_text:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", raw_text)
    return re.sub(r"\s+", " ", html.unescape(no_tags)).strip()


def parse_date(date_str):
    if not date_str:
        return None
    date_str = date_str.strip()
    try:
        dt = parsedate_to_datetime(date_str)
        return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def parse_feed_items(source_name, feed_url, max_items=8):
    """RSS 2.0 / RSS 1.0(RDF) / Atom に共通対応したフィード取得"""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; MyMorningCast/1.0)",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    }
    req = urllib.request.Request(feed_url, headers=headers)
    items = []
    try:
        xml_bytes = urllib.request.urlopen(req, timeout=15).read()
        root = ET.fromstring(xml_bytes)

        # 1) RSS 2.0
        for el in root.findall(".//channel/item")[:max_items]:
            title = clean_html(el.findtext("title") or "")
            link = (el.findtext("link") or "").strip()
            desc = clean_html(el.findtext("description") or "")[:400]
            pub_dt = parse_date(el.findtext("pubDate"))
            if title and link:
                items.append({"source": source_name, "title": title, "link": link, "summary": desc, "dt": pub_dt})

        # 2) RSS 1.0 / RDF (はてなブックマーク等)
        if not items:
            ns_rdf = {"rss1": "http://purl.org/rss/1.0/", "dc": "http://purl.org/dc/elements/1.1/"}
            for el in root.findall("rss1:item", ns_rdf)[:max_items]:
                title = clean_html(el.findtext("rss1:title", "", ns_rdf))
                link = (el.findtext("rss1:link", "", ns_rdf)).strip()
                desc = clean_html(el.findtext("rss1:description", "", ns_rdf))[:400]
                pub_dt = parse_date(el.findtext("dc:date", "", ns_rdf))
                if title and link:
                    items.append({"source": source_name, "title": title, "link": link, "summary": desc, "dt": pub_dt})

        # 3) Atom (Zenn / Publickey等)
        if not items:
            ns_atom = {"atom": "http://www.w3.org/2005/Atom"}
            for el in root.findall("atom:entry", ns_atom)[:max_items]:
                title = clean_html(el.findtext("atom:title", "", ns_atom))
                link_el = el.find("atom:link", ns_atom)
                link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
                desc = clean_html(
                    el.findtext("atom:summary", "", ns_atom) or el.findtext("atom:content", "", ns_atom)
                )[:400]
                pub_dt = parse_

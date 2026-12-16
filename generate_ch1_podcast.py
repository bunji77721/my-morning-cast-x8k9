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
                pub_dt = parse_date(
                    el.findtext("atom:published", "", ns_atom) or el.findtext("atom:updated", "", ns_atom)
                )
                if title and link:
                    items.append({"source": source_name, "title": title, "link": link, "summary": desc, "dt": pub_dt})
    except Exception as e:
        print(f"フィード取得スキップ ({source_name}): {e}")

    return items


def collect_fresh_articles(feed_list, seen_keys, hours=36, per_feed=5):
    """未放送かつ直近の記事だけを重複なく収集"""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    collected = []
    local_titles = set()

    for source_name, url in feed_list:
        raw_items = parse_feed_items(source_name, url, max_items=8)
        count = 0
        for it in raw_items:
            key = it["link"]
            norm_title = re.sub(r"\s+", "", it["title"].lower())[:40]
            if key in seen_keys or norm_title in seen_keys or norm_title in local_titles:
                continue
            if it["dt"] is not None and it["dt"] < cutoff:
                continue

            local_titles.add(norm_title)
            it["norm_title"] = norm_title
            collected.append(it)
            count += 1
            if count >= per_feed:
                break

    return collected


def call_gemini(client, prompt, max_retries=3):
    """普段は3.8-flash、混雑や上限時は3.5-flash-liteへ自動切替"""
    for model_name in [MODEL_NAME, FALLBACK_MODEL]:
        for attempt in range(max_retries):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                time.sleep(5)
                return response.text.strip()
            except Exception as e:
                err_str = str(e)
                print(f"APIエラー ({model_name} / {attempt + 1}/{max_retries}回目): {err_str}")
                if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                    break
                if attempt < max_retries - 1:
                    time.sleep(20 * (attempt + 1))
        print(f"{model_name} から予備モデルへ切り替えます...")
    raise RuntimeError("すべてのモデルで台本生成に失敗しました")


def format_articles(items):
    if not items:
        return "（該当する新着記事なし）"
    lines = []
    for idx, it in enumerate(items, 1):
        summary_part = f"\n  概要: {it['summary']}" if it["summary"] else ""
        lines.append(f"[{idx}] ({it['source']}) {it['title']}{summary_part}")
    return "\n".join(lines)


def generate_ch1_script_parts(official_items, tech_items):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    today_str = datetime.datetime.now(JST).strftime("%Y年%m月%d日")
    parts = []

    official_text = format_articles(official_items[:18])
    tech_text = format_articles(tech_items[:18])

    # 1回目：オープニング ＋ 前半（主要AIサービス定点監視）
    part1_prompt = f"""
あなたは落ち着いた知的な男性ラジオキャスターです。今日は{today_str}です。
愛犬（ダリとベティ）との朝の散歩中に聴くニュース番組「Ch1：朝のAI・テックニュースラジオ」の【オープニング〜前半：主要AIサービス定点監視パート】の台本を作成してください。

【収集された直近のAI関連ニュース素材】
{official_text}

【構成とボリュームのルール（厳守）】
- 全体で**2,600〜3,200文字程度（約6〜8分）**の聴き応えのある解説にすること。
- 最初にオープニング（「おはようございます。{today_str}、朝のAI・テックニュースラジオです」から始め、前半は主要AIサービスの定点監視、後半はエンジニア・テック界隈の注目トレンドをお届けする旨を簡潔に案内）。
- 前半では定点監視対象（Google / Gemini、OpenAI / ChatGPT、Anthropic / Claude、Notion、Apple Intelligence）について、素材の中に実質的なアップデート・新機能・料金や仕様変更・重要な報道があるものを厳選して深く解説すること。
- 大きな動きが見当たらないサービスについては無理に噂話で膨らませず、「本日は大きな公式アップデートはありませんでした」と一言でスッキリ通過すること。
- 各トピックでは「何が起きたか → 何が変わるのか（従来との違い） → 個人や実務への影響」を耳だけで理解できるよう具体的に語ること。
- 音声合成でそのまま読み上げるため、マークダウン記号（#、*、-など）、URL、ト書き（[BGM]など）は含めないこと。
"""
    print("Ch1 台本生成中 (1/3): オープニング＋主要AI定点監視...")
    parts.append(call_gemini(client, part1_prompt))

    # 2回目：後半（エンジニア・テック注目ニュース深掘り）
    part2_prompt = f"""
あなたは落ち着いた知的な男性ラジオキャスターです。
ニュース番組「Ch1：朝のAI・テックニュースラジオ」の【後半：エンジニア＆テック注目トレンドパート】の台本を作成してください（「ここからは後半、エンジニア・テック界隈の注目記事を見ていきましょう」から自然に始める）。

【収集された直近のエンジニア・テック記事素材（国内外）】
{tech_text}

【構成とボリュームのルール（厳守）】
- 全体で**3,200〜3,800文字程度（約8〜10分）**の充実したボリュームで書くこと。
- 上記の素材から、個人開発・AI活用・Web技術・海外Hacker Newsの話題など、特に面白く示唆に富むトピックを**5〜6本**厳選して順番に解説すること。
- 単なるタイトル読み上げではなく、1本あたり500〜650文字程度かけて「どんな技術・記事か → なぜ注目されているのか → 知っておくと役立つポイント」を噛み砕いて解説すること（英語タイトルの記事も自然な日本語で内容を噛み砕くこと）。
- 音声合成でそのまま読み上げるため、マークダウン記号（#、*、-など）、URL、ト書きは含めないこと。
"""
    print("Ch1 台本生成中 (2/3): エンジニア＆テック注目トレンド...")
    parts.append(call_gemini(client, part2_prompt))

    # 3回目：視野拡張枠 ＋ エンディング
    part3_prompt = f"""
あなたは落ち着いた知的な男性ラジオキャスターです。
「Ch1：朝のAI・テックニュースラジオ」の締めくくりパートを作成してください。

【本日の素材サマリー】
主要AI動向:
{official_text[:1500]}

テック記事動向:
{tech_text[:1500]}

【構成とボリュームのルール】
- 全体で**800〜1,000文字程度（約2〜3分）**。
- 前半は【今日の視野拡張コラム】として、今日のAI・テックニュースの流れから一歩視野を広げた「周辺領域の面白い動き・歴史的な比較・異分野との掛け合わせ視点」を1つコラム形式で語ること。
- 後半は番組全体の爽やかな締めくくりと、ダリとベティとの朝の散歩が良い時間になるよう願う挨拶で終えること（チャットでの壁打ち案内は入れないこと）。
- 音声合成でそのまま読むため、記号（#や*）やト書きは書かないこと。
"""
    print("Ch1 台本生成中 (3/3): 視野拡張コラム＋エンディング...")
    parts.append(call_gemini(client, part3_prompt))

    return parts


async def generate_merged_mp3(parts, output_path):
    tmp_files = []
    for i, text in enumerate(parts):
        tmp_path = os.path.join(TMP_DIR, f"part_{i:02d}.mp3")
        print(f"Ch1 音声合成中 (パート {i+1}/{len(parts)}: {len(text)}文字)...")
        communicate = edge_tts.Communicate(text, voice=VOICE_NAME, rate="+5%")
        await communicate.save(tmp_path)
        tmp_files.append(tmp_path)

    with open(output_path, "wb") as outfile:
        for tmp_path in tmp_files:
            with open(tmp_path, "rb") as infile:
                outfile.write(infile.read())
            os.remove(tmp_path)


def build_rss_feed(today_slug, today_title, official_items, tech_items, meta_db):
    now = datetime.datetime.now(JST)
    ai_links = "\n".join([f"・[{it['source']}] {it['title']}\n  {it['link']}" for it in official_items[:6]])
    tech_links = "\n".join([f"・[{it['source']}] {it['title']}\n  {it['link']}" for it in tech_items[:8]])

    desc = (
        f"{today_title}\n\n"
        f"【主要AIサービス動向（候補素材）】\n{ai_links or '・特筆すべき新着なし'}\n\n"
        f"【エンジニア・テック注目記事（候補素材）】\n{tech_links or '・特筆すべき新着なし'}"
    )

    meta_db[today_slug] = {
        "title": today_title,
        "description": desc,
        "pubDate": format_datetime(now),
    }

    mp3_files = sorted(glob.glob(os.path.join(EPISODES_DIR, "*.mp3")), reverse=True)
    for old_file in mp3_files[KEEP_EPISODES:]:
        old_slug = os.path.basename(old_file).replace(".mp3", "")
        os.remove(old_file)
        meta_db.pop(old_slug, None)

    save_json(META_FILE, meta_db)
    mp3_files = sorted(glob.glob(os.path.join(EPISODES_DIR, "*.mp3")), reverse=True)

    items_xml = ""
    for mp3_path in mp3_files:
        filename = os.path.basename(mp3_path)
        slug = filename.replace(".mp3", "")
        size = os.path.getsize(mp3_path)
        mp3_url = f"{BASE_URL}/episodes_ch1/{filename}"

        info = meta_db.get(slug, {})
        ep_title = info.get("title", f"{slug} 朝のAI・テックニュースラジオ")
        ep_desc = info.get("description", f"{slug} のAI・テックニュースまとめ")
        pub_date = info.get("pubDate", format_datetime(now))

        safe_desc = ep_desc.replace("]]>", "]]]]><![CDATA[>")
        items_xml += f"""
    <item>
      <title>{escape(ep_title)}</title>
      <description><![CDATA[{safe_desc}]]></description>
      <enclosure url="{escape(mp3_url)}" length="{size}" type="audio/mpeg" />
      <guid isPermaLink="false">{escape(mp3_url)}</guid>
      <pubDate>{pub_date}</pubDate>
    </item>"""

    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>Ch1：朝のAI・テックニュースラジオ</title>
    <link>{escape(BASE_URL)}</link>
    <description>主要AIサービスの公式アップデートと国内外のエンジニア注目記事を毎朝まとめる自分専用ポッドキャスト</description>
    <language>ja</language>
    <itunes:author>My Morning Cast</itunes:author>
    <itunes:explicit>false</itunes:explicit>{items_xml}
  </channel>
</rss>
"""
    with open(FEED_PATH, "w", encoding="utf-8") as f:
        f.write(rss_xml)


def main():
    seen_list = load_json(SEEN_FILE, [])
    seen_set = set(seen_list)
    meta_db = load_json(META_FILE, {})

    official_items = collect_fresh_articles(OFFICIAL_AI_FEEDS, seen_set, hours=36, per_feed=4)
    tech_items = collect_fresh_articles(TECH_NEWS_FEEDS, seen_set, hours=36, per_feed=5)
    print(f"Ch1 収集記事数 -> AI動向: {len(official_items)}件 / テック記事: {len(tech_items)}件")

    if not official_items and not tech_items:
        print("新着ニュースが取得できなかったため、本日のCh1はお休みします。")
        return

    today_slug = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    today_title = f"{today_slug} 朝のAI・テックニュースラジオ"

    parts = generate_ch1_script_parts(official_items, tech_items)
    mp3_path = os.path.join(EPISODES_DIR, f"{today_slug}.mp3")
    asyncio.run(generate_merged_mp3(parts, mp3_path))

    build_rss_feed(today_slug, today_title, official_items, tech_items, meta_db)

    newly_used = []
    for it in official_items[:18] + tech_items[:18]:
        newly_used.append(it["link"])
        newly_used.append(it["norm_title"])
    save_json(SEEN_FILE, (seen_list + newly_used)[-800:])
    print("Ch1の番組生成が完了しました！")


if __name__ == "__main__":
    main()

import os
import re
import glob
import json
import time
import asyncio
import datetime
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
from email.utils import format_datetime
import edge_tts
from google import genai
from youtube_transcript_api import YouTubeTranscriptApi

# === 設定エリア ===
YOUTUBE_HANDLES = [
    "https://www.youtube.com/@leo_tohyama",
    "https://www.youtube.com/@AI仙人ch",
    "https://www.youtube.com/@the-front-line-of-side-hustles",
    "https://www.youtube.com/@AIDesignJuku",
    "https://www.youtube.com/@keitoaiweb",
    "https://www.youtube.com/@aivtuber2866",
]

MAX_VIDEOS_PER_EPISODE = 5
KEEP_EPISODES = 10
MODEL_NAME = "gemini-3.8-flash"
FALLBACK_MODEL = "gemini-3.5-flash-lite"

JST = datetime.timezone(datetime.timedelta(hours=9))
REPO_OWNER, REPO_NAME = os.environ["GITHUB_REPOSITORY"].split("/")
BASE_URL = f"https://{REPO_OWNER}.github.io/{REPO_NAME}"
DOCS_DIR = "docs"
EPISODES_DIR = os.path.join(DOCS_DIR, "episodes")
SEEN_FILE = os.path.join(DOCS_DIR, "seen_ch2.json")
META_FILE = os.path.join(DOCS_DIR, "meta_ch2.json")
TMP_DIR = "tmp_audio_ch2"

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


def get_channel_id(handle_url):
    """YouTubeの@ハンドルURLからチャンネルIDを取得"""
    parsed = urllib.parse.urlsplit(handle_url)
    encoded_path = urllib.parse.quote(parsed.path, safe="/@")
    safe_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, encoded_path, parsed.query, parsed.fragment))

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
        "Cookie": "CONSENT=YES+cb.20210328-17-p0.en+FX+667",
    }
    req = urllib.request.Request(safe_url, headers=headers)
    try:
        html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
        patterns = [
            r'itemprop="identifier" content="(UC[\w-]+)"',
            r'itemprop="channelId" content="(UC[\w-]+)"',
            r'"externalId":"(UC[\w-]+)"',
            r'"channelId":"(UC[\w-]+)"',
            r'https://www\.youtube\.com/channel/(UC[\w-]+)',
        ]
        for p in patterns:
            match = re.search(p, html)
            if match:
                return match.group(1)
    except Exception as e:
        print(f"ID取得失敗 ({handle_url}): {e}")
    return None


def extract_video_id(url):
    m = re.search(r"(?:v=|/shorts/|youtu\.be/)([a-zA-Z0-9_-]{11})", url)
    return m.group(1) if m else url


def fetch_transcript(video_id):
    """動画の字幕（日本語優先）を取得。失敗時は空文字を返す"""
    if not video_id or len(video_id) != 11:
        return ""
    try:
        if hasattr(YouTubeTranscriptApi, "get_transcript"):
            entries = YouTubeTranscriptApi.get_transcript(video_id, languages=["ja", "en"])
            text = " ".join([e.get("text", "") for e in entries])
        else:
            api = YouTubeTranscriptApi()
            fetched = api.fetch(video_id, languages=["ja", "en"])
            text = " ".join([snippet.text for snippet in fetched])
        return text[:8000]
    except Exception as e:
        print(f"字幕取得スキップ ({video_id}): {e}")
        return ""


def fetch_yesterday_videos(seen_ids):
    """前日（JST 0:00〜23:59）に公開された未放送動画のみを取得"""
    now_jst = datetime.datetime.now(JST)
    today_start = now_jst.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - datetime.timedelta(days=1)
    print(f"対象期間 (JST): {yesterday_start.isoformat()} 〜 {today_start.isoformat()}")

    candidates = []
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "media": "http://search.yahoo.com/mrss/",
    }

    for url in YOUTUBE_HANDLES:
        cid = get_channel_id(url)
        if not cid:
            continue
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
        try:
            xml_data = urllib.request.urlopen(rss_url, timeout=15).read()
            root = ET.fromstring(xml_data)
            channel_name = root.find("atom:title", ns).text
            for entry in root.findall("atom:entry", ns)[:5]:
                title = entry.find("atom:title", ns).text
                link = entry.find("atom:link", ns).attrib["href"]
                video_id = extract_video_id(link)
                if video_id in seen_ids:
                    continue

                published_str = entry.find("atom:published", ns).text
                pub_dt_jst = datetime.datetime.fromisoformat(published_str.replace("Z", "+00:00")).astimezone(JST)

                if yesterday_start <= pub_dt_jst < today_start:
                    desc_el = entry.find("media:group/media:description", ns)
                    desc = (desc_el.text or "")[:1200] if desc_el is not None else ""
                    candidates.append((pub_dt_jst, {
                        "channel": channel_name,
                        "title": title,
                        "link": link,
                        "video_id": video_id,
                        "published": pub_dt_jst.isoformat(),
                        "description": desc,
                        "transcript": "",
                    }))
        except Exception as e:
            print(f"RSS取得失敗 ({url}): {e}")

    candidates.sort(key=lambda x: x[0], reverse=True)
    selected = [x[1] for x in candidates[:MAX_VIDEOS_PER_EPISODE]]

    for v in selected:
        v["transcript"] = fetch_transcript(v["video_id"])
        print(f"動画準備完了: {v['title'][:25]}... (字幕文字数: {len(v['transcript'])})")

    return selected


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


def format_videos_block(videos, start_idx):
    blocks = []
    for i, v in enumerate(videos, start_idx):
        body = (
            f"【動画の字幕（文字起こし）】\n{v['transcript']}"
            if v["transcript"]
            else f"【動画の概要欄】\n{v['description']}"
        )
        blocks.append(
            f"=== {i}本目 ===\n"
            f"【チャンネル名】{v['channel']}\n"
            f"【動画タイトル】{v['title']}\n"
            f"{body}"
        )
    return "\n\n".join(blocks)


def generate_all_script_parts(videos):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    today_str = datetime.datetime.now(JST).strftime("%Y年%m月%d日")
    parts = []

    titles_list = "\n".join([f"- {v['channel']}：{v['title']}" for v in videos])
    first_half = videos[:2]
    second_half = videos[2:]

    part1_prompt = f"""
あなたはテクノロジーとAIに精通したプロのラジオパーソナリティです。今日は{today_str}です。
愛犬（ダリとベティ）との朝の散歩中に聴くポッドキャスト番組「Ch2：朝のYouTube AIラジオ」の【前半パート】の台本を作成してください。

【今日の全ラインナップ（昨日公開された新着・全{len(videos)}本）】
{titles_list}

【このパートで深掘りする動画（1〜{len(first_half)}本目）】
{format_videos_block(first_half, 1)}

【構成とボリュームのルール（厳守）】
- 最初にオープニング（300〜400文字程度。「おはようございます！」から始め、今日のラインナップをテンポよく予告）。
- 続いて、上記{len(first_half)}本の動画を1本ずつじっくり深掘り解説する。
- **動画1本あたり1,500〜1,800文字程度**の充実したボリュームで書くこと。表面的なダイジェストにしないこと。
- 各動画では「①テーマ・課題意識 → ②具体的な手順・比較・注目発言や数値 → ③メリットと注意点・業界トレンド → ④個人ユーザーとしての実践的な活かし方」まで音声だけで完結して理解できるように掘り下げること。
- 音声合成でそのまま読み上げるため、マークダウン記号（#、*、-など）、URL、ト書き（[BGM]など）は含めないこと。
"""
    print("Ch2 台本生成中 (1/3): オープニング＋前半...")
    parts.append(call_gemini(client, part1_prompt))

    if second_half:
        part2_prompt = f"""
あなたはテクノロジーとAIに精通したプロのラジオパーソナリティです。
ポッドキャスト番組「Ch2：朝のYouTube AIラジオ」の【後半パート】の台本を作成してください（「続いて後半にまいりましょう」などから自然に始める）。

【このパートで深掘りする動画（3〜{len(videos)}本目）】
{format_videos_block(second_half, 3)}

【構成とボリュームのルール（厳守）】
- 上記{len(second_half)}本の動画を1本ずつじっくり深掘り解説する。
- **動画1本あたり1,500〜1,800文字程度**の充実したボリュームで書くこと。途中で省略したり短くまとめたりしないこと。
- 各動画では「①テーマ・課題意識 → ②具体的な手順・比較・注目発言や数値 → ③メリットと注意点・業界トレンド → ④個人ユーザーとしての実践的な活かし方」まで音声だけで完結して理解できるように掘り下げること。
- 音声合成でそのまま読み上げるため、マークダウン記号（#、*、-など）、URL、ト書きは含めないこと。
"""
        print("Ch2 台本生成中 (2/3): 後半...")
        parts.append(call_gemini(client, part2_prompt))

    part3_prompt = f"""
あなたはプロのラジオパーソナリティです。
以下のラインナップを解説し終えたあとの、番組の締めくくりパートを作成してください。

【今日扱った動画】
{titles_list}

【構成とボリュームのルール】
- 全体で700〜900文字程度（約2分）。
- 前半は【今日の視野拡張枠】として、今日の動画の文脈から一歩視野を広げた「次に知っておくと面白い海外トレンド・関連技術・異分野の視点」を1つわかりやすく解説すること。
- 後半は今日のまとめと、ダリとベティとの気持ちの良い1日を願う爽やかな挨拶で終えること（チャットでの壁打ち案内などは入れず、ラジオ番組としてきれいに締めること）。
- 音声合成でそのまま読むため、記号（#や*）やト書きは書かないこと。
"""
    print("Ch2 台本生成中 (3/3): 視野拡張枠＋エンディング...")
    parts.append(call_gemini(client, part3_prompt))

    return parts


async def generate_merged_mp3(parts, output_path):
    tmp_files = []
    for i, text in enumerate(parts):
        tmp_path = os.path.join(TMP_DIR, f"part_{i:02d}.mp3")
        print(f"Ch2 音声合成中 (パート {i+1}/{len(parts)}: {len(text)}文字)...")
        communicate = edge_tts.Communicate(text, voice="ja-JP-NanamiNeural", rate="+5%")
        await communicate.save(tmp_path)
        tmp_files.append(tmp_path)

    with open(output_path, "wb") as outfile:
        for tmp_path in tmp_files:
            with open(tmp_path, "rb") as infile:
                outfile.write(infile.read())
            os.remove(tmp_path)


def build_rss_feed(today_slug, today_title, videos, meta_db):
    now = datetime.datetime.now(JST)
    links_str = "\n".join([f"・{v['channel']}：{v['title']}\n  {v['link']}" for v in videos])
    meta_db[today_slug] = {
        "title": today_title,
        "description": f"{today_title}\n\n【昨日の新着ピックアップ動画】\n{links_str}",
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
        mp3_url = f"{BASE_URL}/episodes/{filename}"

        info = meta_db.get(slug, {})
        ep_title = info.get("title", f"{slug} 朝のYouTube AIラジオ")
        desc = info.get("description", f"{slug} の朝のYouTubeブリーフィング")
        pub_date = info.get("pubDate", format_datetime(now))

        safe_desc = desc.replace("]]>", "]]]]><![CDATA[>")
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
    <title>Ch2：朝のYouTube AIラジオ</title>
    <link>{escape(BASE_URL)}</link>
    <description>フォロー中YouTuberの前日新着を毎朝深掘りしてお届けする自分専用ポッドキャスト</description>
    <language>ja</language>
    <itunes:author>My Morning Cast</itunes:author>
    <itunes:explicit>false</itunes:explicit>{items_xml}
  </channel>
</rss>
"""
    with open(os.path.join(DOCS_DIR, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(rss_xml)


def main():
    seen_ids = load_json(SEEN_FILE, [])
    meta_db = load_json(META_FILE, {})

    videos = fetch_yesterday_videos(set(seen_ids))
    print(f"前日の未放送動画数: {len(videos)}")

    if not videos:
        print("前日に公開された新着動画がないため、本日のCh2はお休みします。")
        return

    today_slug = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    today_title = f"{today_slug} 朝のYouTube AIラジオ（全{len(videos)}本）"

    parts = generate_all_script_parts(videos)
    mp3_path = os.path.join(EPISODES_DIR, f"{today_slug}.mp3")
    asyncio.run(generate_merged_mp3(parts, mp3_path))

    build_rss_feed(today_slug, today_title, videos, meta_db)

    new_seen = seen_ids + [v["video_id"] for v in videos if v["video_id"] not in seen_ids]
    save_json(SEEN_FILE, new_seen[-300:])
    print("Ch2の番組生成が完了しました！")


if __name__ == "__main__":
    main()

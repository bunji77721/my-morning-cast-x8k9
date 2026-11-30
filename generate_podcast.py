import os
import re
import glob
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

MAX_VIDEOS_PER_EPISODE = 5  # 1回の番組で深掘りする最大動画数（4〜5本で約20〜25分）
MODEL_NAME = "gemini-3.8-flash"

REPO_OWNER, REPO_NAME = os.environ["GITHUB_REPOSITORY"].split("/")
BASE_URL = f"https://{REPO_OWNER}.github.io/{REPO_NAME}"
DOCS_DIR = "docs"
EPISODES_DIR = os.path.join(DOCS_DIR, "episodes")
TMP_DIR = "tmp_audio"
os.makedirs(EPISODES_DIR, exist_ok=True)
os.makedirs(TMP_DIR, exist_ok=True)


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
    """YouTubeのURLから動画IDを抽出"""
    m = re.search(r"(?:v=|/shorts/|youtu\.be/)([a-zA-Z0-9_-]{11})", url)
    return m.group(1) if m else None


def fetch_transcript(video_id):
    """動画の字幕（日本語優先）を取得。失敗時は空文字を返す"""
    if not video_id:
        return ""
    try:
        # 新旧バージョンのyoutube-transcript-api両対応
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


def fetch_recent_videos(hours=48):
    """各チャンネルのRSSから直近の動画を取得し、字幕もあわせて収集"""
    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(hours=hours)
    recent_videos = []
    fallback_videos = []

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
            for entry in root.findall("atom:entry", ns)[:3]:
                title = entry.find("atom:title", ns).text
                link = entry.find("atom:link", ns).attrib["href"]
                published_str = entry.find("atom:published", ns).text
                pub_dt = datetime.datetime.fromisoformat(published_str.replace("Z", "+00:00"))
                desc_el = entry.find("media:group/media:description", ns)
                desc = (desc_el.text or "")[:1200] if desc_el is not None else ""

                item = {
                    "channel": channel_name,
                    "title": title,
                    "link": link,
                    "video_id": extract_video_id(link),
                    "published": published_str,
                    "description": desc,
                    "transcript": "",
                }
                if pub_dt >= cutoff:
                    recent_videos.append((pub_dt, item))
                else:
                    fallback_videos.append((pub_dt, item))
        except Exception as e:
            print(f"RSS取得失敗 ({url}): {e}")

    recent_videos.sort(key=lambda x: x[0], reverse=True)
    selected = [x[1] for x in recent_videos[:MAX_VIDEOS_PER_EPISODE]]

    if not selected and fallback_videos:
        fallback_videos.sort(key=lambda x: x[0], reverse=True)
        selected = [x[1] for x in fallback_videos[:3]]

    # 選ばれた動画だけ字幕を取得
    for v in selected:
        v["transcript"] = fetch_transcript(v["video_id"])
        print(f"動画準備完了: {v['title'][:25]}... (字幕文字数: {len(v['transcript'])})")

    return selected


def call_gemini(client, prompt, max_retries=5):
    """Gemini API呼び出し（503混雑時は長めに待機してリトライ＋別モデルへ自動フォールバック）"""
    models_to_try = [MODEL_NAME]
    try:
        # 予備モデルをAPIから自動取得（flash系を優先）
        for m in client.models.list():
            name = m.name.replace("models/", "")
            if "gemini" in name and "flash" in name and name not in models_to_try:
                models_to_try.append(name)
    except Exception:
        pass

    last_error = None
    for model_name in models_to_try[:3]:
        for attempt in range(max_retries):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                time.sleep(5)
                return response.text.strip()
            except Exception as e:
                last_error = e
                err_str = str(e)
                # 404（非対応モデル）ならすぐ次のモデルへ
                if "404" in err_str or "NOT_FOUND" in err_str:
                    print(f"モデル非対応のためスキップ ({model_name})")
                    break
                wait_sec = 30 * (attempt + 1)
                print(f"API一時エラー ({model_name} / {attempt + 1}/{max_retries}回目): {wait_sec}秒待って再試行します")
                time.sleep(wait_sec)
    raise last_error

def generate_all_script_parts(videos):
    """オープニング・動画ごとの深掘り特集・エンディングをパート別に生成"""
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    jst = datetime.timezone(datetime.timedelta(hours=9))
    today_str = datetime.datetime.now(jst).strftime("%Y年%m月%d日")
    parts = []

    titles_list = "\n".join([f"- {v['channel']}：{v['title']}" for v in videos])

    # 1. オープニング
    opening_prompt = f"""
あなたはプロのラジオパーソナリティです。今日は{today_str}です。
愛犬（ダリとベティ）との朝の散歩中に聴くポッドキャスト番組「Ch2：朝のYouTube AIラジオ」のオープニングトークを作成してください。
【今日紹介するラインナップ】
{titles_list}

【ルール】
- 300〜400文字程度。明るく自然な話し言葉（「おはようございます！」から始める）。
- 今日のラインナップをテンポよく予告し、最初のコーナーへ繋ぐこと。
- 音声合成でそのまま読むため、記号（#や*）やト書き（[BGM]など）は一切書かないこと。
"""
    parts.append(call_gemini(client, opening_prompt))

    # 2. 動画1本ごとの深掘り特集（1本あたり約1,500〜1,800文字＝約4〜5分）
    for idx, v in enumerate(videos, 1):
        source_body = (
            f"【動画の字幕（文字起こし）】\n{v['transcript']}"
            if v["transcript"]
            else f"【動画の概要欄】\n{v['description']}"
        )
        video_prompt = f"""
あなたはテクノロジーとAIに精通したラジオパーソナリティです。
リスナーが朝の散歩中にしっかりインプットできるよう、以下のYouTube動画1本を**じっくり深掘り解説する特集コーナー**の台本を書いてください。

【コーナー番号】{idx}本目（全{len(videos)}本中）
【チャンネル名】{v['channel']}
【動画タイトル】{v['title']}
{source_body}

【構成とボリュームのルール】
- **必ず1,500〜1,800文字程度（読み上げ4〜5分）**の充実したボリュームで書くこと。表面的な紹介で終わらせないこと。
- 以下の流れで深く掘り下げること：
  1. どんなテーマ・課題意識の動画か（導入）
  2. 動画の中で語られている具体的な内容、手順、比較ポイント、注目すべき発言や数値の解説
  3. メリットだけでなく、注意点や限界、背景にあるAI業界のトレンドとの繋がり
  4. 個人ユーザーとして今日からどう活かせるか、散歩後にGeminiと壁打ちするならどんな視点が面白いか
- 自然な話し言葉で、聴いていて頭に入りやすいリズムにすること。
- 音声合成でそのまま読み上げるため、マークダウン記号（#、*、-など）、URL、ト書きは一切含めないこと。
"""
        print(f"台本生成中 ({idx}/{len(videos)}): {v['title'][:25]}...")
        parts.append(call_gemini(client, video_prompt))

    # 3. 視野拡張枠＆エンディング
    ending_prompt = f"""
あなたはプロのラジオパーソナリティです。
以下のラインナップを解説し終えたあとの、番組の締めくくりパートを作成してください。
【今日扱った動画】
{titles_list}

【構成とボリュームのルール】
- 全体で800〜1,000文字程度（約2〜3分）。
- 前半は【今日の視野拡張枠】として、今日の動画の文脈から一歩視野を広げた「次に知っておくと面白い海外トレンド・関連技術・異分野の視点」を1つ深く提案すること。
- 後半は「散歩から帰ったら、気になったトピックをぜひGeminiと壁打ちしてみてください」といった締めくくりと、ダリとベティとの良い1日を願う挨拶で終えること。
- 音声合成でそのまま読むため、記号（#や*）やト書きは一切書かないこと。
"""
    parts.append(call_gemini(client, ending_prompt))
    return parts


async def generate_merged_mp3(parts, output_path):
    """パートごとにEdge-TTSで音声化し、1本のMP3ファイルに結合する"""
    tmp_files = []
    for i, text in enumerate(parts):
        tmp_path = os.path.join(TMP_DIR, f"part_{i:02d}.mp3")
        print(f"音声合成中 (パート {i+1}/{len(parts)}: {len(text)}文字)...")
        communicate = edge_tts.Communicate(text, voice="ja-JP-NanamiNeural", rate="+5%")
        await communicate.save(tmp_path)
        tmp_files.append(tmp_path)

    # 同じ設定のMP3ファイルを順番に結合
    with open(output_path, "wb") as outfile:
        for tmp_path in tmp_files:
            with open(tmp_path, "rb") as infile:
                outfile.write(infile.read())
            os.remove(tmp_path)


def build_rss_feed(today_slug, today_title, videos):
    """Podcast用のfeed.xmlを生成（CDATA対応・Apple Podcast準拠）"""
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now = datetime.datetime.now(jst)

    mp3_files = sorted(glob.glob(os.path.join(EPISODES_DIR, "*.mp3")), reverse=True)
    for old_file in mp3_files[14:]:
        os.remove(old_file)

    mp3_files = sorted(glob.glob(os.path.join(EPISODES_DIR, "*.mp3")), reverse=True)

    items_xml = ""
    for mp3_path in mp3_files:
        filename = os.path.basename(mp3_path)
        slug = filename.replace(".mp3", "")
        size = os.path.getsize(mp3_path)
        mp3_url = f"{BASE_URL}/episodes/{filename}"

        if slug == today_slug:
            links_str = "\n".join([f"・{v['channel']}：{v['title']}\n  {v['link']}" for v in videos])
            desc = f"{today_title}\n\n【今朝のピックアップ動画】\n{links_str}"
            ep_title = today_title
        else:
            desc = f"{slug} の朝のYouTubeブリーフィング"
            ep_title = f"{slug} 朝のYouTubeブリーフィング"

        safe_desc = desc.replace("]]>", "]]]]><![CDATA[>")
        title_esc = escape(ep_title)

        items_xml += f"""
    <item>
      <title>{title_esc}</title>
      <description><![CDATA[{safe_desc}]]></description>
      <enclosure url="{escape(mp3_url)}" length="{size}" type="audio/mpeg" />
      <guid isPermaLink="false">{escape(mp3_url)}</guid>
      <pubDate>{format_datetime(now)}</pubDate>
    </item>"""

    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>Ch2：朝のYouTube AIラジオ</title>
    <link>{escape(BASE_URL)}</link>
    <description>フォロー中YouTuberの新着を毎朝自動要約してお届けする自分専用ポッドキャスト</description>
    <language>ja</language>
    <itunes:author>My Morning Cast</itunes:author>
    <itunes:explicit>false</itunes:explicit>{items_xml}
  </channel>
</rss>
"""
    with open(os.path.join(DOCS_DIR, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(rss_xml)


def main():
    jst = datetime.timezone(datetime.timedelta(hours=9))
    today_slug = datetime.datetime.now(jst).strftime("%Y-%m-%d")
    today_title = f"{today_slug} 朝のYouTube AIラジオ"

    videos = fetch_recent_videos(hours=48)
    print(f"取得動画数: {len(videos)}")

    parts = generate_all_script_parts(videos)
    mp3_path = os.path.join(EPISODES_DIR, f"{today_slug}.mp3")
    asyncio.run(generate_merged_mp3(parts, mp3_path))

    build_rss_feed(today_slug, today_title, videos)
    print("5倍ボリューム版の生成が完了しました！")


if __name__ == "__main__":
    main()

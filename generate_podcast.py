import os
import re
import glob
import asyncio
import datetime
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
from email.utils import format_datetime
import edge_tts
from google import genai

# === 設定エリア ===
YOUTUBE_HANDLES = [
    "https://www.youtube.com/@leo_tohyama",
    "https://www.youtube.com/@AI仙人ch",
    "https://www.youtube.com/@the-front-line-of-side-hustles",
    "https://www.youtube.com/@AIDesignJuku",
    "https://www.youtube.com/@keitoaiweb",
    "https://www.youtube.com/@aivtuber2866",
]

REPO_OWNER, REPO_NAME = os.environ["GITHUB_REPOSITORY"].split("/")
BASE_URL = f"https://{REPO_OWNER}.github.io/{REPO_NAME}"
DOCS_DIR = "docs"
EPISODES_DIR = os.path.join(DOCS_DIR, "episodes")
os.makedirs(EPISODES_DIR, exist_ok=True)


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
        print(f"IDパターン不一致 ({handle_url})")
    except Exception as e:
        print(f"ID取得失敗 ({handle_url}): {e}")
    return None


def fetch_recent_videos(hours=48):
    """各チャンネルのRSSから直近の動画を取得"""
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
                desc = (desc_el.text or "")[:600] if desc_el is not None else ""

                item = {
                    "channel": channel_name,
                    "title": title,
                    "link": link,
                    "published": published_str,
                    "description": desc,
                }
                if pub_dt >= cutoff:
                    recent_videos.append(item)
                else:
                    fallback_videos.append((pub_dt, item))
        except Exception as e:
            print(f"RSS取得失敗 ({url}): {e}")

    if not recent_videos and fallback_videos:
        fallback_videos.sort(key=lambda x: x[0], reverse=True)
        recent_videos = [x[1] for x in fallback_videos[:3]]
    return recent_videos


def generate_radio_script(videos):
    """Gemini APIで散歩中に聴きやすいラジオ台本を生成"""
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    jst = datetime.timezone(datetime.timedelta(hours=9))
    today_str = datetime.datetime.now(jst).strftime("%Y年%m月%d日")

    if videos:
        videos_text = ""
        for i, v in enumerate(videos, 1):
            videos_text += (
                f"\n{i}. チャンネル: {v['channel']}\n"
                f"   タイトル: {v['title']}\n"
                f"   URL: {v['link']}\n"
                f"   概要抜粋: {v['description']}\n"
            )
    else:
        videos_text = "本日は対象チャンネルからの新着動画が取得できませんでした。AI業界の一般的な注目トピックを1つ紹介してください。"

    prompt = f"""
あなたはプロのラジオパーソナリティです。
今日は{today_str}です。リスナーが愛犬（ダリとベティ）との朝の散歩中にイヤホンで聞き流すための、日本語のポッドキャスト台本を作成してください。

【紹介するYouTube動画一覧】
{videos_text}

【台本作成のルール】
- 話し言葉で、自然で聴き心地の良いトーンにすること（「おはようございます！」から始める）。
- 各動画について「どのチャンネルのどんなテーマか」「内容の要点」「リスナーにとっての注目ポイント」を分かりやすく解説すること。
- 最後に【視野拡張枠】として、これらAI・副業・最新テックの文脈に近い、リスナーが次に調べると面白そうな関連キーワードや視点を1つ提案して締めること。
- 音声合成でそのまま読み上げるため、マークダウン記号（# や * や URLなど）やト書き（[BGM]など）は一切書かず、純粋に読み上げるセリフ本文のみを出力すること。
"""
    response = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=prompt,
    )
    return response.text.strip()


async def text_to_mp3(text, output_path):
    """Edge-TTS（無料）で自然な日本語音声のMP3を生成"""
    communicate = edge_tts.Communicate(text, voice="ja-JP-NanamiNeural", rate="+5%")
    await communicate.save(output_path)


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

        # CDATA内で問題になる文字列だけ安全化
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

    script = generate_radio_script(videos)
    mp3_path = os.path.join(EPISODES_DIR, f"{today_slug}.mp3")
    asyncio.run(text_to_mp3(script, mp3_path))

    build_rss_feed(today_slug, today_title, videos)
    print("完了しました！")


if __name__ == "__main__":
    main()

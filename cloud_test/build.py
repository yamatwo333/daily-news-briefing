"""Validate one public news request, synthesize it locally, and build a Pages site.

No model API, Google Doc credential, repository configuration, or remote source
article is read by this program. News research and writing happen in ChatGPT.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import html
from http.client import IncompleteRead
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import wave

VOICE = "VOICEVOX:玄野武宏"
SPEAKER_UUID = "c30dc15a-0992-4f8d-8bb8-ad3b314e6a6f"
ENGINE_VERSION = "0.25.2"
LISTENING_POLICY = "eight-minute-v1"
MAX_AUDIO_SECONDS = 600
MAX_MANUSCRIPT_CHARACTERS = 4200
SETTINGS = dict(speedScale=1.2, intonationScale=0.8, pauseLengthScale=0.9,
                volumeScale=1.0, prePhonemeLength=0.1,
                postPhonemeLength=0.12, outputStereo=False)
GENRE_CUE = r"(?:まずは|続いては|続いて|次は|最後は)[、，\s]*[^。\n]{1,40}のニュースです。"


def validate_spoken_structure(text):
    """Check new daily scripts without rejecting historical schema-1 inputs."""
    genres, stories, section_stories = 0, 0, 0
    for block in text.strip().split("\n\n"):
        if re.fullmatch(GENRE_CUE, block.strip()):
            if genres and not section_stories:
                raise ValueError("本文のないジャンル案内です")
            genres += 1
            section_stories = 0
            continue
        headline, separator, body = block.partition("\n")
        if (not genres or not separator or not body.strip() or
                not headline.endswith("。") or headline.count("。") != 1 or
                not 2 <= len(headline) <= 80):
            raise ValueError("各記事にはジャンル案内と独立した短い見出し行が必要です")
        stories += 1
        section_stories += 1
    if not genres or not section_stories:
        raise ValueError("ジャンル案内と記事が必要です")
    return dict(genres=genres, stories=stories)


def timestamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("日時にはタイムゾーンが必要です")
    return dt


def validate(data, now=None):
    now = now or datetime.now(timezone.utc)
    if data.get("schema_version") != 1:
        raise ValueError("未対応のschema_version")
    if not re.fullmatch(r"test-[0-9]{8}T[0-9]{6}Z", data.get("id", "")):
        raise ValueError("不正なテストID")
    cutoff, written = timestamp(data["cutoff_at"]), timestamp(data["written_at"])
    if not now - timedelta(hours=48) <= cutoff <= written <= now + timedelta(minutes=5):
        raise ValueError("原稿が古いか、未来の日時です")
    if written - cutoff > timedelta(hours=6):
        raise ValueError("確認から執筆までの間隔が長すぎます")
    text = data["manuscript"]
    if not isinstance(text, str) or not 100 <= len(text) <= 9000:
        raise ValueError("原稿の長さは100〜9000文字です")
    if re.search(r"https?://|<script|sync_secret|sk-proj-", text, re.I):
        raise ValueError("読み上げ本文にURL・秘密値・スクリプトは使えません")
    sources = data["sources"]
    if not isinstance(sources, list) or not 1 <= len(sources) <= 60:
        raise ValueError("出典が必要です")
    for source in sources:
        url = urllib.parse.urlsplit(source["url"])
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("出典は認証情報を含まないHTTPS URLにしてください")
        if not isinstance(source.get("title"), str) or not 1 <= len(source["title"]) <= 300:
            raise ValueError("出典の表題が必要です")
    listening = data.get("listening_policy")
    if listening is not None:
        if listening != LISTENING_POLICY or "edition" not in data:
            raise ValueError("未対応の再生時間方針、または配信形式がありません")
        if len(text) > MAX_MANUSCRIPT_CHARACTERS:
            raise ValueError("8分前後の原稿は4200字以内に編集してください")
    if "edition" in data:
        edition = data["edition"]
        if not isinstance(edition, dict) or edition.get("kind") not in {"normal", "compact"}:
            raise ValueError("配信形式はnormalまたはcompactです")
        count = edition.get("story_count")
        if type(count) is not int or count != validate_spoken_structure(text)["stories"]:
            raise ValueError("配信本数が実際の本文と一致しません")
        minimum = 3200
        if edition["kind"] == "normal" and (count < 12 or len(text) < minimum):
            raise ValueError(f"通常版には12本以上・{minimum}字以上の確認済み原稿が必要です")
    chunks = [(sentence + "。", i)
              for i, paragraph in enumerate(text.strip().split("\n\n"))
              for sentence in paragraph.split("。") if sentence.strip()]
    if not chunks or any(len(text) > 800 for text, _ in chunks):
        raise ValueError("1文が長すぎます")
    recap_range(data, chunks)
    return chunks


def recap_range(data, chunks):
    """Only an explicitly named, self-contained recap at a story's end may be skipped."""
    recap = data.get("optional_recap")
    if recap is None:
        return None
    if not isinstance(recap, dict):
        raise ValueError("振り返り情報が不正です")
    source = recap.get("source_id")
    if (not isinstance(source, str) or not re.fullmatch(r"test-[0-9]{8}T[0-9]{6}Z", source)
            or source >= data["id"]):
        raise ValueError("振り返りには以前の配信IDが必要です")
    sentences = recap.get("sentences")
    if (not isinstance(sentences, list) or not 1 <= len(sentences) <= 2 or
            not all(isinstance(s, str) and s.endswith("。") and s.count("。") == 1 for s in sentences)
            or not sentences[0].startswith("振り返ると、")):
        raise ValueError("振り返りは「振り返ると、」から始まる1〜2文です")
    matches = []
    for i in range(2, len(chunks) - len(sentences) + 1):
        group = chunks[i][1]
        end = i + len(sentences)
        if (chunks[i-2][1] == chunks[i-1][1] == group and
                all(g == group for _, g in chunks[i:end]) and
                [s.strip() for s, _ in chunks[i:end]] == sentences and
                (end == len(chunks) or chunks[end][1] != group)):
            matches.append((i, end))
    if len(matches) != 1:
        raise ValueError("本文末尾の振り返りと指定文が一意に一致しません")
    return matches[0]


def prepare_new_input(data):
    """Apply current build policy to legacy scheduler JSON without changing prose.

    Historical publication checks do not call this new-build entry point.
    """
    prepared = dict(data)
    prepared.setdefault("listening_policy", LISTENING_POLICY)
    validate(prepared)
    if "hosted_coverage" in prepared:
        if __package__:
            from .daily_guard import coverage_decision
        else:
            from daily_guard import coverage_decision
        evidence = dict(prepared["hosted_coverage"])
        evidence["manuscript_characters"] = len(prepared["manuscript"])
        decision = coverage_decision(**evidence)
        if (not decision.get("write_input") or
                decision.get("edition_kind") != prepared["edition"]["kind"] or
                decision["verified_count"] != prepared["edition"]["story_count"]):
            raise ValueError("ホスト型収集の確認記録と公開原稿が一致しません")
        cited = {source["url"] for source in prepared["sources"]}
        if any(not set(candidate["source_urls"]).issubset(cited)
               for candidate in evidence["candidates"] if candidate["id"] in decision["verified_ids"]):
            raise ValueError("確認した記事の出典が公開入力にありません")
    return prepared


def request(base, path, params=None, body=None, method="GET"):
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    payload = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=payload, method=method,
                                 headers={"Content-Type": "application/json"})
    # These local VOICEVOX endpoints only compute data. Append a chunk once,
    # after its entire response arrives, so a retry cannot duplicate speech.
    delays = (2, 5)
    for attempt in range(len(delays) + 1):
        try:
            with urllib.request.urlopen(req, timeout=180) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code not in (502, 503, 504) or attempt == len(delays):
                raise
        except (ConnectionError, TimeoutError, IncompleteRead, urllib.error.URLError) as exc:
            if isinstance(exc, urllib.error.URLError) and not isinstance(
                    exc.reason, (ConnectionError, TimeoutError)):
                raise
            if attempt == len(delays):
                raise
        time.sleep(delays[attempt])


def check_engine(base):
    if json.loads(request(base, "/version")) != ENGINE_VERSION:
        raise ValueError("VOICEVOXエンジンの版が試聴時と異なります")
    speakers = json.loads(request(base, "/speakers"))
    if not any(s.get("speaker_uuid") == SPEAKER_UUID and
               any(style.get("id") == 11 and style.get("name") == "ノーマル"
                   for style in s.get("styles", [])) for s in speakers):
        raise ValueError("玄野武宏のノーマル音声を確認できません")


def measurements(stderr):
    return json.loads(re.findall(r'\{\s*"input_i".*?\}', stderr, re.S)[-1])


def pause_seconds(chunks, index):
    """Audible boundaries for genre cues, stories, headlines and sentences."""
    if index + 1 >= len(chunks):
        return 0.0
    text, paragraph = chunks[index]
    next_text, next_paragraph = chunks[index + 1]
    if paragraph != next_paragraph:
        if re.fullmatch(GENRE_CUE, next_text.strip()):
            return 0.75
        if re.fullmatch(GENRE_CUE, text.strip()):
            return 0.25
        return 0.55
    # A headline ends with 。 and its body starts on the next single line.
    if next_text.lstrip(" \t").startswith("\n"):
        return 0.20
    # VOICEVOX already supplies a breath between synthesized sentences.
    return 0.0


def synthesize(chunks, base, directory, recap=None):
    check_engine(base)
    start, parts, dimensions = time.monotonic(), [], None
    frame_cursor = 0
    boundaries = []
    for n, (text, paragraph) in enumerate(chunks):
        query = json.loads(request(base, "/audio_query", {"text": text, "speaker": 11}, method="POST"))
        query.update(SETTINGS)
        content = request(base, "/synthesis", {"speaker": 11}, query, "POST")
        with wave.open(io.BytesIO(content), "rb") as wav:
            actual = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
            if dimensions is not None and actual != dimensions:
                raise ValueError("音声形式が途中で変化しました")
            dimensions = actual
            boundaries.append(frame_cursor / actual[2])
            frame_cursor += wav.getnframes()
            parts.append(wav.readframes(wav.getnframes()))
        if n + 1 < len(chunks):
            pause = pause_seconds(chunks, n)
            channels, width, rate = dimensions
            silence = round(rate * pause)
            frame_cursor += silence
            parts.append(b"\0" * silence * channels * width)
        print(f"音声合成 {n + 1}/{len(chunks)}", flush=True)
    channels, width, rate = dimensions
    pcm = b"".join(parts)
    seconds = len(pcm) / (channels * width * rate)
    if not 1 <= seconds <= MAX_AUDIO_SECONDS:
        raise ValueError(f"音声が10分上限を超えています（{seconds:.3f}秒）。原稿の再編集が必要です。")
    raw = directory / "raw.wav"
    with wave.open(str(raw), "wb") as wav:
        wav.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpegがありません")
    command = [ffmpeg, "-hide_banner", "-nostdin"]
    first = subprocess.run(command + ["-i", str(raw), "-af",
        "loudnorm=I=-18:TP=-1.5:LRA=7:print_format=json", "-f", "null", "-"],
        capture_output=True, text=True, check=True)
    m = measurements(first.stderr)
    filter_ = ("loudnorm=I=-18:TP=-1.5:LRA=7:linear=true:"
        f"measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
        f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:"
        f"offset={m['target_offset']}")
    mp3 = directory / "audio.mp3"
    subprocess.run(command + ["-y", "-i", str(raw), "-af", filter_, "-ar", "44100",
        "-ac", "1", "-c:a", "libmp3lame", "-b:a", "128k", "-metadata",
        "artist=" + VOICE, str(mp3)], capture_output=True, check=True)
    check = subprocess.run(command + ["-i", str(mp3), "-af",
        "loudnorm=I=-18:TP=-1.5:LRA=7:print_format=json", "-f", "null", "-"],
        capture_output=True, text=True, check=True)
    levels = measurements(check.stderr)
    if float(levels["input_tp"]) >= 0 or mp3.stat().st_size > 25_000_000:
        raise ValueError("音量またはファイルサイズが想定範囲外です")
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("音声の実時間を確認するffprobeがありません")
    probe = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", str(mp3)],
                           capture_output=True, text=True, check=True)
    seconds = float(probe.stdout.strip())
    if not 1 <= seconds <= MAX_AUDIO_SECONDS:
        raise ValueError(f"完成MP3が10分上限を超えています（{seconds:.3f}秒）。原稿の再編集が必要です。")
    raw.unlink()
    segments = {}
    if recap:
        boundaries.append(frame_cursor / rate)
        segments['recap_seconds'] = [boundaries[i] for i in recap]
    return dict(**segments, duration_seconds=round(seconds, 3),
                synthesis_seconds=round(time.monotonic() - start, 3),
                loudness_lufs=float(levels["input_i"]),
                true_peak_dbtp=float(levels["input_tp"]),
                mp3_bytes=mp3.stat().st_size,
                audio_sha256=hashlib.sha256(mp3.read_bytes()).hexdigest())


def render(data, audio, directory):
    if data.get("listening_policy") == LISTENING_POLICY:
        duration = audio.get("duration_seconds")
        if type(duration) not in (int, float) or not 1 <= duration <= MAX_AUDIO_SECONDS:
            raise ValueError("公開音声は10分以内である必要があります")
    esc = html.escape
    jst = timezone(timedelta(hours=9))
    cutoff = timestamp(data["cutoff_at"]).astimezone(jst).strftime("%Y年%m月%d日 %H:%M")
    completed = datetime.now(timezone.utc).astimezone(jst).strftime("%Y年%m月%d日 %H:%M")
    paragraphs = "\n".join(f"<p>{esc(p)}</p>" for p in data["manuscript"].strip().split("\n\n"))
    sources = "\n".join(f'<li><a href="{esc(s["url"], quote=True)}" rel="noreferrer">'
                         f'{esc(s["title"])}</a></li>' for s in data["sources"])
    duration = round(audio["duration_seconds"])
    audio_version = esc(audio.get("audio_sha256", data["id"]), quote=True)
    text_version = hashlib.sha256(data["manuscript"].encode()).hexdigest()
    freshness_cutoff = json.dumps(data["cutoff_at"])
    edition = data.get("edition")
    edition_notice = (f'本日は本文を確認できた{edition["story_count"]}本の短縮版です。'
                      '一部の主要ニュースは確認できず、収録していません。'
                      if edition and edition["kind"] == "compact" else '毎朝のニュース')
    recap = data.get('optional_recap') or {}
    start, end = audio['recap_seconds'] if recap else (0, 0)
    html_text = f'''<!doctype html>
<html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>NEWS</title>
<style>body{{max-width:760px;margin:40px auto;padding:0 20px;font:18px/1.9 system-ui,sans-serif;color:#202731;background:#faf9f6}}h1{{font-size:2rem}}audio{{width:100%;margin:18px 0}}.meta{{font-size:.9rem;color:#57616d}}.notice{{padding:12px 16px;border-left:4px solid #577b76;background:#edf2ee}}p{{margin:1.5em 0}}a{{color:#275c68}}button{{font:inherit}}summary{{cursor:pointer}}</style>
<h1>NEWS</h1><div class="notice">{esc(edition_notice)}</div>
<p id="freshness" class="notice" role="status" hidden></p>
<p class="meta">ニュース確認の基準：{cutoff}（日本時間）<br>音声作成：{completed}（日本時間）<br>玄野武宏・{SETTINGS['speedScale']}倍 ／ {duration // 60}分{duration % 60:02d}秒</p>
<audio controls preload="metadata" src="audio.mp3?v={audio_version}">音声を再生できません。</audio>
<button type="button" id="listen-toggle" aria-pressed="false" data-edition="{esc(data['id'])}" data-source="{esc(recap.get('source_id', ''))}" data-start="{start}" data-end="{end}">聞き終わった</button>
<span class="meta" id="listen-note">このブラウザに記録します。</span>
<p><a href="audio.mp3?v={audio_version}" download>音声を保存</a> · <a href="script.txt?v={text_version}">原稿を開く</a></p>
<details><summary>原稿を読む</summary>{paragraphs}</details>
<details><summary>出典</summary><ul>{sources}</ul></details>
<p class="meta">合成音声：{VOICE}<br>取得に失敗した回は更新されません。上記の日付を確認してください。</p>
<p class="meta">配信ID：{esc(data['id'])}</p>
<script>
function updateFreshness() {{
  const now = new Date();
  const date = new Intl.DateTimeFormat('sv-SE', {{timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit'}}).format(now);
  const due = new Date(date + 'T07:30:00+09:00');
  const cutoff = new Date({freshness_cutoff});
  const expected = new Date(date + 'T07:00:00+09:00');
  const stale = now >= due && cutoff < expected;
  const status = document.getElementById('freshness');
  status.hidden = !stale;
  status.textContent = stale ? '本日分はまだ更新されていません。表示中の原稿・音声は前回分です。下記の確認日時をご覧ください。' : '';
}}
updateFreshness();
setInterval(updateFreshness, 60000);
</script><script>
const edition = document.getElementById('listen-toggle').dataset.edition;
const toggle = document.getElementById('listen-toggle');
const player = document.querySelector('audio');
const prefix = 'daily-news:heard:';
const source = toggle.dataset.source;
const start = Number(toggle.dataset.start), end = Number(toggle.dataset.end);
function heard(id) {{
  try {{ return localStorage.getItem(prefix + id) === '1'; }}
  catch {{ return false; }}
}}
function showState() {{
  const done = heard(edition);
  toggle.textContent = done ? '聞き終わった ✓（取り消す）' : '聞き終わった';
  toggle.setAttribute('aria-pressed', String(done));
}}
toggle.addEventListener('click', () => {{
  try {{
    if (heard(edition)) localStorage.removeItem(prefix + edition);
    else localStorage.setItem(prefix + edition, '1');
    showState();
  }} catch {{ document.getElementById('listen-note').textContent = 'このブラウザでは記録を保存できません。'; }}
}});
function skipHeardRecap() {{
  if (source && !player.paused && !player.seeking && player.currentTime >= start &&
      player.currentTime < end && heard(source)) player.currentTime = end;
}}
player.addEventListener('timeupdate', skipHeardRecap);
player.addEventListener('playing', skipHeardRecap);
showState();
</script></html>'''
    (directory / "index.html").write_text(html_text)
    (directory / "script.txt").write_text(data["manuscript"])
    manifest = dict(schema_version=1, id=data["id"], cutoff_at=data["cutoff_at"],
                    written_at=data["written_at"], built_at=datetime.now(timezone.utc).isoformat(),
                    voice=VOICE, settings=SETTINGS, sentences=len(validate(data)),
                    manuscript_sha256=hashlib.sha256(data["manuscript"].encode()).hexdigest(),
                    **audio)
    if edition:
        manifest["edition"] = edition
    if data.get("listening_policy"):
        manifest["listening_policy"] = data["listening_policy"]
    (directory / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    (directory / "sources.json").write_text(json.dumps(data["sources"], ensure_ascii=False, indent=2))
    (directory / ".nojekyll").touch()
    return manifest


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--engine", default="http://127.0.0.1:50021")
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    if args.input.stat().st_size > 120_000:
        raise ValueError("リクエストが大きすぎます")
    data = prepare_new_input(json.loads(args.input.read_text()))
    chunks = validate(data)
    if args.validate_only:
        print(f"原稿確認済み：{len(chunks)}文")
        return
    if args.engine not in ("http://127.0.0.1:50021", "http://127.0.0.1:50101"):
        raise ValueError("音声エンジンはループバック接続に限定します")
    args.output.mkdir(parents=True, exist_ok=False)
    audio = synthesize(chunks, args.engine, args.output, recap_range(data, chunks))
    manifest = render(data, audio, args.output)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

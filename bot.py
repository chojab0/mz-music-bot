import asyncio
import hashlib
import importlib.util
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import yt_dlp

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
if not TOKEN or "붙여넣기" in TOKEN:
    raise SystemExit(
        "[오류] .env 파일에 DISCORD_TOKEN 을 넣어 주세요! (개발자 포털 → 봇 → 토큰 초기화)"
    )

CACHE_DIR = os.path.join(tempfile.gettempdir(), "mz_music_bot_cache")
MR_CACHE_DIR = os.path.join(tempfile.gettempdir(), "mz_music_bot_mr")
os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(MR_CACHE_DIR, exist_ok=True)

YTDLP_BASE_OPTIONS = {
    "format": "bestaudio/best/worst",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "no_color": True,
    "source_address": "0.0.0.0",
    "retries": 2,
    "fragment_retries": 2,
}

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def clean_error(exc: Exception) -> str:
    return ANSI_RE.sub("", str(exc)).strip()


MAX_PLAYLIST_ITEMS = 25


def format_duration(seconds: Optional[int]) -> str:
    if seconds is None:
        return "라이브"
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def parse_timestamp(raw: str) -> Optional[int]:
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    m = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2})", raw)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    return hours * 3600 + minutes * 60 + seconds


def truncate(text: str, max_len: int) -> str:
    text = text.strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def safe_remove(path: Optional[str]):
    if not path or path.startswith(("http://", "https://")):
        return
    if os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


def detect_source_name(url: str) -> str:
    low = url.lower()
    if "soundcloud.com" in low:
        return "SoundCloud"
    if "youtube.com" in low or "youtu.be" in low:
        return "YouTube"
    return "링크"


def is_playlist_url(url: str) -> bool:
    low = url.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        return False
    return ("list=" in low and "youtube.com" in low) or "/sets/" in low


@dataclass
class SearchCandidate:
    title: str
    webpage_url: str
    duration: Optional[int]
    uploader: str
    source_name: str
    thumbnail: Optional[str]


@dataclass
class Track:
    title: str
    webpage_url: str
    duration: Optional[int]
    thumbnail: Optional[str]
    requester: str
    uploader: str = ""
    source_name: str = "YouTube"
    local_path: Optional[str] = None
    mr_path: Optional[str] = None
    mr_mode: Optional[str] = None  # "ai" | "yt_mr" | None
    lyrics_synced: Optional[list[tuple[float, str]]] = None
    lyrics_plain: Optional[str] = None
    lyrics_fetched: bool = False
    lyrics_source: str = ""
    lyrics_ko: Optional[list[str]] = None
    lyrics_offset: float = 0.0  # 양수 = 가사를 늦게(뒤로), 음수 = 앞으로



LRC_LINE_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\](.*)")
LRC_META_RE = re.compile(r"^(作词|作曲|编曲|制作人|混音|母带|录音|和声|吉他|贝斯|鼓|键盘|歌词|词|曲|lyricist|composer|arranger|producer)\s*[:：]", re.I)


def parse_lrc(lrc_text: str) -> list[tuple[float, str]]:
    lines: list[tuple[float, str]] = []
    for raw in (lrc_text or "").splitlines():
        m = LRC_LINE_RE.match(raw.strip())
        if not m:
            continue
        mins = int(m.group(1))
        secs = int(m.group(2))
        frac = m.group(3) or "0"
        ms = int(frac.ljust(3, "0")[:3])
        text = m.group(4).strip()
        if text and not LRC_META_RE.match(text):
            lines.append((mins * 60 + secs + ms / 1000.0, text))
    lines.sort(key=lambda x: x[0])
    return lines


def _lyric_pos(track: Optional[Track], pos: float) -> float:
    """싱크 오프셋을 반영한 가사 기준 위치(초)."""
    try:
        off = float(getattr(track, "lyrics_offset", 0.0) or 0.0)
    except Exception:
        off = 0.0
    return float(pos) - off


def get_current_lyric_line(track: Optional[Track], pos: float) -> Optional[str]:
    if not track or not track.lyrics_synced:
        return None
    pos = _lyric_pos(track, pos)
    cur: Optional[str] = None
    for ts, text in track.lyrics_synced:
        if ts <= pos + 0.8:
            cur = text
        else:
            break
    return cur


def get_next_lyric_line(track: Optional[Track], pos: float) -> Optional[str]:
    if not track or not track.lyrics_synced:
        return None
    pos = _lyric_pos(track, pos)
    for ts, text in track.lyrics_synced:
        if ts > pos + 0.8:
            return text
    return None


def get_next_lyric_wait(track: Optional[Track], pos: float, fallback: float = 5.0) -> float:
    if not track or not track.lyrics_synced:
        return fallback
    target_pos = _lyric_pos(track, pos) + 0.8
    for ts, _text in track.lyrics_synced:
        if ts > target_pos + 0.05:
            return max(0.85, min(fallback, ts - target_pos))
    return fallback


def _fetch_lrclib_query(query: str) -> list[dict]:
    import json
    import urllib.parse
    import urllib.request

    q = urllib.parse.urlencode({"q": query})
    req = urllib.request.Request(
        f"https://lrclib.net/api/search?{q}",
        headers={"User-Agent": "mz-music-bot/1.0 (https://github.com/chojab0/mz-music-bot)"},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    return data if isinstance(data, list) else []


def _fetch_netease_lyrics(queries: list[str], target_duration: Optional[int]) -> tuple[Optional[list[tuple[float, str]]], Optional[str]]:
    import json
    import urllib.parse
    import urllib.request

    for q in queries:
        try:
            body = urllib.parse.urlencode({"s": q, "type": "1", "offset": "0", "limit": "5"}).encode("utf-8")
            req = urllib.request.Request(
                "https://music.163.com/api/cloudsearch/pc",
                data=body,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Referer": "https://music.163.com/",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            raw = urllib.request.urlopen(req, timeout=8).read().decode("utf-8", errors="ignore")
            data = json.loads(raw)
            if not isinstance(data, dict):
                continue
            songs = (data.get("result") or {}).get("songs") or []
        except Exception as exc:
            print(f"[NetEase 가사 검색 오류] {q}: {exc}")
            continue

        # Duration match first
        ranked = list(songs)
        if target_duration:
            ranked.sort(key=lambda s: abs((float(s.get("dt") or 0) / 1000.0) - float(target_duration)))
        for s in ranked[:3]:
            sid = s.get("id")
            if not sid:
                continue
            if target_duration:
                s_dur = float(s.get("dt") or 0) / 1000.0
                # 길이가 15초 넘게 다르면 딴 버전(라이브·확장판) → 가사 싱크가 어긏난다
                if s_dur and abs(s_dur - float(target_duration)) > 15:
                    continue
            try:
                lreq = urllib.request.Request(
                    f"https://music.163.com/api/song/lyric?id={sid}&lv=1&kv=1&tv=-1",
                    headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"},
                )
                ldata = json.loads(urllib.request.urlopen(lreq, timeout=8).read().decode("utf-8", errors="ignore"))
                lrc = ((ldata.get("lrc") or {}).get("lyric") or "").strip()
                if not lrc:
                    continue
                synced = parse_lrc(lrc)
                if synced:
                    return synced, "\n".join(text for _ts, text in synced)
            except Exception as exc:
                print(f"[NetEase 가사 로드 오류] {sid}: {exc}")
    return None, None


def _has_hangul(text: str) -> bool:
    return bool(re.search(r"[가-힣]", text or ""))


def _is_truncated_lrc(synced: Optional[list[tuple[float, str]]], target_duration: Optional[int]) -> bool:
    if not synced:
        return True
    if target_duration:
        last_ts = synced[-1][0]
        if target_duration >= 150 and last_ts < target_duration * 0.58:
            return True
        # 재생목록 라이브/확장판처럼 곡보다 훨씬 긴 가사 = 다른 버전
        if target_duration >= 60 and last_ts > target_duration + 25:
            return True
    return False


def _song_tokens(text: str) -> list[str]:
    raw = re.sub(r"[\-\[\]|/\.,!?'\"~·]+", " ", (text or "").lower())
    return [w for w in raw.split() if len(w) >= 2]


def _lyrics_relevance(clean_title: str, item: dict) -> float:
    """lrclib 결과가 재생 중 영상의 곡과 같은 곡인지 (다른 곡 가사/커버 필터)."""
    blob = _norm_title_key(f"{item.get('trackName') or ''} {item.get('artistName') or ''}")
    key = _norm_title_key(clean_title)
    if not key or not blob:
        return 0.0
    if key in blob or blob in key:
        return 6.0
    toks = _song_tokens(clean_title)
    if not toks:
        return 0.0
    hit = sum(1 for w in toks if _norm_title_key(w) and _norm_title_key(w) in blob)
    ratio = hit / len(toks)
    if ratio >= 0.5:
        return 6.0
    if hit == 0:
        return -8.0
    return 0.0


def fetch_lyrics_sync(track: Track) -> tuple[Optional[list[tuple[float, str]]], Optional[str]]:
    clean_title = _clean_search_query(track.title)
    artist = re.sub(r"\s*-\s*Topic$", "", (track.uploader or "")).strip()
    queries = []
    if clean_title:
        queries.append(clean_title)
    if artist and clean_title and artist.lower() not in clean_title.lower():
        queries.append(f"{artist} {clean_title}")
    if " - " in clean_title:
        parts = [p.strip() for p in clean_title.split(" - ", 1) if p.strip()]
        if len(parts) == 2:
            queries.append(f"{parts[1]} {parts[0]}")

    # Korean songs: prefer NetEase first (lrclib has truncated/broken entries like Jannabi 1:48 cutoff)
    if _has_hangul(clean_title) or _has_hangul(artist):
        ne_synced, ne_plain = _fetch_netease_lyrics(queries, track.duration)
        if ne_synced and not _is_truncated_lrc(ne_synced, track.duration):
            track.lyrics_source = "NetEase"
            return ne_synced, ne_plain

    best: Optional[dict] = None
    best_score = -1
    for q in queries:
        try:
            items = _fetch_lrclib_query(q)
        except Exception as exc:
            print(f"[가사 검색 오류] {q}: {exc}")
            continue
        for item in items[:10]:
            synced = item.get("syncedLyrics") or ""
            plain = item.get("plainLyrics") or ""
            if not synced and not plain:
                continue
            score = 0
            if synced:
                parsed = parse_lrc(synced)
                if not _is_truncated_lrc(parsed, track.duration):
                    score += 12
                else:
                    score += 2
            dur = item.get("duration")
            if track.duration and dur:
                diff = abs(float(dur) - float(track.duration))
                # 재생목록 영상은 길이가 제각각이라, 길이 대조가 가사 싱크를 좌우한다
                if diff > 30:
                    continue
                if diff <= 3:
                    score += 12
                elif diff <= 7:
                    score += 6
                elif diff <= 15:
                    score += 0
                else:
                    score -= 8
            score += _lyrics_relevance(clean_title, item)
            if score > best_score:
                best_score = score
                best = item
        if best and best_score >= 18:
            break

    if best:
        synced_list = parse_lrc(best.get("syncedLyrics") or "") or None
        plain_text = (best.get("plainLyrics") or "").strip() or None
        if synced_list and not _is_truncated_lrc(synced_list, track.duration):
            track.lyrics_source = "lrclib.net"
            return synced_list, plain_text

    # Fallback: NetEase Cloud Music
    ne_synced, ne_plain = _fetch_netease_lyrics(queries, track.duration)
    if ne_synced:
        track.lyrics_source = "NetEase"
        return ne_synced, ne_plain

    if best:
        synced_list = parse_lrc(best.get("syncedLyrics") or "") or None
        track.lyrics_source = "lrclib.net"
        return synced_list, (best.get("plainLyrics") or "").strip() or None
    return None, None


async def _run_live_lyrics(
    msg: discord.Message,
    player: "GuildPlayer",
    track: Track,
    gen: int,
):
    if not track.lyrics_synced:
        return
    started = time.monotonic()
    last_idx = -2
    while (time.monotonic() - started) < 300.0:
        await asyncio.sleep(2.0)
        if gen != player.play_gen or player.current is not track:
            break
        vc = player.get_vc()
        if not vc or not vc.is_connected():
            break
        if vc.is_paused():
            continue
        pos = _lyric_pos(track, player.get_position())
        cur_idx = -1
        for i, (ts, _text) in enumerate(track.lyrics_synced):
            if ts <= pos + 0.8:
                cur_idx = i
            else:
                break
        if cur_idx == last_idx:
            continue
        try:
            await msg.edit(embed=build_lyrics_embed(track, pos))
            last_idx = cur_idx
        except discord.HTTPException as exc:
            if exc.status == 429:
                await asyncio.sleep(3.0)
                continue
            break
        except Exception:
            break


def _is_foreign_lyrics(synced: list[tuple[float, str]]) -> bool:
    joined = "".join(t for _ts, t in synced)
    letters = [ch for ch in joined if ch.isalpha()]
    if len(letters) < 10:
        return False
    hangul = sum(1 for ch in letters if "\uac00" <= ch <= "\ud7a3")
    return (hangul / len(letters)) < 0.25


def get_current_lyric_ko(track: Optional[Track], pos: float) -> Optional[str]:
    if not track or not track.lyrics_synced or not track.lyrics_ko:
        return None
    pos = _lyric_pos(track, pos)
    idx = -1
    for i, (ts, _text) in enumerate(track.lyrics_synced):
        if ts <= pos + 0.8:
            idx = i
        else:
            break
    if 0 <= idx < len(track.lyrics_ko):
        return track.lyrics_ko[idx] or None
    return None


_GEMINI_WORKING_MODEL: Optional[str] = None


def _pick_gemini_models(api_key: str) -> list[str]:
    import json
    import urllib.request

    candidates: list[str] = []
    if _GEMINI_WORKING_MODEL:
        candidates.append(_GEMINI_WORKING_MODEL)
    for m in ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash", "gemini-flash-latest", "gemini-1.5-flash-latest"):
        if m not in candidates:
            candidates.append(m)
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
        raw = urllib.request.urlopen(url, timeout=8).read().decode("utf-8", errors="ignore")
        data = json.loads(raw)
        flash_found = []
        other_found = []
        for item in data.get("models") or []:
            methods = item.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = (item.get("name") or "").replace("models/", "")
            if not name:
                continue
            low = name.lower()
            if any(bad in low for bad in ("tts", "image", "audio", "embed", "live", "native", "robotics", "computer-use", "whisper", "veo", "imagen", "gemma")):
                continue
            if "flash" in low:
                flash_found.append(name)
            elif "gemini" in low:
                other_found.append(name)
        for name in flash_found + other_found:
            if name not in candidates:
                candidates.append(name)
    except Exception as exc:
        print(f"[Gemini 모델 목록 조회 생략] {exc}")
    return candidates


def _call_gemini_text(prompt: str, json_mode: bool = False, temperature: float = 0.5) -> Optional[str]:
    global _GEMINI_WORKING_MODEL
    import json
    import urllib.error
    import urllib.request

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    gen_cfg: dict = {"temperature": temperature}
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }).encode("utf-8")

    last_err = None
    for model in _pick_gemini_models(api_key):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            raw = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", errors="ignore")
            data = json.loads(raw)
            text = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
            )
            if text:
                _GEMINI_WORKING_MODEL = model
                return text
        except urllib.error.HTTPError as exc:
            last_err = f"{model}: HTTP {exc.code}"
            if exc.code in (400, 404, 429, 500, 503):
                continue
            print(f"[Gemini 오류] {last_err}")
            return None
        except Exception as exc:
            last_err = f"{model}: {exc}"
            continue
    print(f"[Gemini 오류] {last_err}")
    return None


def translate_lyrics_gemini_sync(track: Track, lines: list[str]) -> Optional[list[str]]:
    import json

    if not lines:
        return None

    numbered = "\n".join(f"{i+1}. {ln}" for i, ln in enumerate(lines))
    prompt = (
        f"노래 '{track.title}'의 가사를 한국어로 자연스럽게 의역해 줘.\n"
        "- 직역·번역기 말투('당신의 사랑이 될 수 없습니다' 같은 딱딱한 표현) 절대 금지!\n"
        "- 실제 한국어 노래 가사/자막처럼 자연스럽고 감성적인 반말 또는 노래 분위기에 맞는 말투로 번역해.\n"
        f"- 반드시 입력 줄 수({len(lines)}개)와 정확히 같은 길이의 JSON 문자열 배열([\"...\", ...])만 출력해. 다른 설명이나 마크다운 코드블록 없이 JSON 배열만 반환해.\n\n"
        f"{numbered}"
    )
    text = _call_gemini_text(prompt, json_mode=True, temperature=0.4)
    if not text:
        return None
    try:
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
        arr = json.loads(text)
        if isinstance(arr, list) and len(arr) == len(lines):
            print(f"[Gemini 번역 성공] model={_GEMINI_WORKING_MODEL} lines={len(lines)}")
            return [str(x).strip() for x in arr]
        print(f"[Gemini 번역 길이 불일치] expected={len(lines)} got={len(arr) if isinstance(arr, list) else type(arr)}")
    except Exception as exc:
        print(f"[Gemini 번역 파싱 오류] {exc}")
    return None


def build_lyrics_embed(track: Track, pos: float) -> discord.Embed:
    pos = _lyric_pos(track, pos)
    title = truncate(track.title, 80)
    if track.lyrics_synced:
        cur_idx = -1
        for i, (ts, _text) in enumerate(track.lyrics_synced):
            if ts <= pos + 0.8:
                cur_idx = i
            else:
                break
        lines = []
        has_ko = bool(track.lyrics_ko and len(track.lyrics_ko) == len(track.lyrics_synced))
        for i, (_ts, text) in enumerate(track.lyrics_synced):
            ko_line = track.lyrics_ko[i] if has_ko and track.lyrics_ko[i] else ""
            if i == cur_idx:
                entry = f"**▶ {text}**"
                if ko_line:
                    entry += f"\n-# ↳ {ko_line}"
            else:
                entry = text
                if ko_line:
                    entry += f"\n-# ↳ {ko_line}"
            lines.append(entry)
        body = "\n".join(lines)
        if len(body) > 3900:
            start = max(0, cur_idx - (6 if has_ko else 12))
            count = 20 if has_ko else 45
            snippet = lines[start : start + count]
            body = "\n".join(snippet)
            if len(body) > 3900:
                body = body[:3890] + "\n…"
        footer = f"{track.lyrics_source or 'lrclib.net'} · 싱크 가사" + (" · Gemini 번역" if has_ko else "")
    elif track.lyrics_plain:
        body = track.lyrics_plain
        if len(body) > 3900:
            body = body[:3890] + "\n…"
        footer = f"{track.lyrics_source or 'lrclib.net'} · 일반 가사"
    else:
        body = "이 곡의 가사를 못 찾았어! 😅"
        footer = "lrclib.net · NetEase"

    embed = discord.Embed(
        title=f"🎤 {title}",
        url=track.webpage_url,
        description=body,
        color=discord.Color.from_rgb(25, 25, 28),
    )
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    embed.set_footer(text=footer)
    return embed


def demucs_available() -> bool:
    return importlib.util.find_spec("demucs") is not None


def is_android_env() -> bool:
    """A7처럼 proot 안 Android(ARM)에서 도는지 — Sing 모드를 다른 곡(MR) 대신 원곡 EQ로 보낸다."""
    if os.name == "nt":
        return False
    try:
        with open("/proc/version", "r", encoding="utf-8", errors="ignore") as f:
            if "android" in f.read().lower():
                return True
    except Exception:
        pass
    try:
        return os.uname().machine.lower().startswith(("armv7", "armv8l", "aarch64"))
    except Exception:
        return False


def get_mr_cache_path(url: str, kind: str = "ai") -> str:
    digest = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()[:16]
    ext = "wav" if kind == "ai" else "m4a"
    return os.path.join(MR_CACHE_DIR, f"{kind}_{digest}.{ext}")


def separate_vocals_demucs_sync(track: Track) -> str:
    if not track.local_path or not os.path.exists(track.local_path):
        raise RuntimeError("원본 오디오 파일이 없어요.")
    out_file = get_mr_cache_path(track.webpage_url, "ai")
    if os.path.exists(out_file) and os.path.getsize(out_file) > 10000:
        return out_file

    use_cuda = False
    try:
        import torch
        use_cuda = bool(torch.cuda.is_available())
    except Exception:
        use_cuda = False

    work_dir = os.path.join(MR_CACHE_DIR, f"job_{uuid.uuid4().hex[:8]}")
    os.makedirs(work_dir, exist_ok=True)
    try:
        cmd = [
            sys.executable, "-m", "demucs",
            "--two-stems=vocals",
            "-n", "htdemucs",
            "-d", "cuda" if use_cuda else "cpu",
            "--shifts", "0",
            "--overlap", "0.1",
            "-o", work_dir,
            track.local_path,
        ]
        dev_label = "GPU(CUDA)" if use_cuda else "CPU"
        print(f"[AI 보컬 분리] {dev_label} 모드 시작: {track.title}")
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "")[-300:]
            raise RuntimeError(f"demucs 실패: {err_tail.strip()}")

        # Find no_vocals.wav inside work_dir
        found = None
        for root, _, files in os.walk(work_dir):
            for f in files:
                if f.lower().startswith("no_vocals."):
                    found = os.path.join(root, f)
                    break
            if found:
                break
        if not found:
            raise RuntimeError("no_vocals 출력 파일을 찾지 못했습니다.")
        shutil.move(found, out_file)
        print(f"[AI 보컬 분리] 완료: {track.title} -> {out_file}")
        return out_file
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def fetch_youtube_mr_sync(track: Track) -> str:
    cached_mr = get_mr_cache_path(track.webpage_url, "yt_mr")
    if os.path.exists(cached_mr) and os.path.getsize(cached_mr) > 10000:
        return cached_mr

    # Clean noisy tags like [가사], (M/V), etc.
    clean_title = re.sub(r"[\[\(（［][^\]\)）］]*(가사|lyrics?|m/v|mv|official|audio|live|라이브|1시간|노래방)[^\]\)）］]*[\]\)）］]", "", track.title, flags=re.I)
    clean_title = re.sub(r"\s+", " ", clean_title).strip() or track.title
    is_cloud = bool(os.getenv("RENDER") or os.getenv("PORT"))
    mr_source = "soundcloud" if is_cloud else "youtube"
    mr_query = f"{clean_title} mr" if is_cloud else f"{clean_title} MR instrumental 반주"
    print(f"[MR 검색] source={mr_source} query={mr_query}")
    candidates = search_tracks_sync(mr_query, limit=6, source=mr_source)
    if not candidates:
        raise RuntimeError(f"{'SoundCloud' if is_cloud else '유튜브'}에서 MR/반주를 찾지 못했어요.")

    # Prefer candidates containing MR / instrumental / 반주 / karaoke / 노래방
    mr_keywords = ("mr", "instrumental", "inst", "반주", "노래방", "karaoke", "off vocal")
    scored = sorted(
        candidates,
        key=lambda c: (
            0 if any(k in c.title.lower() for k in mr_keywords) else 1,
            abs((c.duration or 0) - (track.duration or 0)) if (c.duration and track.duration) else 9999,
        ),
    )
    last_exc = None
    for cand in scored[:3]:
        try:
            mr_track = download_track_sync(cand.webpage_url, track.requester, fallback_query=f"{clean_title} mr")
            if mr_track.local_path and mr_track.local_path.startswith(("http://", "https://")):
                print(f"[MR 검색] 스트림 선택됨: {cand.title}")
                return mr_track.local_path
            shutil.move(mr_track.local_path, cached_mr)
            print(f"[MR 검색] 선택됨: {cand.title}")
            return cached_mr
        except Exception as exc:
            last_exc = exc
            continue
    raise RuntimeError(f"MR 불러오기 실패: {clean_error(last_exc) if last_exc else '알 수 없음'}")


AUDIO_FILTER_LABELS = {
    "off": "기본",
    "bass": "베이스 부스트",
    "nightcore": "나이트코어",
    "slowreverb": "슬로우&리버브",
    "8d": "8D 입체 음향",
}

AUDIO_FILTER_CHAINS = {
    "off": "",
    "bass": "aresample=48000,bass=g=15:f=90:w=0.6,volume=0.8",
    "nightcore": "aresample=48000,asetrate=48000*1.25,aresample=48000,atempo=1.0",
    "slowreverb": "aresample=48000,asetrate=48000*0.84,aresample=48000,aecho=0.8:0.88:60|90:0.45|0.3",
    "8d": "aresample=48000,apulsator=hz=0.125:amount=1:offset_l=0:offset_r=0.5",
}


STATS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stats.json")
REACTIONS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reactions.json")
RESTART_NOTICE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "restart_notice.json")

DEFAULT_REACTIONS = {
    "fail": "❌",
    "success": "",
    "quiz_correct": "🎉",
    "restart": "<a:apple_loading:1586068899147817112>",
    "restart_done": "<a:apple_check:1586068980601196676>",
    "blocked": "🚨",
}

REACTION_LABELS = {
    "fail": "노래 실패 / 에러",
    "success": "노래 재생 시작",
    "quiz_correct": "퀴즈 정답",
    "restart": "재시작 실행",
    "restart_done": "재시작 완료",
    "blocked": "재시작 권한 차단",
}


def _load_reactions() -> dict:
    import json
    if not os.path.exists(REACTIONS_FILE):
        return {}
    try:
        with open(REACTIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_reactions(data: dict) -> None:
    import json
    try:
        tmp = REACTIONS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, REACTIONS_FILE)
    except Exception as exc:
        print(f"[이모지 저장 오류] {exc}")


def get_reaction_emoji(guild_id: int, event_key: str) -> str:
    cfg = _load_reactions().get(str(guild_id), {})
    if event_key in cfg:
        return str(cfg[event_key] or "").strip()
    return DEFAULT_REACTIONS.get(event_key, "")


async def safe_add_reaction(message: Optional[discord.Message], guild_id: int, event_key: str) -> None:
    if not message:
        return
    emoji = get_reaction_emoji(guild_id, event_key)
    if not emoji:
        return
    try:
        await message.add_reaction(emoji)
    except Exception as exc:
        print(f"[반응 추가 실패] event={event_key} emoji={emoji}: {exc}")


def _load_stats() -> dict:
    import json
    if not os.path.exists(STATS_FILE):
        return {}
    try:
        with open(STATS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_stats(data: dict) -> None:
    import json
    try:
        tmp = STATS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATS_FILE)
    except Exception as exc:
        print(f"[차트 저장 오류] {exc}")


def record_track_play(guild_id: int, track: Track) -> None:
    data = _load_stats()
    gk = str(guild_id)
    g = data.setdefault(gk, {"tracks": {}, "djs": {}, "urls": {}})
    title = (track.title or "").strip()
    req = (track.requester or "").strip()
    if title:
        g["tracks"][title] = int(g["tracks"].get(title, 0)) + 1
        if track.webpage_url:
            g["urls"][title] = track.webpage_url
    if req:
        g["djs"][req] = int(g["djs"].get(req, 0)) + 1
    _save_stats(data)


QUIZ_SONG_POOL = [
    ("잔나비 주저하는 연인들을 위해", "주저하는 연인들을 위해", ["주저하는 연인들을 위해", "주저하는연인들을위해", "주저하는 연인"]),
    ("잔나비 초록을거머쥔우리는", "초록을거머쥔우리는", ["초록을거머쥔우리는", "초록을 거머쥔 우리는", "초록을"]),
    ("잔나비 뜨거운 여름밤은 가고 남은 건 볼품없지만", "뜨거운 여름밤은 가고 남은 건 볼품없지만", ["뜨거운 여름밤", "뜨여남볼", "볼품없지만"]),
    ("wave to earth seasons", "seasons", ["seasons", "시즌즈", "시즌스"]),
    ("wave to earth love.", "love.", ["love", "사랑으로", "사랑으로도", "러브"]),
    ("NewJeans Hype Boy", "Hype Boy", ["hype boy", "hypeboy", "하입보이"]),
    ("NewJeans Ditto", "Ditto", ["ditto", "디토"]),
    ("DAY6 예뻤어", "예뻤어", ["예뻤어", "이뻤어", "you were beautiful"]),
    ("DAY6 한 페이지가 될 수 있게", "한 페이지가 될 수 있게", ["한 페이지", "한페이지", "time of our life"]),
    ("아이유 밤편지", "밤편지", ["밤편지", "through the night"]),
    ("아이유 좋은 날", "좋은 날", ["좋은날", "좋은 날", "good day"]),
    ("BTS Dynamite", "Dynamite", ["dynamite", "다이너마이트"]),
    ("BTS 봄날", "봄날", ["봄날", "spring day"]),
    ("Bruno Mars Uptown Funk", "Uptown Funk", ["uptown funk", "업타운펑크", "업타운 펑크"]),
    ("Bruno Mars 24K Magic", "24K Magic", ["24k magic", "24k"]),
    ("AKMU 200%", "200%", ["200%", "200프로", "이백프로"]),
    ("QWER 고민중독", "고민중독", ["고민중독", "tbd"]),
    ("이무진 신호등", "신호등", ["신호등", "traffic light"]),
    ("성시경 희재", "희재", ["희재"]),
    ("윤하 사건의 지평선", "사건의 지평선", ["사건의 지평선", "사건의지평선"]),
]

ACTIVE_QUIZZES: dict[int, dict] = {}


def _norm_quiz(text: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", (text or "").lower())


def make_progress_bar(pos: int, total: Optional[int], length: int = 12) -> str:
    if not total or total <= 0:
        return "🔴 LIVE"
    ratio = max(0.0, min(1.0, pos / total))
    idx = min(length - 1, int(ratio * length))
    return "▬" * idx + "●" + "▬" * (length - idx - 1)


WARM_VOCAL_CUT_FILTER = (
    "asplit=3[lo][mid][hi];"
    "[lo]lowpass=f=130:p=2[l];"
    "[hi]highpass=f=8000:p=2[h];"
    "[mid]highpass=f=130:p=2,lowpass=f=8000:p=2,pan=stereo|c0=0.52*c0-0.51*c1|c1=0.52*c1-0.51*c0[m];"
    "[l][m][h]amix=inputs=3:normalize=0"
)

SING_PROFILES = {
    "eq_soft": (
        "asplit=3[lo][mid][hi];"
        "[lo]lowpass=f=220:p=2[l];"
        "[hi]highpass=f=5000:p=2[h];"
        "[mid]highpass=f=220:p=2,lowpass=f=5000:p=2,pan=stereo|c0=0.60*c0-0.45*c1|c1=0.60*c1-0.45*c0[m];"
        "[l][m][h]amix=inputs=3:normalize=0"
    ),
    "eq_mid": WARM_VOCAL_CUT_FILTER,
    "eq_strong": (
        "asplit=3[lo][mid][hi];"
        "[lo]lowpass=f=95:p=2[l];"
        "[hi]highpass=f=10000:p=2[h];"
        "[mid]highpass=f=95:p=2,lowpass=f=10000:p=2,pan=stereo|c0=0.65*c0-0.65*c1|c1=0.65*c1-0.65*c0[m];"
        "[l][m][h]amix=inputs=3:normalize=0"
    ),
}

SING_PROFILE_LABELS = {
    "eq_soft": "약한 EQ",
    "eq_mid": "보통 EQ",
    "eq_strong": "강한 EQ",
    "mr": "MR 우선",
}


def build_ffmpeg_options(
    seek_seconds: int = 0,
    audio_filter: str = "off",
    vocal_cut: bool = False,
    is_stream: bool = False,
    vocal_cut_filter: Optional[str] = None,
) -> dict:
    before_parts = ["-nostdin", "-threads 2"]
    opts = "-vn -ar 48000 -ac 2"
    if seek_seconds > 0:
        ss = max(0, int(seek_seconds))
        if is_stream:
            # HTTP/HLS 스트림은 input -ss 대신 output -ss가 훨씬 안정적 (즉시 EOF 방지!)
            opts = f"-ss {ss} {opts}"
        else:
            before_parts.append(f"-ss {ss}")
    chain_parts = []
    if vocal_cut:
        chain_parts.append(vocal_cut_filter or WARM_VOCAL_CUT_FILTER)
    extra = AUDIO_FILTER_CHAINS.get(audio_filter, "")
    if extra:
        chain_parts.append(extra)
    if chain_parts:
        # No double quotes needed (no spaces inside chain) - avoids Windows shlex/CreateProcess quirks
        opts += f" -af {','.join(chain_parts)}"
    return {
        "before_options": " ".join(before_parts),
        "options": opts,
    }


def build_search_embed(query: str, source_name: str, candidates: list[SearchCandidate]) -> discord.Embed:
    lines = []
    for idx, c in enumerate(candidates, start=1):
        safe_title = c.title.replace("[", "［").replace("]", "］").replace("*", "")
        short_title = truncate(safe_title, 28)
        lines.append(f"**{idx}.** [{short_title}]({c.webpage_url}) ({format_duration(c.duration)})")
    embed = discord.Embed(
        title=f"`{query}` 검색 결과",
        description=f"{source_name}에서 찾은 {len(candidates)}곡\n\n" + "\n".join(lines),
        color=discord.Color.from_rgb(25, 25, 28),
    )
    return embed


def _pick_audio_candidate(candidates: list):
    """Prefer studio audio (- Topic / Official Audio) over Music Videos so synced lyrics match."""
    if not candidates:
        return None
    best = None
    best_score = -999
    for c in candidates:
        title_l = (c.title or "").lower()
        up_l = (c.uploader or "").lower()
        score = 0
        if up_l.endswith("- topic") or " - topic" in up_l:
            score += 12
        if "official audio" in title_l or "(audio)" in title_l or "[audio]" in title_l:
            score += 7
        elif "audio" in title_l or "음원" in title_l or "가사" in title_l or "lyric" in title_l:
            score += 3
        if re.search(r"\b(m/v|mv|music\s*video|teaser|live|cover|remix|slowed|reverb)\b", title_l) or any(
            k in title_l for k in ("뮤비", "뮤직비디오", "티저", "라이브", "커버", "1시간")
        ):
            score -= 10
        if score > best_score:
            best_score = score
            best = c
    return best


def search_tracks_sync(query: str, limit: int = 10, source: str = "youtube") -> list[SearchCandidate]:
    opts = dict(YTDLP_BASE_OPTIONS)
    opts["extract_flat"] = "in_playlist"
    if source == "soundcloud":
        prefix = f"scsearch{limit}:{query.strip()}"
        source_name = "SoundCloud"
    else:
        prefix = f"ytsearch{limit}:{query.strip()}"
        source_name = "YouTube"

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(prefix, download=False)
        entries = [e for e in (info.get("entries") or []) if e]
        results: list[SearchCandidate] = []
        for e in entries[:limit]:
            url = e.get("url") or e.get("webpage_url")
            if not url:
                continue
            if not url.startswith("http") and source != "soundcloud":
                url = f"https://www.youtube.com/watch?v={url}"
            results.append(
                SearchCandidate(
                    title=e.get("title") or "제목 없음",
                    webpage_url=url,
                    duration=e.get("duration"),
                    uploader=e.get("uploader") or e.get("channel") or "",
                    source_name=source_name,
                    thumbnail=e.get("thumbnail"),
                )
            )
        return results


def fetch_playlist_tracks_sync(url: str, requester: str, limit: int = MAX_PLAYLIST_ITEMS) -> tuple[str, list[Track]]:
    opts = dict(YTDLP_BASE_OPTIONS)
    opts["noplaylist"] = False
    opts["extract_flat"] = "in_playlist"
    opts["playlistend"] = limit
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url.strip(), download=False)
        pl_title = info.get("title") or "재생목록"
        entries = [e for e in (info.get("entries") or []) if e]
        tracks: list[Track] = []
        for e in entries[:limit]:
            entry_url = e.get("url") or e.get("webpage_url")
            if not entry_url:
                continue
            if not entry_url.startswith("http"):
                entry_url = f"https://www.youtube.com/watch?v={entry_url}"
            tracks.append(
                Track(
                    title=e.get("title") or "제목 없음",
                    webpage_url=entry_url,
                    duration=e.get("duration"),
                    thumbnail=e.get("thumbnail"),
                    requester=requester,
                    uploader=e.get("uploader") or e.get("channel") or "",
                    source_name=detect_source_name(entry_url),
                    local_path=None,
                )
            )
        return pl_title, tracks


def _download_single_url_sync(url: str, requester: str) -> Track:
    last_exc: Optional[Exception] = None
    is_cloud = bool(os.getenv("RENDER") or os.getenv("PORT"))
    is_yt_url = "youtube.com" in url.lower() or "youtu.be" in url.lower()
    use_direct_stream = is_cloud and not is_yt_url
    client_attempts = [
        None,
        ["mweb"],
        ["web_safari"],
        ["ios"],
        ["android"],
        ["android_vr"],
        ["tv"],
    ]
    for clients in client_attempts:
        opts = dict(YTDLP_BASE_OPTIONS)
        opts["outtmpl"] = os.path.join(CACHE_DIR, f"{uuid.uuid4().hex}.%(ext)s")
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url.strip(), download=not use_direct_stream)
                if "entries" in info:
                    entries = [e for e in info["entries"] if e]
                    if not entries:
                        raise RuntimeError("검색 결과가 없어요.")
                    info = entries[0]

                if use_direct_stream and info.get("url"):
                    local_path = info["url"]
                else:
                    local_path = None
                    if info.get("requested_downloads"):
                        local_path = info["requested_downloads"][0].get("filepath")
                    if not local_path:
                        local_path = ydl.prepare_filename(info)

                    if not local_path or not os.path.exists(local_path):
                        raise RuntimeError("오디오 파일 다운로드 실패")

                webpage_url = info.get("webpage_url") or url
                return Track(
                    title=info.get("title") or "알 수 없는 곡",
                    local_path=local_path,
                    webpage_url=webpage_url,
                    duration=info.get("duration"),
                    thumbnail=info.get("thumbnail"),
                    requester=requester,
                    uploader=info.get("uploader") or "",
                    source_name=detect_source_name(webpage_url),
                )
        except Exception as exc:
            last_exc = exc
            msg = clean_error(exc).lower()
            is_yt = "youtube.com" in url.lower() or "youtu.be" in url.lower()
            is_bot_block = any(k in msg for k in ("sign in", "not a bot"))
            # 클라우드(Render)에선 첫 시도부터 bot-block 뜨면 5번 재시도 낭비 없이 즉시 SoundCloud 폴백!
            if is_yt and is_bot_block and (os.getenv("RENDER") or os.getenv("PORT")):
                print("[클라우드 고속 폴백] 유튜브 봇 차단 감지 → 재시도 생략하고 즉시 SoundCloud로 이동")
                raise
            retryable = any(k in msg for k in ("403", "forbidden", "requested format", "sign in", "drm", "unavailable"))
            if is_yt and retryable:
                print(f"[재시도] client={clients or 'default'} 실패 ({msg[:60]}) → 다음 클라이언트 시도")
                continue
            raise
    if last_exc:
        raise last_exc
    raise RuntimeError("오디오 다운로드 실패")


class DRMBlockedError(RuntimeError):
    """유튜브 영상이 DRM/제한으로 막혔을 때 — 사용자에게 어떻게 할지 물어보기 위해 올린다."""

    def __init__(self, message: str, query: str, orig_url: str):
        super().__init__(message)
        self.query = query
        self.orig_url = orig_url


def _video_id(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([\w-]{11})", url or "")
    return m.group(1) if m else (url or "").strip()


def _clean_search_query(search_q: str) -> str:
    clean_q = re.split(r"[|｜]", search_q)[0]
    clean_q = re.sub(r"[\(\[\{（［].*?[\)\]\}）］]", " ", clean_q)
    clean_q = re.sub(r"\b\d{6}\b", " ", clean_q)
    clean_q = re.sub(r"(가사|lyrics?|official|audio|m/v|mv|live|라이브|직캠|1시간)", " ", clean_q, flags=re.I)
    return re.sub(r"\s+", " ", clean_q).strip() or search_q


def download_track_sync(
    url: str, requester: str, fallback_query: Optional[str] = None, auto_fallback: bool = True
) -> Track:
    try:
        return _download_single_url_sync(url, requester)
    except Exception as exc:
        is_yt = "youtube.com" in url.lower() or "youtu.be" in url.lower()
        msg = clean_error(exc).lower()
        blocked = any(k in msg for k in ("sign in", "not a bot", "403", "forbidden", "drm", "requested format", "unavailable"))
        if not (is_yt and blocked):
            raise

        # 1) 제목이 없으면 메타데이터만 간단히 조회해 보기 (실패해도 무시)
        search_q = (fallback_query or "").strip()
        if not search_q:
            try:
                with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as ydl:
                    meta = ydl.extract_info(url.strip(), download=False)
                    if meta and meta.get("title"):
                        search_q = meta["title"]
            except Exception:
                pass
        if not search_q:
            raise

        clean_q = _clean_search_query(search_q)

        # 사용자에게 물어보는 경우엔 여기서 멈춘다 (바로 건너뛰지 않음)
        if not auto_fallback:
            raise DRMBlockedError(clean_error(exc), clean_q, url) from exc

        # 0) 로컬(집 IP)에선 같은 노래의 '다른 유튜브 영상'부터 시도 (DRM/제한 곡 회피)
        if not (os.getenv("RENDER") or os.getenv("PORT")):
            orig_id = _video_id(url)
            try:
                alt_cands = search_tracks_sync(clean_q, limit=6, source="youtube")
            except Exception:
                alt_cands = []
            tried_alt = 0
            for cand in alt_cands:
                if tried_alt >= 4:
                    break
                if _video_id(cand.webpage_url) == orig_id:
                    continue
                tried_alt += 1
                try:
                    alt_track = _download_single_url_sync(cand.webpage_url, requester)
                    print(f"[유튜브 대체 영상] 성공: {alt_track.title}")
                    return alt_track
                except Exception as alt_exc:
                    print(f"[유튜브 대체 영상] 실패 ({cand.title}): {clean_error(alt_exc)[:60]}")

        print(f"[SoundCloud 자동 폴백] 유튜브 제한 감지 → '{clean_q}' 검색 중...")
        candidates = search_tracks_sync(clean_q, limit=3, source="soundcloud")
        if not candidates:
            raise exc
        for cand in candidates:
            try:
                track = _download_single_url_sync(cand.webpage_url, requester)
                print(f"[SoundCloud 자동 폴백] 성공: {track.title}")
                return track
            except Exception as sc_exc:
                print(f"[SoundCloud 자동 폴백] 후보 실패 ({cand.title}): {clean_error(sc_exc)[:60]}")
        raise exc


def ensure_track_downloaded_sync(track: Track, auto_fallback: bool = True) -> Track:
    if track.local_path and (
        track.local_path.startswith(("http://", "https://")) or os.path.exists(track.local_path)
    ):
        return track
    dl = download_track_sync(track.webpage_url, track.requester, fallback_query=track.title, auto_fallback=auto_fallback)
    track.local_path = dl.local_path
    track.title = dl.title or track.title
    track.duration = dl.duration or track.duration
    track.thumbnail = dl.thumbnail or track.thumbnail
    track.uploader = dl.uploader or track.uploader
    track.source_name = dl.source_name
    return track


LOOP_LABELS = {
    "off": "끄기",
    "one": "한 곡 반복",
    "all": "전체 반복",
}


class PlayerControlsView(discord.ui.View):
    def __init__(self, player: "GuildPlayer"):
        super().__init__(timeout=None)
        self.player = player
        self._sync_labels()

    def _sync_labels(self):
        vc = self.player.get_vc()
        is_paused = bool(vc and vc.is_paused())
        self.pause_resume_btn.label = "계속" if is_paused else "일시정지"
        self.pause_resume_btn.emoji = "▶️" if is_paused else "⏸️"

        loop_mode = self.player.loop_mode
        if loop_mode == "one":
            self.loop_btn.label = "한 곡"
            self.loop_btn.style = discord.ButtonStyle.success
        elif loop_mode == "all":
            self.loop_btn.label = "전체"
            self.loop_btn.style = discord.ButtonStyle.primary
        else:
            self.loop_btn.label = "반복"
            self.loop_btn.style = discord.ButtonStyle.secondary

        self.sing_btn.style = (
            discord.ButtonStyle.success if self.player.sing_mode else discord.ButtonStyle.secondary
        )
        self.sing_btn.label = "Sing ON" if self.player.sing_mode else "Sing"

        self.autoplay_btn.style = (
            discord.ButtonStyle.primary if self.player.autoplay else discord.ButtonStyle.secondary
        )
        self.autoplay_btn.label = "자동재생 ON" if self.player.autoplay else "자동재생"

    async def _check_same_voice(self, interaction: discord.Interaction) -> bool:
        vc = self.player.get_vc()
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("먼저 음성 채널에 들어가 있어 줘!", ephemeral=True)
            return False
        if vc and vc.channel.id != interaction.user.voice.channel.id:
            await interaction.response.send_message("봇이랑 같은 음성 채널에 있어야 조작할 수 있어!", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="일시정지", emoji="⏸️", style=discord.ButtonStyle.secondary, row=0)
    async def pause_resume_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_same_voice(interaction):
            return
        vc = self.player.get_vc()
        if not vc or not self.player.current:
            await interaction.response.send_message("지금 재생 중인 곡이 없어!", ephemeral=True)
            return
        if vc.is_playing():
            vc.pause()
            self.player.mark_paused()
        elif vc.is_paused():
            vc.resume()
            self.player.mark_resumed()
        self._sync_labels()
        await interaction.response.edit_message(embed=self.player.make_now_playing_embed(), view=self)

    @discord.ui.button(label="스킵", emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
    async def skip_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_same_voice(interaction):
            return
        vc = self.player.get_vc()
        if not vc or not (vc.is_playing() or vc.is_paused()):
            await interaction.response.send_message("넘길 곡이 없어!", ephemeral=True)
            return
        self.player.skip_once = True
        vc.stop()
        await interaction.response.defer()

    @discord.ui.button(label="반복", emoji="🔁", style=discord.ButtonStyle.secondary, row=0)
    async def loop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_same_voice(interaction):
            return
        order = ["off", "one", "all"]
        next_idx = (order.index(self.player.loop_mode) + 1) % len(order)
        self.player.loop_mode = order[next_idx]
        self._sync_labels()
        await interaction.response.edit_message(embed=self.player.make_now_playing_embed(), view=self)

    @discord.ui.button(label="셔플", emoji="🔀", style=discord.ButtonStyle.secondary, row=0)
    async def shuffle_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_same_voice(interaction):
            return
        if len(self.player.queue) < 2:
            await interaction.response.send_message("섞을 곡이 2곡 이상 있어야 해!", ephemeral=True)
            return
        items = list(self.player.queue)
        random.shuffle(items)
        self.player.queue = deque(items)
        await interaction.response.send_message(f"🔀 대기열 {len(items)}곡 섞었어!", ephemeral=True)

    @discord.ui.button(label="정지", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_same_voice(interaction):
            return
        await interaction.response.defer()
        await self.player.stop_and_clear()

    @discord.ui.button(label="-10%", emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def vol_down_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_same_voice(interaction):
            return
        self.player.set_volume(self.player.volume_pct - 10)
        self._sync_labels()
        await interaction.response.edit_message(embed=self.player.make_now_playing_embed(), view=self)

    @discord.ui.button(label="+10%", emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def vol_up_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_same_voice(interaction):
            return
        self.player.set_volume(self.player.volume_pct + 10)
        self._sync_labels()
        await interaction.response.edit_message(embed=self.player.make_now_playing_embed(), view=self)

    @discord.ui.button(label="Sing", emoji="🎤", style=discord.ButtonStyle.secondary, row=1)
    async def sing_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_same_voice(interaction):
            return
        if not self.player.current:
            await interaction.response.send_message("지금 재생 중인 곡이 없어!", ephemeral=True)
            return
        if self.player.sing_mode:
            await interaction.response.defer()
            self.player.sing_mode = False
            await self.player.restart_current_at(self.player.get_position())
            self._sync_labels()
            await interaction.message.edit(embed=self.player.make_now_playing_embed(), view=self)
            return

        await interaction.response.defer()
        async def _clear_status_text(msg: Optional[discord.Message]):
            if msg:
                try:
                    await msg.edit(content=None, embed=self.player.make_now_playing_embed(), view=self)
                except Exception as exc:
                    print(f"[카드 상태 지우기 실패] {exc}")
        try:
            mode_label, seek_pos = await self.player.enable_sing_mode_for_current(interaction)
        except Exception as exc:
            if self.player.now_playing_message:
                try:
                    await self.player.now_playing_message.edit(
                        content=f"Sing 실패: `{clean_error(exc)}`",
                        embed=self.player.make_now_playing_embed(),
                        view=self,
                    )
                except Exception:
                    pass
            return
        self._sync_labels()
        edited = False
        try:
            if self.player.now_playing_message:
                await self.player.now_playing_message.edit(
                    content=f"🎤 Sing ON · **{mode_label}** 적용!",
                    embed=self.player.make_now_playing_embed(),
                    view=self,
                )
                edited = True
        except Exception as exc:
            print(f"[카드 수정 실패] {exc}")
        if not edited and self.player.current:
            channel = interaction.channel
            if channel:
                try:
                    self.player.now_playing_message = await channel.send(
                        content=f"🎤 Sing ON · **{mode_label}** 적용!",
                        embed=self.player.make_now_playing_embed(),
                        view=self,
                    )
                    self.player.start_progress_loop()
                except Exception as exc:
                    print(f"[카드 재전송 실패] {exc}")
        # 2.5초 뒤 메시지 삭제가 아닌 상단 안내 문구만 깔끔하게 비움 (카드는 절대 삭제 안 됨!)
        await asyncio.sleep(2.5)
        if self.player.current and self.player.now_playing_message:
            await _clear_status_text(self.player.now_playing_message)

    @discord.ui.button(label="자동재생", emoji="📻", style=discord.ButtonStyle.secondary, row=1)
    async def autoplay_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_same_voice(interaction):
            return
        self.player.autoplay = not self.player.autoplay
        if self.player.autoplay:
            self.player.trigger_preload()
        self._sync_labels()
        await interaction.response.edit_message(embed=self.player.make_now_playing_embed(), view=self)

    @discord.ui.button(label="대기열", emoji="📜", style=discord.ButtonStyle.secondary, row=2)
    async def queue_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = self.player.make_queue_embed()
        if not embed:
            await interaction.response.send_message("대기열이 비어 있어!", ephemeral=True)
            return
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="가사", emoji="🎵", style=discord.ButtonStyle.secondary, row=2)
    async def lyrics_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        track = self.player.current
        if not track:
            await interaction.response.send_message("지금 재생 중인 곡이 없어!", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        if not track.lyrics_fetched:
            synced, plain = await asyncio.to_thread(fetch_lyrics_sync, track)
            track.lyrics_synced = synced
            track.lyrics_plain = plain
            track.lyrics_fetched = True
        embed = build_lyrics_embed(track, self.player.get_position())
        sent = await interaction.followup.send(embed=embed, ephemeral=True, wait=True)
        asyncio.create_task(_run_live_lyrics(sent, self.player, track, self.player.play_gen))


class GuildPlayer:
    def __init__(self, bot: commands.Bot, guild_id: int):
        self.bot = bot
        self.guild_id = guild_id
        self.queue: deque[Track] = deque()
        self.current: Optional[Track] = None
        self.text_channel_id: Optional[int] = None
        self.now_playing_message: Optional[discord.Message] = None
        self.lock = asyncio.Lock()

        self.volume_pct: int = 50
        self.loop_mode: str = "off"  # off | one | all
        self.sing_mode: bool = False
        self.sing_profile: str = "eq_mid"  # eq_soft | eq_mid | eq_strong | mr
        self.audio_filter: str = "off"  # off | bass | nightcore | slowreverb
        self.autoplay: bool = False
        self.last_played_track: Optional[Track] = None
        self.recent_urls: deque[str] = deque(maxlen=25)
        self.recent_titles: deque[str] = deque(maxlen=25)
        self.preload_task: Optional[asyncio.Task] = None
        self.progress_task: Optional[asyncio.Task] = None
        self.skip_once: bool = False
        self.play_gen: int = 0

        self.play_started_at: float = 0.0
        self.play_offset: float = 0.0
        self.paused_at: Optional[float] = None

    def get_vc(self) -> Optional[discord.VoiceClient]:
        guild = self.bot.get_guild(self.guild_id)
        return guild.voice_client if guild else None

    def get_position(self) -> int:
        if not self.current:
            return 0
        if self.paused_at is not None:
            return int(max(0.0, self.play_offset + (self.paused_at - self.play_started_at)))
        if self.play_started_at <= 0:
            return int(max(0.0, self.play_offset))
        return int(max(0.0, self.play_offset + (time.monotonic() - self.play_started_at)))

    def mark_paused(self):
        if self.paused_at is None:
            self.paused_at = time.monotonic()

    def mark_resumed(self):
        if self.paused_at is not None:
            paused_dur = time.monotonic() - self.paused_at
            self.play_started_at += paused_dur
            self.paused_at = None

    def set_volume(self, pct: int):
        self.volume_pct = max(0, min(200, int(pct)))
        vc = self.get_vc()
        if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = self.volume_pct / 100.0

    def make_now_playing_embed(self) -> discord.Embed:
        track = self.current
        if not track:
            return discord.Embed(title="재생 중인 곡 없음", color=discord.Color.from_rgb(25, 25, 28))
        pos = self.get_position()
        badges = [f"🔊 {self.volume_pct}%", f"🔁 {LOOP_LABELS[self.loop_mode]}"]
        if self.audio_filter != "off":
            badges.append(f"🎧 {AUDIO_FILTER_LABELS[self.audio_filter]}")
        if self.autoplay:
            badges.append("📻 자동재생")
        if self.sing_mode:
            mode_tag = (
                "AI MR" if (track.mr_mode == "ai")
                else ("MR" if track.mr_mode == "yt_mr" else "EQ")
            )
            badges.append(f"🎤 Sing ({mode_tag})")
        if self.queue:
            badges.append(f"대기 {len(self.queue)}곡")

        bar = make_progress_bar(pos, track.duration)
        cur_lyric = get_current_lyric_line(track, pos)
        next_lyric = get_next_lyric_line(track, pos)
        desc = (
            f"{bar}\n"
            f"`{format_duration(pos)} / {format_duration(track.duration)}` · {track.source_name} · 요청 `{track.requester}`\n"
            + " · ".join(badges)
        )
        if cur_lyric:
            desc += f"\n> 🎤 **{truncate(cur_lyric, 80)}**"
            cur_ko = get_current_lyric_ko(track, pos)
            if cur_ko:
                desc += f"\n-# {truncate(cur_ko, 80)}"
            elif next_lyric:
                desc += f"\n-# {truncate(next_lyric, 80)}"
        embed = discord.Embed(
            title=track.title,
            url=track.webpage_url,
            description=desc,
            color=discord.Color.from_rgb(30, 215, 96) if self.sing_mode else discord.Color.from_rgb(25, 25, 28),
        )
        embed.set_author(name="지금 재생 중")
        if track.uploader:
            embed.set_footer(text=track.uploader)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        return embed

    def make_queue_embed(self) -> Optional[discord.Embed]:
        lines = []
        if self.current:
            safe_cur = self.current.title.replace("[", "［").replace("]", "］").replace("*", "")
            lines.append(
                f"**재생 중:** [{truncate(safe_cur, 42)}]({self.current.webpage_url}) (`{format_duration(self.current.duration)}`)"
            )
        if self.queue:
            for idx, t in enumerate(list(self.queue)[:15], start=1):
                safe_t = t.title.replace("[", "［").replace("]", "］").replace("*", "")
                lines.append(
                    f"`{idx}.` [{truncate(safe_t, 42)}]({t.webpage_url}) (`{format_duration(t.duration)}`)"
                )
            if len(self.queue) > 15:
                lines.append(f"...외 {len(self.queue) - 15}곡")
        if not lines:
            return None
        embed = discord.Embed(
            title=f"대기열 · 🔁 {LOOP_LABELS[self.loop_mode]} · 🔊 {self.volume_pct}%",
            description="\n".join(lines),
            color=discord.Color.from_rgb(25, 25, 28),
        )
        return embed

    def _active_audio_path(self, track: Track) -> Optional[str]:
        if self.sing_mode and track.mr_path and track.mr_mode in ("ai", "yt_mr"):
            if track.mr_path.startswith(("http://", "https://")) or os.path.exists(track.mr_path):
                return track.mr_path
        return track.local_path

    def _make_source_sync(self, path: str, seek_seconds: int) -> discord.PCMVolumeTransformer:
        use_eq_cut = bool(self.sing_mode and self.current and self.current.mr_mode == "eq")
        is_stream = path.startswith(("http://", "https://"))
        opts = build_ffmpeg_options(
            seek_seconds=seek_seconds,
            audio_filter=self.audio_filter,
            vocal_cut=use_eq_cut,
            is_stream=is_stream,
            vocal_cut_filter=SING_PROFILES.get(self.sing_profile, WARM_VOCAL_CUT_FILTER),
        )
        if is_stream:
            existing_before = opts.get("before_options", "").strip()
            reconnect = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
            opts["before_options"] = f"{reconnect} {existing_before}".strip()
        print(f"[재생 파이프] filter={self.audio_filter} eq_cut={use_eq_cut} profile={self.sing_profile} seek={seek_seconds}s stream={is_stream} opts={opts['options']}")
        audio = discord.FFmpegPCMAudio(path, **opts)
        return discord.PCMVolumeTransformer(audio, volume=self.volume_pct / 100.0)

    def start_progress_loop(self):
        self.stop_progress_loop()
        self.progress_task = asyncio.create_task(self._progress_loop(self.play_gen))

    def stop_progress_loop(self):
        if self.progress_task and not self.progress_task.done():
            self.progress_task.cancel()
        self.progress_task = None

    async def _fetch_lyrics_bg(self, track: Track, gen: int):
        if track.lyrics_fetched:
            return
        try:
            synced, plain = await asyncio.to_thread(fetch_lyrics_sync, track)
            track.lyrics_synced = synced
            track.lyrics_plain = plain
            track.lyrics_fetched = True
            if gen == self.play_gen and self.now_playing_message and synced:
                await self.now_playing_message.edit(embed=self.make_now_playing_embed())
            if synced and os.getenv("GEMINI_API_KEY", "").strip() and _is_foreign_lyrics(synced):
                raw_lines = [t for _ts, t in synced]
                ko_lines = await asyncio.to_thread(translate_lyrics_gemini_sync, track, raw_lines)
                if ko_lines:
                    track.lyrics_ko = ko_lines
                    if gen == self.play_gen and self.now_playing_message:
                        await self.now_playing_message.edit(embed=self.make_now_playing_embed())
        except Exception as exc:
            print(f"[백그라운드 가사 오류] {exc}")

    async def _progress_loop(self, gen: int):
        try:
            while gen == self.play_gen:
                await asyncio.sleep(1.5)
                if gen != self.play_gen:
                    break
                vc = self.get_vc()
                if not vc or not vc.is_connected() or not self.current or not self.now_playing_message:
                    break
                if vc.is_paused():
                    continue
                try:
                    await self.now_playing_message.edit(embed=self.make_now_playing_embed())
                except discord.HTTPException as exc:
                    if exc.status == 429:
                        await asyncio.sleep(3.0)
                        continue
                    break
                except Exception:
                    break
        except asyncio.CancelledError:
            pass

    def _norm_title_key(self, title: str) -> str:
        s = re.sub(r"[\[\(（［][^\]\)）］]*[\]\)）］]", " ", title or "")
        s = re.sub(r"\b(official|music|video|mv|m/v|audio|lyrics?|가사|live|라이브|hd|4k|ver|version|remix|cover|커버|slowed|reverb|1시간|full)\b", " ", s, flags=re.I)
        s = re.sub(r"[^0-9a-z가-힣]+", "", s.lower())
        return s

    def _is_recent_song(self, title: str, url: str) -> bool:
        if url in self.recent_urls:
            return True
        key = self._norm_title_key(title)
        if not key or len(key) < 2:
            return False
        for old in self.recent_titles:
            if not old:
                continue
            if key == old or (len(key) >= 4 and len(old) >= 4 and (key in old or old in key)):
                return True
        return False

    def cancel_preload(self):
        if self.preload_task and not self.preload_task.done():
            self.preload_task.cancel()
        self.preload_task = None

    def trigger_preload(self):
        if not self.current:
            return
        if self.preload_task and not self.preload_task.done():
            return
        self.preload_task = asyncio.create_task(self._preload_next_bg(self.play_gen))

    async def _preload_next_bg(self, gen: int):
        try:
            # 잠깐 기다려 현재 곡 가사/카드 전송이 먼저 끝나게 함
            await asyncio.sleep(1.5)
            if gen != self.play_gen:
                return
            vc = self.get_vc()
            if not vc or not vc.is_connected():
                return
            if not self.queue and self.autoplay:
                await self._queue_autoplay_track()
            if gen != self.play_gen or not self.queue:
                return
            nxt = self.queue[0]
            if nxt.local_path and os.path.exists(nxt.local_path):
                return
            print(f"[프리로드 시작] {nxt.title}")
            updated = await asyncio.to_thread(ensure_track_downloaded_sync, nxt, True)
            if gen == self.play_gen and self.queue and self.queue[0].webpage_url == nxt.webpage_url:
                self.queue[0] = updated
                print(f"[프리로드 완료] {updated.title}")
            elif updated.local_path and updated is not self.current:
                # 대기열이 바뀌었거나 정지된 경우 임시 파일 정리
                if not any(t.local_path == updated.local_path for t in self.queue):
                    safe_remove(updated.local_path)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[프리로드 생략] {clean_error(exc)}")

    async def _queue_autoplay_track(self) -> bool:
        import json
        seed = self.last_played_track or self.current
        if not seed:
            return False
        artist_hint = seed.uploader.replace("- Topic", "").strip()
        default_source = "soundcloud" if (os.getenv("RENDER") or os.getenv("PORT")) else "youtube"

        # 1) Gemini 키가 있으면 최근 들은 곡 제외하고 분위기 맞는 '진짜 다른 노래' 3곡 추천!
        if os.getenv("GEMINI_API_KEY", "").strip():
            recent_list = list(self.recent_urls)
            avoid_hint = f"(현재 곡: {seed.title})"
            prompt = (
                f"방금 들은 노래는 '{seed.title}' (업로더/아티스트: {artist_hint or '알 수 없음'})야.\n"
                f"이 곡과 분위기가 자연스럽게 이어지는 **완전히 다른 실존 인기곡** 4곡을 추천해 줘. {avoid_hint}\n"
                "- 같은 곡의 라이브/가사/리믹스/커버 버전 절대 금지!\n"
                "- 반드시 '가수 - 곡명' 형식 문자열 JSON 배열([\"...\", ...])만 출력해. 설명/마크다운 금지."
            )
            raw = await asyncio.to_thread(_call_gemini_text, prompt, True, 0.85)
            if raw:
                try:
                    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.S).strip()
                    songs = json.loads(cleaned)
                    if isinstance(songs, list):
                        for song in songs[:4]:
                            song_q = str(song).strip()
                            if not song_q or self._is_recent_song(song_q, ""):
                                continue
                            search_q = f"{song_q} audio" if default_source == "youtube" else song_q
                            cands = await asyncio.to_thread(search_tracks_sync, search_q, 6, default_source)
                            valid_cands = [
                                c for c in cands
                                if not self._is_recent_song(c.title, c.webpage_url)
                                and not (c.duration and (c.duration < 60 or c.duration > 600))
                                and not any(t.webpage_url == c.webpage_url for t in self.queue)
                            ]
                            c = _pick_audio_candidate(valid_cands)
                            if c:
                                self.queue.append(
                                    Track(
                                        title=c.title,
                                        webpage_url=c.webpage_url,
                                        duration=c.duration,
                                        thumbnail=c.thumbnail,
                                        requester="자동재생",
                                        uploader=c.uploader,
                                        source_name="SoundCloud" if default_source == "soundcloud" else "YouTube",
                                    )
                                )
                                print(f"[자동재생·Gemini] 다음 곡 선택(음원 우선): {c.title}")
                                return True
                except Exception as exc:
                    print(f"[자동재생 Gemini 파싱 실패 → 기본 검색 전환] {exc}")

        # 2) 폴백: 곡 제목이 아니라 아티스트/플레이리스트 중심으로 검색해 같은 곡 반복 방지!
        queries = []
        if artist_hint and len(artist_hint) >= 2:
            queries.append(f"{artist_hint} 인기곡")
            queries.append(f"{artist_hint} 대표곡")
        else:
            queries.append("한국 인기 인디 밴드 노래")

        for query in queries:
            try:
                candidates = await asyncio.to_thread(search_tracks_sync, query.strip(), 10, default_source)
            except Exception as exc:
                print(f"[자동재생 검색 실패] {clean_error(exc)}")
                continue

            for c in candidates:
                if self._is_recent_song(c.title, c.webpage_url):
                    continue
                if c.duration and (c.duration < 60 or c.duration > 600):
                    continue
                if any(t.webpage_url == c.webpage_url for t in self.queue):
                    continue
                self.queue.append(
                    Track(
                        title=c.title,
                        webpage_url=c.webpage_url,
                        duration=c.duration,
                        thumbnail=c.thumbnail,
                        requester="자동재생",
                        uploader=c.uploader,
                        source_name="SoundCloud" if default_source == "soundcloud" else "YouTube",
                    )
                )
                print(f"[자동재생] 다음 곡 선택: {c.title}")
                return True
        return False

    async def prepare_mr_for_track(self, track: Track, notify_cb=None) -> str:
        # 1) Reuse cached AI MR first
        ai_cache = get_mr_cache_path(track.webpage_url, "ai")
        if os.path.exists(ai_cache) and os.path.getsize(ai_cache) > 10000:
            track.mr_path = ai_cache
            track.mr_mode = "ai"
            return "AI 보컬 분리 (캐시)"

        # 2) Try demucs AI vocal separation
        if demucs_available():
            if notify_cb:
                await notify_cb("보컬 제거 중...")
            try:
                mr_file = await asyncio.to_thread(separate_vocals_demucs_sync, track)
                track.mr_path = mr_file
                track.mr_mode = "ai"
                return "AI 보컬 분리 (demucs)"
            except Exception as exc:
                print(f"[AI 보컬 분리 실패 → MR 검색 전환] {clean_error(exc)}")
                if notify_cb:
                    await notify_cb("AI 분리에 실패해서 유튜브 MR/반주를 찾는 중이야...")
        else:
            if notify_cb:
                if os.getenv("RENDER") or os.getenv("PORT") or is_android_env():
                    await notify_cb("원곡에서 목소리만 빼는 중(EQ)...")
                else:
                    await notify_cb("`demucs` 미설치라 유튜브 MR/반주를 찾는 중이야... (`install_ai_mr.bat` 실행 시 AI 분리 ON!)")

        # 2.5) 클라우드(Render)·A7(Android proot)에선 사용자가 'mr' 모드를 고른 게 아니면 원곡 그대로 EQ 보컬 컷!
        if (os.getenv("RENDER") or os.getenv("PORT") or is_android_env()) and self.sing_profile != "mr":
            track.mr_path = None
            track.mr_mode = "eq"
            return SING_PROFILE_LABELS.get(self.sing_profile, "실시간 보컬 컷 (EQ)")

        # 3) MR 우선 / PC 폴백: YouTube MR / instrumental search -> if not found, EQ vocal cut!
        try:
            mr_file = await asyncio.to_thread(fetch_youtube_mr_sync, track)
            track.mr_path = mr_file
            track.mr_mode = "yt_mr"
            return "MR/반주"
        except Exception as mr_exc:
            print(f"[MR 검색 실패 → 실시간 보컬 컷 EQ 전환] {clean_error(mr_exc)}")
            track.mr_path = None
            track.mr_mode = "eq"
            return "실시간 보컬 컷 (3밴드 EQ)"

    async def enable_sing_mode_for_current(self, interaction: discord.Interaction) -> tuple[str, int]:
        track = self.current or self.last_played_track
        if not track:
            raise RuntimeError("지금 재생 중인 곡이 없어!")

        async def notify(text: str):
            try:
                await interaction.edit_original_response(content=text)
            except Exception:
                pass

        label = await self.prepare_mr_for_track(track, notify_cb=notify)
        self.sing_mode = True
        vc = self.get_vc()
        # AI 분리 기다리는 사이 원곡이 끝났어도 MR로 새 재생 카드 띄워 다시 재생!
        if self.current is None or not vc or not vc.is_connected() or not self.now_playing_message:
            self.current = track
            seek_pos = 0
            if vc and vc.is_connected():
                await self.restart_current_at(0)
            channel = self.bot.get_channel(self.text_channel_id) if self.text_channel_id else interaction.channel
            if channel:
                old_msg = self.now_playing_message
                try:
                    new_msg = await channel.send(
                        embed=self.make_now_playing_embed(), view=PlayerControlsView(self)
                    )
                    self.now_playing_message = new_msg
                    if old_msg and old_msg.id != new_msg.id:
                        try:
                            print(f"[카드 교체] reason=sing_mode_recreate old={old_msg.id} new={new_msg.id}")
                            await old_msg.delete()
                        except Exception:
                            pass
                    self.start_progress_loop()
                except Exception as exc:
                    print(f"[카드 재전송 실패] {exc}")
            return label, seek_pos

        # AI MR·EQ는 같은 타임스탬프에서 이어 재생 (YouTube MR만 0:00부터)
        seek_pos = self.get_position() if track.mr_mode in ("ai", "eq") else 0
        await self.restart_current_at(seek_pos)
        return label, seek_pos

    def _make_after(self, finished_track: Track, gen: int):
        def after_play(error):
            if error:
                print(f"[재생 오류] {error}")
            # 이전 세대(재시작/정지/씽모드 전환)에서 넘어온 콜백은 완전히 무시
            if gen != self.play_gen:
                return
            fut = asyncio.run_coroutine_threadsafe(
                self._handle_track_end(finished_track, gen), self.bot.loop
            )
            try:
                fut.result()
            except Exception as exc:
                print(f"[다음 곡 오류] {exc}")

        return after_play

    async def _handle_track_end(self, finished_track: Track, gen: int):
        if gen != self.play_gen:
            return
        skipped = self.skip_once
        self.skip_once = False

        if not skipped and self.loop_mode == "one":
            self.queue.appendleft(finished_track)
        elif self.loop_mode == "all":
            self.queue.append(finished_track)
        else:
            safe_remove(finished_track.local_path)
            finished_track.local_path = None

        await self.play_next()

    async def restart_current_at(self, seek_seconds: int):
        vc = self.get_vc()
        if not vc or not vc.is_connected() or not self.current:
            return
        active_path = self._active_audio_path(self.current)
        if not active_path:
            return
        seek_seconds = max(0, int(seek_seconds))
        if self.current.duration:
            seek_seconds = min(seek_seconds, max(0, int(self.current.duration) - 1))

        was_paused = vc.is_paused()
        self.play_gen += 1
        my_gen = self.play_gen
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        for _ in range(10):
            if not (vc.is_playing() or vc.is_paused()):
                break
            await asyncio.sleep(0.05)

        source = await asyncio.to_thread(
            self._make_source_sync, active_path, seek_seconds
        )
        self.play_offset = float(seek_seconds)
        self.play_started_at = time.monotonic()
        self.paused_at = self.play_started_at if was_paused else None
        vc.play(source, after=self._make_after(self.current, my_gen))
        if was_paused:
            vc.pause()
        self.start_progress_loop()

    async def delete_now_playing_message(self, reason: str = "unspecified", force: bool = False):
        vc = self.get_vc()
        # 재생 중에는 명시적 교체(force=True)가 아닌 이상 절대 카드를 지우지 않음
        if not force and vc and vc.is_connected() and (vc.is_playing() or vc.is_paused()):
            print(f"[카드 보호] 재생 중이라 삭제 생략 (reason={reason})")
            return
        msg = self.now_playing_message
        self.now_playing_message = None
        if msg is not None:
            try:
                print(f"[카드 삭제] reason={reason}")
                await msg.delete()
            except Exception:
                pass

    async def set_voice_status(self, text: str = ""):
        try:
            guild = self.bot.get_guild(self.guild_id)
            if not guild:
                return
            vc = guild.voice_client
            ch = vc.channel if vc and vc.channel else None
            if not ch:
                return
            await ch.edit(status=(text[:500] if text else None))
        except Exception as exc:
            print(f"[보이스 상태 오류] {exc}")

    async def stop_and_clear(self):
        self.play_gen += 1
        self.cancel_preload()
        self.stop_progress_loop()
        self.loop_mode = "off"
        while self.queue:
            t = self.queue.popleft()
            safe_remove(t.local_path)
            t.local_path = None
        if self.current:
            safe_remove(self.current.local_path)
            self.current = None
        vc = self.get_vc()
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        await self.delete_now_playing_message(reason="stop_and_clear", force=True)
        await self.set_voice_status("")

    async def play_next(self):
        async with self.lock:
            vc = self.get_vc()
            if not vc or not vc.is_connected():
                if self.current:
                    safe_remove(self.current.local_path)
                self.current = None
                while self.queue:
                    t = self.queue.popleft()
                    safe_remove(t.local_path)
                await self.delete_now_playing_message()
                await self.set_voice_status("")
                return

            if not self.queue:
                if self.autoplay and await self._queue_autoplay_track():
                    pass
                else:
                    self.current = None
                    self.stop_progress_loop()
                    await self.delete_now_playing_message()
                    await self.set_voice_status("")
                    return

            track = self.queue.popleft()
            self.last_played_track = track
            self.recent_urls.append(track.webpage_url)
            tkey = self._norm_title_key(track.title)
            if tkey:
                self.recent_titles.append(tkey)
            self.cancel_preload()
            try:
                track = await asyncio.to_thread(ensure_track_downloaded_sync, track, True)
            except DRMBlockedError as exc:
                print(f"[DRM 제한 → 사용자에게 선택 요청] {track.title}: {exc}")
                channel = self.bot.get_channel(self.text_channel_id) if self.text_channel_id else None
                self.current = None
                if channel:
                    await offer_drm_fallback(channel, self, None, track.title, exc.query, track.webpage_url)
                return
            except Exception as exc:
                print(f"[다운로드 오류] {track.title}: {exc}")
                channel = self.bot.get_channel(self.text_channel_id) if self.text_channel_id else None
                if channel:
                    err_msg = await channel.send(f"`{track.title}` 불러오기 실패: `{exc}`")
                    await safe_add_reaction(err_msg, self.guild_id, "fail")
                self.current = None
                asyncio.create_task(self.play_next())
                return

            self.play_gen += 1
            my_gen = self.play_gen
            self.current = track
            self.play_offset = 0.0
            self.play_started_at = time.monotonic()
            self.paused_at = None

            try:
                if self.sing_mode:
                    try:
                        await self.prepare_mr_for_track(track)
                    except Exception as exc:
                        print(f"[다음 곡 MR 준비 실패 → 원곡 재생] {clean_error(exc)}")
                active_path = self._active_audio_path(track)
                source = await asyncio.to_thread(
                    self._make_source_sync, active_path, 0
                )
                vc.play(source, after=self._make_after(track, my_gen))
            except Exception as exc:
                safe_remove(track.local_path)
                track.local_path = None
                self.current = None
                print(f"[FFmpeg 오류] {exc}")
                channel = self.bot.get_channel(self.text_channel_id) if self.text_channel_id else None
                if channel:
                    err_msg = await channel.send(f"재생 실패: `{exc}`")
                    await safe_add_reaction(err_msg, self.guild_id, "fail")
                return

            print(f"[재생 시작] {track.title}")
            await self.set_voice_status(f"🎵 {track.title}")
            try:
                record_track_play(self.guild_id, track)
            except Exception as exc:
                print(f"[차트 기록 오류] {exc}")
            channel = self.bot.get_channel(self.text_channel_id) if self.text_channel_id else None
            if channel:
                old_msg = self.now_playing_message
                view = PlayerControlsView(self)
                try:
                    new_msg = await channel.send(
                        embed=self.make_now_playing_embed(), view=view
                    )
                    self.now_playing_message = new_msg
                    if old_msg and old_msg.id != new_msg.id:
                        try:
                            print(f"[카드 교체] reason=new_track old={old_msg.id} new={new_msg.id}")
                            await old_msg.delete()
                        except Exception:
                            pass
                    self.start_progress_loop()
                    asyncio.create_task(self._fetch_lyrics_bg(track, my_gen))
                    self.trigger_preload()
                    await safe_add_reaction(new_msg, self.guild_id, "success")
                except Exception as exc:
                    print(f"[카드 전송 실패] {exc}")


intents = discord.Intents.default()
intents.message_content = True


class MusicBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.players: dict[int, GuildPlayer] = {}
        self.leave_tasks: dict[int, asyncio.Task] = {}

    def get_player(self, guild_id: int) -> GuildPlayer:
        if guild_id not in self.players:
            self.players[guild_id] = GuildPlayer(self, guild_id)
        return self.players[guild_id]

    async def setup_hook(self):
        await self.tree.sync()

    async def on_ready(self):
        print(f"로그인 완료: {self.user} (ID: {self.user.id})")
        if not shutil.which("ffmpeg"):
            print("[주의] ffmpeg 가 PATH 에 없습니다. winget install Gyan.FFmpeg 로 설치해 주세요.")
        else:
            print(f"[확인] ffmpeg 경로: {shutil.which('ffmpeg')}")
        if os.path.exists(RESTART_NOTICE_FILE):
            import json
            try:
                with open(RESTART_NOTICE_FILE, "r", encoding="utf-8") as f:
                    info = json.load(f)
                os.remove(RESTART_NOTICE_FILE)
                ch = self.get_channel(int(info.get("channel_id", 0))) or await self.fetch_channel(int(info.get("channel_id", 0)))
                msg = await ch.fetch_message(int(info.get("message_id", 0)))
                gid = int(info.get("guild_id", 0))
                done_emoji = get_reaction_emoji(gid, "restart_done") or "✅"
                await msg.edit(content=f"{done_emoji} **업데이트 및 재시작 완료!**")

                async def _auto_del_restart_msg(target):
                    try:
                        await asyncio.sleep(5)
                        await target.delete()
                    except Exception:
                        pass

                asyncio.create_task(_auto_del_restart_msg(msg))
            except Exception as exc:
                print(f"[재시작 완료 표시 오류] {exc}")
                try:
                    os.remove(RESTART_NOTICE_FILE)
                except Exception:
                    pass

    def _count_humans_in_vc(self, guild: discord.Guild, vc: discord.VoiceClient) -> int:
        channel = guild.get_channel(vc.channel.id) or vc.channel
        # voice_states 는 intents.members 가 꺼져 있어도 게이트웨이에서 실시간으로 정확함
        voice_states = getattr(channel, "voice_states", None)
        if voice_states:
            count = 0
            for uid in voice_states.keys():
                if uid == self.user.id:
                    continue
                m = guild.get_member(uid)
                if m is not None and m.bot:
                    continue
                count += 1
            return count
        return len([m for m in channel.members if not m.bot and m.id != self.user.id])

    async def _auto_leave_after_delay(self, guild: discord.Guild, delay: float = 3.0):
        try:
            print(f"[자동 퇴장 타이머] {guild.name} 채널이 비어서 {int(delay)}초 후 나갑니다.")
            await asyncio.sleep(delay)
            vc = guild.voice_client
            if not vc or not vc.is_connected():
                return
            if self._count_humans_in_vc(guild, vc) > 0:
                print(f"[자동 퇴장 취소] {guild.name} 채널에 사람이 다시 들어왔습니다.")
                return
            player = self.get_player(guild.id)
            await player.stop_and_clear()
            await vc.disconnect()
            print(f"[자동 퇴장] {guild.name} 음성 채널에서 나갔습니다.")
        except asyncio.CancelledError:
            pass
        finally:
            self.leave_tasks.pop(guild.id, None)

    def _find_other_apple_music_bot(self, channel):
        for m in channel.members:
            if m.id == self.user.id or not m.bot:
                continue
            names = [m.name or "", m.display_name or ""]
            if any("apple music" in n.lower() for n in names):
                return m
        return None

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        guild = member.guild
        # 내가 음성 채널에 들어갔을 때 다른 Apple Music 봇이 이미 있으면 알리고 자동 퇴장
        if member.id == self.user.id and after.channel is not None and before.channel != after.channel:
            await asyncio.sleep(0.5)
            vc_now = guild.voice_client
            cur_channel = vc_now.channel if (vc_now and vc_now.channel) else after.channel
            other = self._find_other_apple_music_bot(cur_channel)
            if other:
                print(f"[중복 봇 감지] {guild.name} — 이미 {other.display_name} 있음, 자동 퇴장")
                player = self.get_player(guild.id)
                try:
                    ch = self.get_channel(player.text_channel_id) if player.text_channel_id else None
                    if ch:
                        msg = await ch.send(f"이미 `{other.display_name}` 봇이 음성 채널에 있어서 자동으로 나갈게!")
                        try:
                            await msg.delete(delay=5)
                        except Exception:
                            pass
                except Exception as exc:
                    print(f"[중복 봇 알림 실패] {exc}")
                await asyncio.sleep(1.2)
                await player.stop_and_clear()
                if vc_now and vc_now.is_connected():
                    await vc_now.disconnect()
                return
        # 봇 자체가 연결 끊기거나 추방됐을 때 재생 중 카드 삭제 + 정리
        if member.id == self.user.id and before.channel is not None and after.channel is None:
            task = self.leave_tasks.pop(guild.id, None)
            if task:
                task.cancel()
            player = self.get_player(guild.id)
            await player.stop_and_clear()
            return

        vc = guild.voice_client
        if not vc or not vc.is_connected():
            task = self.leave_tasks.pop(guild.id, None)
            if task:
                task.cancel()
            player = self.get_player(guild.id)
            await player.delete_now_playing_message()
            return

        if self._count_humans_in_vc(guild, vc) > 0:
            task = self.leave_tasks.pop(guild.id, None)
            if task:
                task.cancel()
        elif guild.id not in self.leave_tasks:
            self.leave_tasks[guild.id] = asyncio.create_task(
                self._auto_leave_after_delay(guild, 3.0)
            )


bot = MusicBot()


async def ensure_voice_user(interaction: discord.Interaction) -> Optional[discord.VoiceClient]:
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.followup.send("먼저 음성 채널에 들어가 있어 줘!", ephemeral=True)
        return None
    target_channel = interaction.user.voice.channel
    other = bot._find_other_apple_music_bot(target_channel)
    if other and not (interaction.guild.voice_client and interaction.guild.voice_client.is_connected() and interaction.guild.voice_client.channel.id == target_channel.id):
        await interaction.followup.send(f"이미 `{other.display_name}` 봇이 그 채널에 있어서 안 들어갈게!", ephemeral=True)
        return None
    vc = interaction.guild.voice_client
    if vc and vc.is_connected():
        if vc.channel.id != target_channel.id:
            await vc.move_to(target_channel)
        return vc
    if vc:
        try:
            await vc.disconnect(force=True)
        except Exception:
            pass
    for attempt in range(2):
        try:
            return await target_channel.connect(timeout=15.0, reconnect=True)
        except Exception as exc:
            print(f"[음성 연결 실패 {attempt + 1}/2] {type(exc).__name__}: {exc}")
            stale = interaction.guild.voice_client
            if stale:
                try:
                    await stale.disconnect(force=True)
                except Exception:
                    pass
            if attempt == 0:
                await asyncio.sleep(0.8)
    await interaction.followup.send("음성 채널 연결이 잠깐 끊겼어. 다시 한 번 눌러 줘!", ephemeral=True)
    return None


async def enqueue_and_play(interaction: discord.Interaction, url: str, fallback_query: Optional[str] = None):
    vc = await ensure_voice_user(interaction)
    if not vc:
        return

    player = bot.get_player(interaction.guild_id)
    player.text_channel_id = interaction.channel_id

    if is_playlist_url(url):
        try:
            pl_title, tracks = await asyncio.to_thread(
                fetch_playlist_tracks_sync, url, interaction.user.display_name, MAX_PLAYLIST_ITEMS
            )
        except Exception as exc:
            print(f"[재생목록 오류] {exc}")
            await interaction.followup.send(f"재생목록을 못 불러왔어: `{exc}`", ephemeral=True)
            return
        if not tracks:
            await interaction.followup.send("재생목록이 비어 있어!", ephemeral=True)
            return
        for t in tracks:
            player.queue.append(t)
        embed = discord.Embed(
            title=f"재생목록 추가: {truncate(pl_title, 60)}",
            url=url,
            description=f"`{len(tracks)}곡`을 대기열에 넣었어! (요청 `{interaction.user.display_name}`)",
            color=discord.Color.from_rgb(88, 101, 242),
        )
        await interaction.channel.send(embed=embed)
        if not (vc.is_playing() or vc.is_paused()):
            await player.play_next()
        return

    try:
        track = await asyncio.to_thread(
            download_track_sync, url, interaction.user.display_name, fallback_query, True
        )
    except DRMBlockedError as exc:
        print(f"[DRM 제한 → 사용자에게 선택 요청] {fallback_query or exc.query}: {exc}")
        await offer_drm_fallback(
            interaction.channel,
            player,
            interaction.user.id,
            fallback_query or exc.query,
            exc.query,
            url,
        )
        return
    except Exception as exc:
        err_msg = clean_error(exc)
        print(f"[다운로드 오류] {err_msg}")
        await interaction.followup.send(
            f"이 유튜브 영상은 제한(`403`/포맷/DRM)으로 못 불러왔어! 목록에서 **다른 영상**을 고르거나 **`SoundCloud`**에서 찾아 줘!\n`{truncate(err_msg, 120)}`",
            ephemeral=True,
        )
        return

    player.queue.append(track)

    if vc.is_playing() or vc.is_paused():
        embed = discord.Embed(
            title=track.title,
            url=track.webpage_url,
            description=(
                f"`{format_duration(track.duration)}` · {track.source_name} · 요청 `{track.requester}`"
            ),
            color=discord.Color.from_rgb(88, 101, 242),
        )
        embed.set_author(name="대기열에 추가됨")
        if track.uploader:
            embed.set_footer(text=track.uploader)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        await interaction.channel.send(embed=embed)
    else:
        await player.play_next()


async def delete_ephemeral_safely(interaction: discord.Interaction, delay: float = 0.0):
    if delay > 0:
        await asyncio.sleep(delay)
    try:
        await interaction.delete_original_response()
    except Exception:
        pass


class ResearchModal(discord.ui.Modal, title="노래 검색"):
    query_input = discord.ui.TextInput(
        label="음악의 제목이나 링크를 입력하세요",
        placeholder="잔나비 - 주저하는 연인들을 위해",
        required=True,
        max_length=200,
    )

    def __init__(self, source: str = "youtube"):
        super().__init__()
        self.source = source

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        query = self.query_input.value.strip()
        if query.startswith("http://") or query.startswith("https://"):
            await enqueue_and_play(interaction, query)
            await delete_ephemeral_safely(interaction)
            return

        source_name = "SoundCloud" if self.source == "soundcloud" else "YouTube"
        try:
            candidates = await asyncio.to_thread(search_tracks_sync, query, 10, self.source)
        except Exception as exc:
            await interaction.edit_original_response(content=f"검색 실패: `{exc}`", embed=None, view=None)
            return

        if not candidates:
            await interaction.edit_original_response(content="검색 결과가 없어!", embed=None, view=None)
            return

        embed = build_search_embed(query, source_name, candidates)
        view = TrackSearchView(interaction.user.id, query, self.source, candidates)
        await interaction.edit_original_response(content=None, embed=embed, view=view)


class TrackSelect(discord.ui.Select):
    def __init__(self, candidates: list[SearchCandidate]):
        options = []
        for idx, c in enumerate(candidates):
            desc = f"{format_duration(c.duration)}"
            if c.uploader:
                desc += f" · {truncate(c.uploader, 50)}"
            options.append(
                discord.SelectOption(
                    label=truncate(f"{idx + 1}. {c.title}", 95),
                    description=truncate(desc, 95),
                    value=str(idx),
                )
            )
        super().__init__(
            placeholder="재생할 곡 고르기",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        view: TrackSearchView = self.view
        idx = int(self.values[0])
        chosen = view.candidates[idx]
        view.stop()
        await interaction.response.edit_message(
            content=f"`{chosen.title}` 불러오는 중...",
            embed=None,
            view=None,
        )
        await enqueue_and_play(interaction, chosen.webpage_url, fallback_query=chosen.title)
        await delete_ephemeral_safely(interaction)


class OtherSearchSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="다른 검색어로 YouTube에서 찾기", value="modal_youtube"),
            discord.SelectOption(label="다른 검색어로 SoundCloud에서 찾기", value="modal_soundcloud"),
            discord.SelectOption(label="취소", value="cancel"),
        ]
        super().__init__(
            placeholder="다른 검색어 · 다른 곳에서 찾기",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction):
        choice = self.values[0]
        if choice == "cancel":
            self.view.stop()
            await interaction.response.edit_message(content="취소했어.", embed=None, view=None)
            await delete_ephemeral_safely(interaction, delay=1.0)
        elif choice == "modal_youtube":
            await interaction.response.send_modal(ResearchModal(source="youtube"))
        elif choice == "modal_soundcloud":
            await interaction.response.send_modal(ResearchModal(source="soundcloud"))


async def offer_drm_fallback(
    channel,
    player: "GuildPlayer",
    requester_id: Optional[int],
    title: str,
    query: str,
    orig_url: str,
):
    """DRM/제한 걸린 곡을 바로 건너뛰지 않고, 어떻게 할지 사용자에게 묻는다."""
    orig_id = _video_id(orig_url)

    def _search_yt():
        cands = search_tracks_sync(query, limit=8, source="youtube")
        return [c for c in cands if _video_id(c.webpage_url) != orig_id][:5]

    def _search_sc():
        return search_tracks_sync(query, limit=5, source="soundcloud")

    try:
        yt_cands = await asyncio.to_thread(_search_yt)
    except Exception as exc:
        print(f"[DRM 대체 검색 실패 - youtube] {clean_error(exc)[:80]}")
        yt_cands = []
    try:
        sc_cands = await asyncio.to_thread(_search_sc)
    except Exception as exc:
        print(f"[DRM 대체 검색 실패 - soundcloud] {clean_error(exc)[:80]}")
        sc_cands = []

    embed = discord.Embed(
        title="⛔ DRM 제한 걸린 곡이야",
        description=(
            f"`{truncate(title, 60)}`은(는) DRM/제한 때문에 바로 못 틀었어.\n"
            "아래에서 **다른 영상/다른 곳**을 고르거나 **건너뛰기**를 눌러 줘."
        ),
        color=discord.Color.from_rgb(237, 66, 69),
    )
    view = DRMFallbackView(player, requester_id, title, query, yt_cands, sc_cands)
    await channel.send(embed=embed, view=view)


class DRMTrackSelect(discord.ui.Select):
    def __init__(self, candidates: list[SearchCandidate], placeholder: str):
        self.candidates = candidates
        options = []
        for idx, c in enumerate(candidates):
            desc = format_duration(c.duration)
            if c.uploader:
                desc += f" · {truncate(c.uploader, 50)}"
            options.append(
                discord.SelectOption(
                    label=truncate(f"{idx + 1}. {c.title}", 95),
                    description=truncate(desc, 95),
                    value=str(idx),
                )
            )
        super().__init__(placeholder=placeholder, min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        view: "DRMFallbackView" = self.view
        if view.requester_id is not None and interaction.user.id != view.requester_id:
            await interaction.response.send_message("이 곡을 요청한 사람만 고를 수 있어!", ephemeral=True)
            return
        cand = self.candidates[int(self.values[0])]
        await interaction.response.edit_message(
            content=f"`{truncate(cand.title, 60)}` 불러오는 중...", embed=None, view=None
        )
        view.stop()
        try:
            track = await asyncio.to_thread(
                download_track_sync, cand.webpage_url, interaction.user.display_name, cand.title, False
            )
        except Exception as exc:
            await interaction.followup.send(
                f"`{truncate(cand.title, 60)}`도 못 불러왔어: `{clean_error(exc)[:120]}`", ephemeral=True
            )
            asyncio.create_task(view.player.play_next())
            return
        view.player.queue.appendleft(track)
        vc = view.player.get_vc()
        if not (vc and (vc.is_playing() or vc.is_paused())):
            asyncio.create_task(view.player.play_next())


class DRMSkipButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="건너뛰기", style=discord.ButtonStyle.secondary, emoji="⏭️")

    async def callback(self, interaction: discord.Interaction):
        view: "DRMFallbackView" = self.view
        if view.requester_id is not None and interaction.user.id != view.requester_id:
            await interaction.response.send_message("이 곡을 요청한 사람만 정할 수 있어!", ephemeral=True)
            return
        await interaction.response.edit_message(content="⏭️ 건너뛰었어!", embed=None, view=None)
        view.stop()
        asyncio.create_task(view.player.play_next())


class DRMFallbackView(discord.ui.View):
    def __init__(
        self,
        player: "GuildPlayer",
        requester_id: Optional[int],
        title: str,
        query: str,
        yt_candidates: list[SearchCandidate],
        sc_candidates: list[SearchCandidate],
        timeout: float = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.player = player
        self.requester_id = requester_id
        self.title = title
        self.query = query
        if yt_candidates:
            self.add_item(DRMTrackSelect(yt_candidates, "🔁 다른 유튜브 영상으로 고르기"))
        if sc_candidates:
            self.add_item(DRMTrackSelect(sc_candidates, "☁️ SoundCloud에서 고르기 (원곡이 아닐 수 있음)"))
        self.add_item(DRMSkipButton())


class TrackSearchView(discord.ui.View):
    def __init__(self, requester_id: int, query: str, source: str, candidates: list[SearchCandidate], timeout: float = 120.0):
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.query = query
        self.source = source
        self.candidates = candidates
        self.add_item(TrackSelect(candidates))
        self.add_item(OtherSearchSelect())


@bot.tree.command(name="재생", description="제목 검색, 곡 링크, 재생목록 링크로 노래를 재생해요")
@app_commands.describe(검색어="노래 제목 또는 링크")
async def play(interaction: discord.Interaction, 검색어: str):
    await interaction.response.defer(ephemeral=True)
    if not shutil.which("ffmpeg"):
        await interaction.followup.send("PC에 `ffmpeg`가 안 보여! cmd 열고 `winget install Gyan.FFmpeg` 깔아 줘.", ephemeral=True)
        return

    query = 검색어.strip()
    if query.startswith("http://") or query.startswith("https://"):
        await enqueue_and_play(interaction, query)
        await delete_ephemeral_safely(interaction)
        return

    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.followup.send("먼저 음성 채널에 들어가 있어 줘!", ephemeral=True)
        return

    default_source = "soundcloud" if (os.getenv("RENDER") or os.getenv("PORT")) else "youtube"
    source_name = "SoundCloud" if default_source == "soundcloud" else "YouTube"
    try:
        candidates = await asyncio.to_thread(search_tracks_sync, query, 10, default_source)
    except Exception as exc:
        print(f"[검색 오류] {exc}")
        await interaction.followup.send(f"검색 실패: `{exc}`", ephemeral=True)
        return

    if not candidates:
        await interaction.followup.send("검색 결과가 없어!", ephemeral=True)
        return

    embed = build_search_embed(query, source_name, candidates)
    view = TrackSearchView(interaction.user.id, query, default_source, candidates)
    await interaction.followup.send(embed=embed, view=view, ephemeral=True)


@bot.tree.command(name="볼륨", description="봇 볼륨을 0~200% 사이로 조절해요")
@app_commands.describe(크기="볼륨 퍼센트 (기본 100)")
async def volume_cmd(interaction: discord.Interaction, 크기: app_commands.Range[int, 0, 200]):
    player = bot.get_player(interaction.guild_id)
    player.set_volume(크기)
    await interaction.response.send_message(f"🔊 볼륨 **`{player.volume_pct}%`**로 맞췄어!", ephemeral=True)


@bot.tree.command(name="sing", description="Sing 모드를 켜거나 강도(약/보통/강/MR 우선)를 골라요")
@app_commands.describe(모드="선택 안 하면 현재 모드로 켜기/끄기 토글")
@app_commands.choices(
    모드=[
        app_commands.Choice(name="끄기 (원곡)", value="off"),
        app_commands.Choice(name="약한 EQ (부드럽게)", value="eq_soft"),
        app_commands.Choice(name="보통 EQ (균형·기본)", value="eq_mid"),
        app_commands.Choice(name="강한 EQ (보컬 최대 컷)", value="eq_strong"),
        app_commands.Choice(name="MR 우선 (진짜 반주 → 없으면 EQ)", value="mr"),
    ]
)
async def sing_mode_cmd(interaction: discord.Interaction, 모드: Optional[app_commands.Choice[str]] = None):
    player = bot.get_player(interaction.guild_id)
    if 모드 is not None:
        if 모드.value == "off":
            player.sing_mode = False
            if player.current:
                await interaction.response.defer(ephemeral=True)
                await player.restart_current_at(player.get_position())
                if player.now_playing_message:
                    try:
                        await player.now_playing_message.edit(
                            embed=player.make_now_playing_embed(), view=PlayerControlsView(player)
                        )
                    except Exception:
                        pass
                await interaction.followup.send("🎤 Sing **OFF (원곡 복구!)**", ephemeral=True)
            else:
                await interaction.response.send_message("🎤 Sing **OFF**", ephemeral=True)
            return
        player.sing_profile = 모드.value
        if not player.current:
            player.sing_mode = True
            await interaction.response.send_message(
                f"🎤 Sing 모드 설정: **`{SING_PROFILE_LABELS[모드.value]}`** (다음 곡부터 적용!)", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        # Force re-prepare when switching profile
        player.current.mr_path = None
        player.current.mr_mode = None
        player.sing_mode = False
        try:
            mode_label, _ = await player.enable_sing_mode_for_current(interaction)
        except Exception as exc:
            await interaction.followup.send(f"Sing 실패: `{clean_error(exc)}`", ephemeral=True)
            return
        if player.now_playing_message:
            try:
                await player.now_playing_message.edit(
                    embed=player.make_now_playing_embed(), view=PlayerControlsView(player)
                )
            except Exception:
                pass
        await interaction.edit_original_response(content=f"🎤 Sing ON · **{mode_label}** 적용!")
        await delete_ephemeral_safely(interaction, delay=2.5)
        return

    if not player.current:
        await interaction.response.send_message("지금 재생 중인 곡이 없어!", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    if player.sing_mode:
        player.sing_mode = False
        await player.restart_current_at(player.get_position())
        await interaction.followup.send("🎤 Sing **OFF (원곡 복구!)**", ephemeral=True)
        return
    try:
        mode_label, _ = await player.enable_sing_mode_for_current(interaction)
    except Exception as exc:
        await interaction.followup.send(f"Sing 실패: `{clean_error(exc)}`", ephemeral=True)
        return
    if player.now_playing_message:
        try:
            await player.now_playing_message.edit(
                embed=player.make_now_playing_embed(), view=PlayerControlsView(player)
            )
        except Exception:
            pass
    await interaction.edit_original_response(content=f"🎤 Sing ON · **{mode_label}** 적용!")
    await delete_ephemeral_safely(interaction, delay=2.5)


@bot.tree.command(name="필터", description="오디오 이펙트를 적용해요 (기본 / 베이스 / 나이트코어 / 슬로우&리버브 / 8D)")
@app_commands.describe(효과="적용할 오디오 이펙트")
@app_commands.choices(
    효과=[
        app_commands.Choice(name="기본 (끄기)", value="off"),
        app_commands.Choice(name="베이스 부스트", value="bass"),
        app_commands.Choice(name="나이트코어", value="nightcore"),
        app_commands.Choice(name="슬로우&리버브", value="slowreverb"),
        app_commands.Choice(name="8D 입체 음향", value="8d"),
    ]
)
async def filter_cmd(interaction: discord.Interaction, 효과: app_commands.Choice[str]):
    player = bot.get_player(interaction.guild_id)
    player.audio_filter = 효과.value
    if player.current:
        await interaction.response.defer(ephemeral=True)
        await player.restart_current_at(player.get_position())
        if player.now_playing_message:
            try:
                await player.now_playing_message.edit(
                    embed=player.make_now_playing_embed(), view=PlayerControlsView(player)
                )
            except Exception:
                pass
        await interaction.edit_original_response(content=f"🎧 오디오 필터: **`{AUDIO_FILTER_LABELS[player.audio_filter]}`** 적용!")
        await delete_ephemeral_safely(interaction, delay=2.0)
    else:
        await interaction.response.send_message(f"🎧 오디오 필터: **`{AUDIO_FILTER_LABELS[player.audio_filter]}`** 설정!", ephemeral=True)


@bot.tree.command(name="자동재생", description="대기열이 끝나면 비슷한 곡을 자동으로 이어 재생해요")
async def autoplay_cmd(interaction: discord.Interaction):
    player = bot.get_player(interaction.guild_id)
    player.autoplay = not player.autoplay
    if player.autoplay:
        player.trigger_preload()
    state_txt = "ON (대기열 끝나면 비슷한 곡 이어 틀기!)" if player.autoplay else "OFF"
    if player.now_playing_message:
        try:
            await player.now_playing_message.edit(
                embed=player.make_now_playing_embed(), view=PlayerControlsView(player)
            )
        except Exception:
            pass
    await interaction.response.send_message(f"📻 자동재생 **{state_txt}**", ephemeral=True)


@bot.tree.command(name="반복", description="반복 모드를 바꿔요 (끄기 / 한 곡 / 전체)")
@app_commands.describe(모드="반복 방식 선택")
@app_commands.choices(
    모드=[
        app_commands.Choice(name="끄기", value="off"),
        app_commands.Choice(name="한 곡 반복", value="one"),
        app_commands.Choice(name="전체 반복", value="all"),
    ]
)
async def loop_cmd(interaction: discord.Interaction, 모드: app_commands.Choice[str]):
    player = bot.get_player(interaction.guild_id)
    player.loop_mode = 모드.value
    await interaction.response.send_message(f"🔁 반복 모드: **`{LOOP_LABELS[player.loop_mode]}`**", ephemeral=True)


@bot.tree.command(name="셔플", description="대기열 순서를 랜덤으로 섞어요")
async def shuffle_cmd(interaction: discord.Interaction):
    player = bot.get_player(interaction.guild_id)
    if len(player.queue) < 2:
        await interaction.response.send_message("섞을 곡이 2곡 이상 있어야 해!", ephemeral=True)
        return
    items = list(player.queue)
    random.shuffle(items)
    player.queue = deque(items)
    await interaction.response.send_message(f"🔀 대기열 **`{len(items)}곡`** 섞었어!", ephemeral=True)


@bot.tree.command(name="이동", description="원하는 시간으로 이동해요 (예: 1:30 또는 90)")
@app_commands.describe(시간="이동할 위치 (예: 1:30, 0:45, 90)")
async def seek_cmd(interaction: discord.Interaction, 시간: str):
    player = bot.get_player(interaction.guild_id)
    if not player.current:
        await interaction.response.send_message("지금 재생 중인 곡이 없어!", ephemeral=True)
        return
    sec = parse_timestamp(시간)
    if sec is None:
        await interaction.response.send_message("시간 형식이 이상해! 예: `1:30` 또는 `90`", ephemeral=True)
        return
    if player.current.duration and sec >= player.current.duration:
        await interaction.response.send_message(
            f"곡 길이(`{format_duration(player.current.duration)}`)보다 짧게 입력해 줘!", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True)
    await player.restart_current_at(sec)
    await interaction.followup.send(f"⏩ **`{format_duration(sec)}`**로 이동했어!", ephemeral=True)


@bot.tree.command(name="삭제", description="대기열에서 특정 번호의 곡을 빼요")
@app_commands.describe(번호="대기열 번호 (1부터 시작)")
async def remove_cmd(interaction: discord.Interaction, 번호: app_commands.Range[int, 1, 100]):
    player = bot.get_player(interaction.guild_id)
    items = list(player.queue)
    if 번호 > len(items):
        await interaction.response.send_message(f"대기열에 `{번호}`번 곡이 없어!", ephemeral=True)
        return
    removed = items.pop(번호 - 1)
    safe_remove(removed.local_path)
    player.queue = deque(items)
    await interaction.response.send_message(f"🗑️ `{번호}번` **{removed.title}** 뺐어!", ephemeral=True)


@bot.tree.command(name="스킵", description="현재 재생 중인 곡을 넘겨요")
async def skip(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    player = bot.get_player(interaction.guild_id)
    if not vc or not (vc.is_playing() or vc.is_paused()):
        await interaction.response.send_message("지금 재생 중인 곡이 없어!", ephemeral=True)
        return
    player.skip_once = True
    vc.stop()
    await interaction.response.send_message("⏭️ 다음 곡으로 넘겼어!", ephemeral=True)


@bot.tree.command(name="일시정지", description="재생을 잠시 멈춰요")
async def pause(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    player = bot.get_player(interaction.guild_id)
    if not vc or not vc.is_playing():
        await interaction.response.send_message("지금 멈출 곡이 없어!", ephemeral=True)
        return
    vc.pause()
    player.mark_paused()
    await interaction.response.send_message("⏸️ 일시정지!", ephemeral=True)


@bot.tree.command(name="계속", description="멈춘 곡을 다시 재생해요")
async def resume(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    player = bot.get_player(interaction.guild_id)
    if not vc or not vc.is_paused():
        await interaction.response.send_message("멈춰 있는 곡이 없어!", ephemeral=True)
        return
    vc.resume()
    player.mark_resumed()
    await interaction.response.send_message("▶️ 다시 재생!", ephemeral=True)


@bot.tree.command(name="대기열", description="현재 곡과 대기 중인 곡 목록을 보여줘요")
async def queue_cmd(interaction: discord.Interaction):
    player = bot.get_player(interaction.guild_id)
    embed = player.make_queue_embed()
    if not embed:
        await interaction.response.send_message("대기열이 비어 있어!", ephemeral=True)
        return
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="가사오프셋", description="가사 싱크가 밀릴 때 앞/뒤로 조절해요 (양수 = 가사가 늦게)")
@app_commands.describe(초="조절할 초 (예: 1.5 → 가사 1.5초 늦게, -1.5 → 앞으로, 0 → 초기화)")
async def lyrics_offset_cmd(interaction: discord.Interaction, 초: float):
    player = bot.get_player(interaction.guild_id)
    track = player.current
    if not track:
        await interaction.response.send_message("지금 재생 중인 곡이 없어!", ephemeral=True)
        return
    if not track.lyrics_fetched:
        await interaction.response.defer(ephemeral=True)
        synced, plain = await asyncio.to_thread(fetch_lyrics_sync, track)
        track.lyrics_synced = synced
        track.lyrics_plain = plain
        track.lyrics_fetched = True
    else:
        await interaction.response.defer(ephemeral=True)
    초 = max(-10.0, min(10.0, float(초)))
    track.lyrics_offset = 초
    if player.now_playing_message:
        try:
            await player.now_playing_message.edit(embed=player.make_now_playing_embed())
        except Exception:
            pass
    if 초 == 0:
        msg = "가사 오프셋을 0초로 초기화했어!"
    elif 초 > 0:
        msg = f"가사를 **{초:+.1f}초 늦게** 보여줄게! (맞으면 `/가사오프셋` 또 치면 돼)"
    else:
        msg = f"가사를 **{초:+.1f}초 앞으로** 당길게!"
    await interaction.followup.send(msg, ephemeral=True)


@bot.tree.command(name="가사", description="지금 재생 중인 곡의 가사를 보여줘요 (싱크 지원)")
async def lyrics_cmd(interaction: discord.Interaction):
    player = bot.get_player(interaction.guild_id)
    track = player.current
    if not track:
        await interaction.response.send_message("지금 재생 중인 곡이 없어!", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    if not track.lyrics_fetched:
        synced, plain = await asyncio.to_thread(fetch_lyrics_sync, track)
        track.lyrics_synced = synced
        track.lyrics_plain = plain
        track.lyrics_fetched = True
    embed = build_lyrics_embed(track, player.get_position())
    sent = await interaction.followup.send(embed=embed, ephemeral=True, wait=True)
    asyncio.create_task(_run_live_lyrics(sent, player, track, player.play_gen))


@bot.tree.command(name="차트", description="이 서버에서 많이 들은 노래 TOP 10과 1위 DJ를 보여줘요")
async def chart_cmd(interaction: discord.Interaction):
    data = _load_stats().get(str(interaction.guild_id), {})
    tracks = data.get("tracks") or {}
    djs = data.get("djs") or {}
    urls = data.get("urls") or {}
    if not tracks:
        await interaction.response.send_message("아직 기록된 재생 기록이 없어! 노래 몇 곡 틀고 다시 봐 줘 🎵", ephemeral=True)
        return

    medals = ["🥇", "🥈", "🥉"]
    top_tracks = sorted(tracks.items(), key=lambda x: x[1], reverse=True)[:10]
    t_lines = []
    for idx, (title, cnt) in enumerate(top_tracks, start=1):
        prefix = medals[idx - 1] if idx <= 3 else f"`{idx}.`"
        safe_title = truncate(title.replace("[", "［").replace("]", "］").replace("*", ""), 40)
        url = urls.get(title)
        label = f"[{safe_title}]({url})" if url else safe_title
        t_lines.append(f"{prefix} {label} — **{cnt}회**")

    top_djs = sorted(djs.items(), key=lambda x: x[1], reverse=True)[:5]
    d_lines = []
    for idx, (name, cnt) in enumerate(top_djs, start=1):
        prefix = medals[idx - 1] if idx <= 3 else f"`{idx}.`"
        d_lines.append(f"{prefix} `{name}` — **{cnt}곡 신청**")

    embed = discord.Embed(
        title=f"🏆 {interaction.guild.name} 인기 차트",
        color=discord.Color.from_rgb(255, 200, 60),
    )
    embed.add_field(name="🎵 많이 들은 노래 TOP 10", value="\n".join(t_lines), inline=False)
    if d_lines:
        embed.add_field(name="🎧 이 서버 1위 DJ", value="\n".join(d_lines), inline=False)
    await interaction.response.send_message(embed=embed)


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    quiz = ACTIVE_QUIZZES.get(message.guild.id)
    if not quiz or quiz.get("channel_id") != message.channel.id or quiz.get("answered"):
        return
    guess = _norm_quiz(message.content)
    if len(guess) < 2:
        return
    aliases = quiz.get("aliases") or []
    if any(guess == _norm_quiz(a) or (len(_norm_quiz(a)) >= 2 and _norm_quiz(a) in guess) for a in aliases):
        quiz["answered"] = True
        quiz["winner"] = message.author
        scores = quiz["scores"]
        uid = message.author.id
        scores[uid] = scores.get(uid, 0) + 1
        quiz["answer_event"].set()
        await safe_add_reaction(message, message.guild.id, "quiz_correct")


def _build_quiz_pool(guild_id: int) -> list[tuple[str, str, list[str]]]:
    pool = list(QUIZ_SONG_POOL)
    data = _load_stats().get(str(guild_id), {})
    tracks = data.get("tracks") or {}
    for title in list(tracks.keys())[:15]:
        cleaned = _clean_search_query(title)
        if len(cleaned) >= 2:
            short = re.split(r"[-–—]", cleaned)[-1].strip() or cleaned
            pool.append((cleaned, cleaned, [cleaned, short]))
    return pool


def _format_scoreboard(guild: discord.Guild, scores: dict[int, int]) -> discord.Embed:
    embed = discord.Embed(
        title="🎮 노래 맞추기 최종 점수판",
        color=discord.Color.from_rgb(88, 101, 242),
    )
    if not scores:
        embed.description = "아무도 못 맞췄어… 다음 판엔 꼭 맞춰 봐! 😅"
        return embed
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for idx, (uid, pts) in enumerate(sorted(scores.items(), key=lambda x: x[1], reverse=True), start=1):
        prefix = medals[idx - 1] if idx <= 3 else f"`{idx}.`"
        member = guild.get_member(uid)
        name = member.display_name if member else f"<@{uid}>"
        lines.append(f"{prefix} **{name}** — `{pts}점`")
    embed.description = "\n".join(lines)
    return embed


@bot.tree.command(name="퀴즈", description="전주 5초를 듣고 노래 제목을 맞추는 게임이에요!")
@app_commands.describe(라운드="진행할 문제 수 (기본 5라운드, 최대 10)")
async def quiz_cmd(interaction: discord.Interaction, 라운드: int = 5):
    import random
    if interaction.guild_id in ACTIVE_QUIZZES:
        await interaction.response.send_message("이미 퀴즈가 진행 중이야! 끝내려면 `/퀴즈종료`", ephemeral=True)
        return
    await interaction.response.defer()
    vc = await ensure_voice_user(interaction)
    if not vc:
        return
    rounds = max(1, min(10, 라운드))
    await interaction.followup.send(
        f"🎮 **전주 5초 노래 맞추기 시작!** (총 **{rounds}라운드**)\n채팅창에 **노래 제목**을 제일 먼저 치는 사람이 **+1점**!"
    )

    player = bot.get_player(interaction.guild_id)
    if player.current:
        await player.stop_and_clear()

    pool = _build_quiz_pool(interaction.guild_id)
    random.shuffle(pool)
    selected = pool[:rounds]
    quiz_state = {
        "channel_id": interaction.channel_id,
        "stop": False,
        "answered": True,
        "aliases": [],
        "winner": None,
        "scores": {},
        "answer_event": asyncio.Event(),
    }
    ACTIVE_QUIZZES[interaction.guild_id] = quiz_state
    channel = interaction.channel

    try:
        for r_idx, (query, display_answer, aliases) in enumerate(selected, start=1):
            if quiz_state["stop"]:
                break
            vc = interaction.guild.voice_client
            if not vc or not vc.is_connected():
                break
            try:
                cands = await asyncio.to_thread(search_tracks_sync, query, 3, "youtube")
                if not cands:
                    continue
                dl = await asyncio.to_thread(download_track_sync, cands[0].webpage_url, "Quiz", query, True)
            except Exception as exc:
                print(f"[퀴즈 곡 로드 실패] {query}: {exc}")
                continue

            quiz_state["answered"] = False
            quiz_state["aliases"] = aliases
            quiz_state["winner"] = None
            quiz_state["answer_event"] = asyncio.Event()

            try:
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                audio = discord.FFmpegPCMAudio(dl.local_path, before_options="-nostdin -threads 2", options="-vn -t 5 -ar 48000 -ac 2")
                vc.play(discord.PCMVolumeTransformer(audio, volume=0.7))
            except Exception as exc:
                safe_remove(dl.local_path)
                print(f"[퀴즈 재생 실패] {exc}")
                continue

            await channel.send(f"**[라운드 {r_idx}/{len(selected)}]** 🎵 전주 5초 나갑니다! 제목은? *(20초)*")
            try:
                await asyncio.wait_for(quiz_state["answer_event"].wait(), timeout=20.0)
            except asyncio.TimeoutError:
                pass
            quiz_state["answered"] = True
            if vc.is_playing():
                vc.stop()
            safe_remove(dl.local_path)

            if quiz_state["stop"]:
                break
            winner = quiz_state["winner"]
            if winner:
                await channel.send(f"🎉 {winner.mention} 정답! (**+1점**) — **`{display_answer}`**")
            else:
                await channel.send(f"⏰ 시간 끝! 정답은 **`{display_answer}`**")
            await asyncio.sleep(2.0)

        await channel.send(embed=_format_scoreboard(interaction.guild, quiz_state["scores"]))
    finally:
        ACTIVE_QUIZZES.pop(interaction.guild_id, None)


@bot.tree.command(name="퀴즈종료", description="진행 중인 노래 맞추기 퀴즈를 끝내고 점수판을 보여줘요")
async def quiz_stop_cmd(interaction: discord.Interaction):
    quiz = ACTIVE_QUIZZES.get(interaction.guild_id)
    if not quiz:
        await interaction.response.send_message("지금 진행 중인 퀴즈가 없어!", ephemeral=True)
        return
    quiz["stop"] = True
    quiz["answer_event"].set()
    await interaction.response.send_message("🛑 퀴즈를 종료하고 점수판을 정리할게!", ephemeral=True)


@bot.tree.command(name="번역키", description="(봇 주인 전용) 감성 가사 번역용 무료 Gemini API 키를 비공개로 등록해요")
@app_commands.describe(키="Google AI Studio에서 발급한 무료 Gemini API 키")
async def gemini_key_cmd(interaction: discord.Interaction, 키: str):
    try:
        app_info = await bot.application_info()
        owner_ids = set()
        if app_info.team:
            owner_ids.update(m.id for m in app_info.team.members)
        elif app_info.owner:
            owner_ids.add(app_info.owner.id)
        if not owner_ids or interaction.user.id not in owner_ids:
            await interaction.response.send_message("봇 주인만 설정할 수 있어!", ephemeral=True)
            return
    except Exception:
        await interaction.response.send_message("권한 확인에 실패했어!", ephemeral=True)
        return

    val = (키 or "").strip()
    if not val:
        await interaction.response.send_message("빈 키는 저장할 수 없어!", ephemeral=True)
        return
    os.environ["GEMINI_API_KEY"] = val
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        lines = []
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if not ln.startswith("GEMINI_API_KEY=")]
        lines.append(f"GEMINI_API_KEY={val}")
        with open(env_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        await interaction.response.send_message("✨ Gemini 가사 번역 키 저장 완료! (이제 외국어 곡 틀면 자동으로 감성 한국어 번역 떠!)", ephemeral=True)
    except Exception as exc:
        await interaction.response.send_message(f"메모리엔 적용됐지만 `.env` 저장 실패: `{exc}`", ephemeral=True)


@bot.tree.command(name="재시작", description="(봇 주인 전용) GitHub 최신 버전으로 업데이트하고 재시작해요")
async def restart_cmd(interaction: discord.Interaction):
    try:
        app_info = await bot.application_info()
        owner_ids = set()
        if app_info.team:
            owner_ids.update(m.id for m in app_info.team.members)
        elif app_info.owner:
            owner_ids.add(app_info.owner.id)
        if not owner_ids or interaction.user.id not in owner_ids:
            await interaction.response.send_message(f"🚨 {interaction.user.mention} 님이 `/재시작`을 시도했지만 봇 주인 전용이라 막혔어! 😅")
            try:
                msg = await interaction.original_response()
                await safe_add_reaction(msg, interaction.guild_id, "blocked")
            except Exception:
                pass
            return
    except Exception as exc:
        print(f"[재시작 권한 확인 오류] {exc}")
        await interaction.response.send_message("권한 확인에 실패했어!", ephemeral=True)
        return

    restart_emoji = get_reaction_emoji(interaction.guild_id, "restart") or "🔄"
    await interaction.response.send_message(f"{restart_emoji} **업데이트 및 재시작 중...** 잠시만 기다려 줘! (재생 중 카드는 먼저 정리할게)")
    try:
        msg = await interaction.original_response()
        import json
        with open(RESTART_NOTICE_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "guild_id": interaction.guild_id,
                "channel_id": msg.channel.id,
                "message_id": msg.id,
            }, f)
    except Exception:
        pass
    for player in list(bot.players.values()):
        try:
            await player.stop_and_clear()
        except Exception as exc:
            print(f"[재시작 카드 정리 오류] {exc}")
    for vc in list(bot.voice_clients):
        try:
            await vc.disconnect(force=True)
        except Exception:
            pass
    await asyncio.sleep(0.5)
    script_path = os.path.abspath(__file__)
    print(f"[원격 재시작] 요청자={interaction.user} → 재기동")
    _relaunch_self(script_path)


@bot.tree.command(name="이모지", description="상황별 자동 반응 이모지를 커스텀해요 (서버 커스텀 이모지 가능!)")
@app_commands.describe(이벤트="바꿀 상황 (비우면 현재 설정 보기)", 이모지="넣을 이모지 또는 서버 커스텀 이모지 (끄기 입력 시 해제)")
@app_commands.choices(
    이벤트=[
        app_commands.Choice(name="현재 설정 보기", value="list"),
        app_commands.Choice(name="노래 실패 / 에러", value="fail"),
        app_commands.Choice(name="노래 재생 시작", value="success"),
        app_commands.Choice(name="퀴즈 정답", value="quiz_correct"),
        app_commands.Choice(name="재시작 실행", value="restart"),
        app_commands.Choice(name="재시작 완료", value="restart_done"),
        app_commands.Choice(name="재시작 권한 차단", value="blocked"),
    ]
)
async def emoji_cmd(
    interaction: discord.Interaction,
    이벤트: app_commands.Choice[str],
    이모지: Optional[str] = None,
):
    if 이벤트.value == "list":
        lines = []
        for k, label in REACTION_LABELS.items():
            cur = get_reaction_emoji(interaction.guild_id, k)
            lines.append(f"• **{label}**: {cur if cur else '`꺼짐`'}")
        embed = discord.Embed(
            title="😄 자동 반응 이모지 설정",
            description="\n".join(lines) + "\n\n변경: `/이모지 이벤트 이모지` (`끄기`로 해제)",
            color=discord.Color.from_rgb(88, 101, 242),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message("서버 관리 권한이 있는 사람만 바꿀 수 있어!", ephemeral=True)
        return

    val = (이모지 or "").strip()
    if val.lower() in ("끄기", "off", "none", "해제", ""):
        val = ""

    data = _load_reactions()
    gk = str(interaction.guild_id)
    cfg = data.setdefault(gk, {})
    cfg[이벤트.value] = val
    _save_reactions(data)

    label = REACTION_LABELS[이벤트.value]
    if val:
        await interaction.response.send_message(f"✅ **{label}** 반응 이모지를 {val} 로 바꿨어!", ephemeral=True)
    else:
        await interaction.response.send_message(f"🔕 **{label}** 자동 반응을 껐어!", ephemeral=True)


SLEEP_TIMER_TASKS: dict[int, asyncio.Task] = {}


@bot.tree.command(name="추천", description="분위기나 상황을 적으면 Gemini가 5곡을 선곡해 대기열에 바로 넣어줘요")
@app_commands.describe(분위기="예: 비 오는 새벽 감성, 텐션 터지는 게임 브금")
async def recommend_cmd(interaction: discord.Interaction, 분위기: str):
    import json
    if not os.getenv("GEMINI_API_KEY", "").strip():
        await interaction.response.send_message("먼저 `/번역키`로 무료 Gemini API 키를 등록해 줘!", ephemeral=True)
        return
    await interaction.response.defer()
    vc = await ensure_voice_user(interaction)
    if not vc:
        return

    prompt = (
        f"사용자 요청: '{분위기}'\n"
        "- 만약 위 요청이 특정 가수·밴드 이름이면(예: '잔나비', 'wave to earth') 반드시 **그 가수의 대표 실존 곡 5곡만** 골라 줘 (다른 가수 섞기 금지!).\n"
        "- 만약 분위기·상황이면(예: '비 오는 새벽 감성', '텐션 터지는 게임 브금') 거기에 딱 맞는 실존 인기곡 5곡을 자유롭게(한국어+해외 섞어도 OK) 골라 줘.\n"
        "반드시 '가수 - 곡명' 형식의 문자열 5개 JSON 배열([\"...\", ...])만 출력해. 설명이나 마크다운 금지."
    )
    raw = await asyncio.to_thread(_call_gemini_text, prompt, True, 0.7)
    if not raw:
        await interaction.followup.send("지금 Gemini 응답이 지연돼서 추천을 못 받아 왔어! 잠깐 뒤에 다시 해 줘 😅")
        return
    try:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.S).strip()
        songs = json.loads(cleaned)
        if not isinstance(songs, list):
            raise ValueError("not a list")
        songs = [str(s).strip() for s in songs if str(s).strip()][:5]
    except Exception:
        await interaction.followup.send("추천 목록 파싱에 실패했어! 다시 한 번만 쳐 줘 😅")
        return

    player = bot.get_player(interaction.guild_id)
    player.text_channel_id = interaction.channel_id
    added = []
    source = "soundcloud" if (os.getenv("RENDER") or os.getenv("PORT")) else "youtube"
    for song in songs:
        try:
            search_q = f"{song} audio" if source == "youtube" else song
            cands = await asyncio.to_thread(search_tracks_sync, search_q, 6, source)
            c = _pick_audio_candidate(cands)
            if not c:
                continue
            t = Track(
                title=c.title,
                webpage_url=c.webpage_url,
                requester=interaction.user.display_name,
                duration=c.duration,
                thumbnail=c.thumbnail,
                uploader=c.uploader,
                source_name="SoundCloud" if source == "soundcloud" else "YouTube",
            )
            player.queue.append(t)
            added.append(f"• {c.title}")
        except Exception as exc:
            print(f"[추천 검색 실패] {song}: {exc}")

    if not added:
        await interaction.followup.send("추천곡 검색에 실패했어! 다른 분위기로 다시 해 봐 😅")
        return
    embed = discord.Embed(
        title=f"🎧 AI 선곡 — {truncate(분위기, 40)}",
        description="\n".join(added),
        color=discord.Color.from_rgb(88, 101, 242),
    )
    embed.set_footer(text=f"{len(added)}곡을 대기열에 넣었어!")
    await interaction.followup.send(embed=embed)
    if not player.current and not vc.is_playing() and not vc.is_paused():
        await player.play_next()


@bot.tree.command(name="해설", description="지금 재생 중인 곡의 숨은 의미와 비하인드를 3줄로 알려줘요")
async def explain_cmd(interaction: discord.Interaction):
    if not os.getenv("GEMINI_API_KEY", "").strip():
        await interaction.response.send_message("먼저 `/번역키`로 무료 Gemini API 키를 등록해 줘!", ephemeral=True)
        return
    player = bot.get_player(interaction.guild_id)
    if not player.current:
        await interaction.response.send_message("지금 재생 중인 곡이 없어!", ephemeral=True)
        return
    await interaction.response.defer()
    track = player.current
    prompt = (
        f"노래 '{track.title}' (업로더/아티스트 힌트: {track.uploader or '알 수 없음'})에 대해 "
        "한국어로 핵심만 딱 3줄(발매 배경/분위기, 가사 속 숨은 의미, 흥미로운 비하인드) 요약해 줘. "
        "자연스럽고 친근한 말투로, 확실하지 않은 사실은 단정하지 말고 가사/분위기 중심으로 써 줘."
    )
    text = await asyncio.to_thread(_call_gemini_text, prompt, False, 0.5)
    if not text:
        await interaction.followup.send("지금 Gemini가 바빠서 해설을 못 가져왔어! 잠깐 뒤에 다시 해 줘 😅")
        return
    embed = discord.Embed(
        title=f"🎙 {truncate(track.title, 70)}",
        url=track.webpage_url,
        description=truncate(text, 2000),
        color=discord.Color.from_rgb(138, 92, 246),
    )
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    embed.set_footer(text="Gemini 곡 해설")
    await interaction.followup.send(embed=embed)


@bot.tree.command(name="타이머", description="N분 뒤 볼륨을 서서히 줄이면서 자동으로 나가요 (0 입력 시 취소)")
@app_commands.describe(분="몇 분 뒤에 끌지 (1~180, 0이면 취소)")
async def sleep_timer_cmd(interaction: discord.Interaction, 분: int):
    gid = interaction.guild_id
    old_task = SLEEP_TIMER_TASKS.pop(gid, None)
    if old_task and not old_task.done():
        old_task.cancel()

    if 분 <= 0:
        await interaction.response.send_message("🌙 수면 타이머를 취소했어!", ephemeral=True)
        return
    mins = max(1, min(180, 분))
    await interaction.response.send_message(f"🌙 **{mins}분 뒤** 볼륨을 10초 동안 서서히 줄이고 자동으로 나갈게! 잘 자 ✨")

    channel = interaction.channel

    async def _run_timer():
        try:
            total_s = mins * 60
            fade_s = min(10, total_s)
            await asyncio.sleep(max(0, total_s - fade_s))
            player = bot.get_player(gid)
            vc = player.get_vc()
            if vc and vc.is_connected() and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
                orig_vol = vc.source.volume
                steps = fade_s * 2
                for step in range(1, steps + 1):
                    await asyncio.sleep(0.5)
                    if not vc.is_connected() or not vc.source:
                        break
                    if isinstance(vc.source, discord.PCMVolumeTransformer):
                        vc.source.volume = max(0.0, orig_vol * (1.0 - step / steps))
            await player.stop_and_clear()
            vc = player.get_vc()
            if vc and vc.is_connected():
                await vc.disconnect()
            if channel:
                await channel.send("🌙 수면 타이머 종료 — 음악을 끄고 나갔어! 좋은 밤 보내 ✨")
        except asyncio.CancelledError:
            pass
        finally:
            SLEEP_TIMER_TASKS.pop(gid, None)

    SLEEP_TIMER_TASKS[gid] = asyncio.create_task(_run_timer())


@bot.tree.command(name="정지", description="재생을 멈추고 대기열을 비워요")
async def stop(interaction: discord.Interaction):
    player = bot.get_player(interaction.guild_id)
    await player.stop_and_clear()
    await interaction.response.send_message("⏹️ 정지하고 대기열 비웠어!", ephemeral=True)


@bot.tree.command(name="나가기", description="음성 채널에서 나가요")
async def leave(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    player = bot.get_player(interaction.guild_id)
    await player.stop_and_clear()
    if vc and vc.is_connected():
        await vc.disconnect()
        await interaction.response.send_message("👋 음성 채널에서 나갔어!", ephemeral=True)
    else:
        await interaction.response.send_message("이미 밖에 있어!", ephemeral=True)


def _start_cloud_health_server():
    port_str = os.getenv("PORT", "").strip()
    if not port_str:
        return
    try:
        port = int(port_str)
    except ValueError:
        return
    import http.server
    import threading

    class _HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format, *args):
            return

    def _serve():
        try:
            server = http.server.HTTPServer(("0.0.0.0", port), _HealthHandler)
            print(f"[클라우드 헬스체크] 포트 {port} 대기 중")
            server.serve_forever()
        except Exception as exc:
            print(f"[클라우드 헬스체크 오류] {exc}")

    t = threading.Thread(target=_serve, daemon=True)
    t.start()


def _relaunch_self(script_path: str) -> None:
    import subprocess
    if os.name == "nt":
        # Windows os.execv breaks when paths contain spaces — Popen + exit is rock-solid
        subprocess.Popen([sys.executable, script_path] + sys.argv[1:], cwd=os.path.dirname(script_path))
        os._exit(0)
    else:
        os.execv(sys.executable, [sys.executable, script_path] + sys.argv[1:])


def auto_update_self() -> None:
    """A7·PC에서 봇을 켤 때 GitHub의 최신 bot.py를 스스로 받아 교체한다.
    받은 파일이 지금 것과 다르면 새 코드로 바로 재시작. 실패해도 그냥 켌다."""
    if os.getenv("AUTO_UPDATE", "1") == "0":
        return
    if os.getenv("RENDER") or os.getenv("PORT"):
        return
    import base64
    import json
    import urllib.request

    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/chojab0/mz-music-bot/contents/bot.py?ref=main",
            headers={"User-Agent": "a7-update"},
        )
        d = json.loads(urllib.request.urlopen(req, timeout=20).read())
        new_bytes = base64.b64decode(d["content"])
        path = os.path.abspath(__file__)
        with open(path, "rb") as f:
            cur_bytes = f.read()
        if new_bytes == cur_bytes:
            print("[자동 업데이트] 이미 최신 버전이야.")
            return
        tmp = path + ".new"
        with open(tmp, "wb") as f:
            f.write(new_bytes)
        os.replace(tmp, path)
        print(f"[자동 업데이트] 새 버전 받았어 ({len(new_bytes)} bytes) → 재시작")
        _relaunch_self(path)
    except Exception as exc:
        print(f"[자동 업데이트] 건너뜀: {exc}")


if __name__ == "__main__":
    auto_update_self()
    _start_cloud_health_server()
    bot.run(TOKEN)

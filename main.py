from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yt_dlp
from dotenv import load_dotenv
from pyrogram import Client, filters as pyro_filters
from pyrogram.enums import ChatMemberStatus, ChatType
from pyrogram.errors import (
    ChannelPrivate,
    ChatAdminRequired,
    FloodWait,
    InviteHashExpired,
    UserAlreadyParticipant,
    UserNotParticipant,
)
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from pytgcalls import PyTgCalls, filters as call_filters, idle
from pytgcalls.exceptions import (
    NoActiveGroupCall,
    NoAudioSourceFound,
    NoVideoSourceFound,
    NotInCallError,
)
from pytgcalls.types import (
    AudioQuality,
    ChatUpdate,
    GroupCallConfig,
    MediaStream,
    StreamEnded,
    VideoQuality,
)

load_dotenv()

logger = logging.getLogger("tg_music_bot")

PlayMode = Literal["audio", "video"]
CommandKind = Literal[
    "play",
    "pause",
    "resume",
    "skip",
    "stop",
    "queue",
    "now",
    "mute",
    "unmute",
    "volume",
    "help",
]

# =====================================================================
# 1. الإعدادات (Config)
# =====================================================================


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _parse_int_set(value: str | None) -> set[int]:
    if not value:
        return set()
    result: set[int] = set()
    for part in value.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            result.add(int(part))
        except ValueError as exc:
            raise ValueError(f"قيمة غير صالحة في ALLOWED_CHATS: {part!r}") from exc
    return result


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    session_string: str
    bot_token: str | None = None
    default_play_mode: str = "video"  # "video" أو "audio"
    video_quality: str = "SD_480p"  # SD_360p | SD_480p | HD_720p | FHD_1080p
    audio_quality: str = "HIGH"  # LOW | MEDIUM | HIGH | STUDIO
    auto_start_call: bool = True
    auto_leave_empty_queue: bool = True
    max_duration_seconds: int = 7200  # ساعتين (0 = بلا حد)
    max_queue_size: int = 50
    allowed_chats: set[int] = field(default_factory=set)
    admin_only_controls: bool = False
    ytdlp_cookies_file: str | None = None
    download_dir: Path = Path("downloads")
    log_level: str = "INFO"

    @property
    def is_dual_mode(self) -> bool:
        return bool(self.bot_token)

    def validate(self) -> None:
        if self.api_id <= 0:
            raise ValueError("يجب ضبط API_ID برقم صحيح من https://my.telegram.org")
        if not self.api_hash:
            raise ValueError("يجب ضبط API_HASH من https://my.telegram.org")
        if not self.session_string:
            raise ValueError("يجب ضبط SESSION_STRING لحساب المساعد")
        if self.default_play_mode not in {"audio", "video"}:
            raise ValueError("DEFAULT_PLAY_MODE يجب أن يكون audio أو video")
        if self.video_quality not in {"SD_360p", "SD_480p", "HD_720p", "FHD_1080p"}:
            raise ValueError(
                "VIDEO_QUALITY يجب أن يكون أحد: SD_360p, SD_480p, HD_720p, FHD_1080p"
            )
        if self.audio_quality not in {"LOW", "MEDIUM", "HIGH", "STUDIO"}:
            raise ValueError(
                "AUDIO_QUALITY يجب أن يكون أحد: LOW, MEDIUM, HIGH, STUDIO"
            )
        if self.ytdlp_cookies_file and not Path(self.ytdlp_cookies_file).exists():
            raise ValueError(f"ملف الكوكيز غير موجود: {self.ytdlp_cookies_file}")


def load_config() -> Config:
    raw_api_id = os.getenv("API_ID", "").strip()
    if not raw_api_id:
        raise ValueError("API_ID مفقود في ملف .env")
    try:
        api_id = int(raw_api_id)
    except ValueError as exc:
        raise ValueError("API_ID يجب أن يكون رقمًا صحيحًا") from exc

    cfg = Config(
        api_id=api_id,
        api_hash=os.getenv("API_HASH", "").strip(),
        session_string=os.getenv("SESSION_STRING", "").strip(),
        bot_token=os.getenv("BOT_TOKEN", "").strip() or None,
        default_play_mode=os.getenv("DEFAULT_PLAY_MODE", "video").strip().lower(),
        video_quality=os.getenv("VIDEO_QUALITY", "SD_480p").strip(),
        audio_quality=os.getenv("AUDIO_QUALITY", "HIGH").strip().upper(),
        auto_start_call=_parse_bool(os.getenv("AUTO_START_CALL"), default=True),
        auto_leave_empty_queue=_parse_bool(
            os.getenv("AUTO_LEAVE_EMPTY_QUEUE"), default=True
        ),
        max_duration_seconds=int(os.getenv("MAX_DURATION_SECONDS", "7200").strip()),
        max_queue_size=int(os.getenv("MAX_QUEUE_SIZE", "50").strip()),
        allowed_chats=_parse_int_set(os.getenv("ALLOWED_CHATS")),
        admin_only_controls=_parse_bool(
            os.getenv("ADMIN_ONLY_CONTROLS"), default=False
        ),
        ytdlp_cookies_file=os.getenv("YTDLP_COOKIES_FILE", "").strip() or None,
        download_dir=Path(os.getenv("DOWNLOAD_DIR", "downloads").strip() or "downloads"),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
    )
    cfg.validate()
    cfg.download_dir.mkdir(parents=True, exist_ok=True)
    return cfg


# =====================================================================
# 2. قارئ الأوامر العربية (Commands)
# =====================================================================

_DIACRITICS_RE = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u0640]")
_WHITESPACE_RE = re.compile(r"\s+")
_BOT_MENTION_RE = re.compile(r"^(/[a-zA-Z]+)@[a-zA-Z0-9_]+")

_PLAY_VIDEO_PREFIXES = (
    "تشغيل فيديو",
    "تشغيل كليب",
    "شغل فيديو",
    "شغل كليب",
    "فيديو",
    "فديو",
    "كليب",
    "/vplay",
    "/video",
)
_PLAY_AUDIO_PREFIXES = (
    "تشغيل صوت",
    "تشغيل اغنيه",
    "تشغيل موسيقى",
    "تشغيل موسيقي",
    "شغل صوت",
    "شغل اغنيه",
    "صوت",
    "اغنيه",
    "/aplay",
    "/audio",
)
_PLAY_DEFAULT_PREFIXES = ("تشغيل", "شغل", "/play")

_EXACT_COMMANDS: dict[str, CommandKind] = {
    "ايقاف مؤقت": "pause",
    "وقف مؤقت": "pause",
    "مؤقت": "pause",
    "توقف": "pause",
    "وقف": "pause",
    "/pause": "pause",
    "استئناف": "resume",
    "استكمال": "resume",
    "كمل": "resume",
    "تابع": "resume",
    "/resume": "resume",
    "تخطي": "skip",
    "التالي": "skip",
    "الجاي": "skip",
    "اللي بعده": "skip",
    "سكيب": "skip",
    "/skip": "skip",
    "/next": "skip",
    "ايقاف": "stop",
    "انهاء": "stop",
    "خروج": "stop",
    "اطلع": "stop",
    "اقفل": "stop",
    "بس": "stop",
    "/stop": "stop",
    "/end": "stop",
    "/leave": "stop",
    "القائمه": "queue",
    "قائمه": "queue",
    "الطابور": "queue",
    "الدور": "queue",
    "/queue": "queue",
    "/q": "queue",
    "الحالي": "now",
    "الشغال": "now",
    "شغال ايه": "now",
    "/now": "now",
    "/np": "now",
    "كتم": "mute",
    "اسكت": "mute",
    "/mute": "mute",
    "فك الكتم": "unmute",
    "الغاء الكتم": "unmute",
    "تكلم": "unmute",
    "/unmute": "unmute",
    "اوامر": "help",
    "الاوامر": "help",
    "مساعده": "help",
    "المساعده": "help",
    "الميوزك": "help",
    "/help": "help",
    "/start": "help",
}

_VOLUME_PREFIXES = ("مستوى الصوت", "الصوت", "صوته", "/vol", "/volume")


@dataclass(frozen=True)
class ParsedCommand:
    kind: CommandKind
    query: str = ""
    mode: PlayMode | None = None
    volume: int | None = None


def normalize_arabic(text: str) -> str:
    value = _DIACRITICS_RE.sub("", text.strip())
    value = (
        value.replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ٱ", "ا")
        .replace("ة", "ه")
        .replace("ى", "ي")
    )
    return _WHITESPACE_RE.sub(" ", value)


def _match_prefix(normalized_text: str, prefixes: tuple[str, ...]) -> tuple[bool, str]:
    lower = normalized_text.lower()
    for prefix in prefixes:
        p_norm = normalize_arabic(prefix).lower()
        if lower == p_norm:
            return True, ""
        if lower.startswith(p_norm + " "):
            return True, p_norm
    return False, ""


def _extract_after_prefix(raw_text: str, prefix_word_count: int) -> str:
    parts = raw_text.strip().split(maxsplit=prefix_word_count)
    if len(parts) <= prefix_word_count:
        return ""
    return parts[prefix_word_count].strip()


def parse_command(
    text: str | None,
    default_play_mode: PlayMode = "video",
) -> ParsedCommand | None:
    if not text:
        return None
    raw = text.strip()
    if not raw:
        return None

    raw = _BOT_MENTION_RE.sub(r"\1", raw)
    norm = normalize_arabic(raw)
    norm_lower = norm.lower()

    if norm_lower in _EXACT_COMMANDS:
        return ParsedCommand(kind=_EXACT_COMMANDS[norm_lower])

    matched, prefix = _match_prefix(norm, _VOLUME_PREFIXES)
    if matched and prefix:
        arg = _extract_after_prefix(raw, len(prefix.split()))
        if arg:
            clean_num = arg.rstrip("%").strip()
            if clean_num.isdigit():
                level = max(1, min(200, int(clean_num)))
                return ParsedCommand(kind="volume", volume=level)

    for prefixes, mode in (
        (_PLAY_VIDEO_PREFIXES, "video"),
        (_PLAY_AUDIO_PREFIXES, "audio"),
        (_PLAY_DEFAULT_PREFIXES, default_play_mode),
    ):
        matched, prefix = _match_prefix(norm, prefixes)
        if matched:
            p_len = len(prefix.split()) if prefix else len(norm.split())
            query = _extract_after_prefix(raw, p_len) if prefix else ""
            return ParsedCommand(kind="play", query=query, mode=mode)

    return None


# =====================================================================
# 3. إدارة الطابور والحالة لكل جروب (Queue Manager)
# =====================================================================


@dataclass
class Track:
    title: str
    mode: PlayMode
    requester_name: str
    requester_id: int
    source_url: str
    media_url: str
    audio_url: str | None = None
    duration: int | None = None
    thumbnail: str | None = None
    channel: str | None = None
    is_live: bool = False
    is_local_file: bool = False
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def duration_text(self) -> str:
        if self.is_live:
            return "بث مباشر"
        if not self.duration or self.duration <= 0:
            return "غير معروف"
        total = int(self.duration)
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    @property
    def mode_label(self) -> str:
        return "فيديو" if self.mode == "video" else "صوت"


@dataclass
class ChatPlaybackState:
    current: Track | None = None
    queue: deque[Track] = field(default_factory=deque)
    paused: bool = False
    muted: bool = False
    volume: int = 100
    status_chat_id: int | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class QueueManager:
    def __init__(self, max_queue_size: int = 50) -> None:
        self._max_queue_size = max_queue_size
        self._chats: dict[int, ChatPlaybackState] = {}

    def get(self, chat_id: int) -> ChatPlaybackState:
        state = self._chats.get(chat_id)
        if state is None:
            state = ChatPlaybackState()
            self._chats[chat_id] = state
        return state

    def enqueue(self, chat_id: int, track: Track) -> int:
        state = self.get(chat_id)
        if len(state.queue) >= self._max_queue_size:
            raise ValueError(
                f"قائمة الانتظار ممتلئة (الحد الأقصى {self._max_queue_size} مقطع)."
            )
        state.queue.append(track)
        return len(state.queue)

    def pop_next(self, chat_id: int) -> Track | None:
        state = self.get(chat_id)
        return state.queue.popleft() if state.queue else None

    def clear(self, chat_id: int) -> list[Track]:
        state = self._chats.get(chat_id)
        if state is None:
            return []
        removed: list[Track] = []
        if state.current is not None:
            removed.append(state.current)
        removed.extend(state.queue)
        state.current = None
        state.queue.clear()
        state.paused = False
        state.muted = False
        return removed

    def snapshot_queue(
        self, chat_id: int, limit: int = 10
    ) -> tuple[Track | None, list[Track], int]:
        state = self.get(chat_id)
        return state.current, list(state.queue)[:limit], len(state.queue)


# =====================================================================
# 4. البحث واستخراج روابط البث (yt-dlp)
# =====================================================================


class MediaError(Exception):
    """خطأ مفهوم للمستخدم أثناء البحث أو استخراج البث."""


def is_http_url(text: str) -> bool:
    parsed = urlparse(text.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _select_video_height(video_quality: str) -> int:
    return {
        "SD_360p": 360,
        "SD_480p": 480,
        "HD_720p": 720,
        "FHD_1080p": 1080,
    }.get(video_quality, 480)


def _build_ydl_opts(
    mode: PlayMode,
    video_quality: str,
    cookies_file: str | None = None,
) -> dict[str, Any]:
    max_height = _select_video_height(video_quality)
    if mode == "audio":
        fmt = "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best"
    else:
        fmt = (
            f"best[height<={max_height}][vcodec!=none][acodec!=none]/"
            f"bestvideo[height<={max_height}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={max_height}]+bestaudio/"
            f"best[height<={max_height}]/best"
        )

    opts: dict[str, Any] = {
        "format": fmt,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "extract_flat": False,
        "skip_download": True,
        "default_search": "ytsearch1",
        "geo_bypass": True,
        "socket_timeout": 20,
        "retries": 2,
    }
    if cookies_file:
        opts["cookiefile"] = cookies_file
    return opts


def _extract_stream_urls(
    info: dict[str, Any], mode: PlayMode
) -> tuple[str, str | None, dict[str, str]]:
    headers: dict[str, str] = {}
    if isinstance(info.get("http_headers"), dict):
        headers = {str(k): str(v) for k, v in info["http_headers"].items()}

    requested = info.get("requested_formats")
    if isinstance(requested, list) and requested:
        video_url: str | None = None
        audio_url: str | None = None
        for fmt in requested:
            url = fmt.get("url")
            if not url:
                continue
            vcodec = fmt.get("vcodec")
            acodec = fmt.get("acodec")
            if isinstance(fmt.get("http_headers"), dict) and not headers:
                headers = {str(k): str(v) for k, v in fmt["http_headers"].items()}
            if vcodec and vcodec != "none" and not video_url:
                video_url = url
            if acodec and acodec != "none" and not audio_url:
                audio_url = url

        if mode == "audio":
            chosen = audio_url or video_url
            if chosen:
                return chosen, None, headers
        else:
            if video_url and audio_url and video_url != audio_url:
                return video_url, audio_url, headers
            if video_url:
                return video_url, None, headers
            if audio_url:
                return audio_url, None, headers

    direct_url = info.get("url") or info.get("manifest_url")
    if not direct_url:
        raise MediaError("تعذر استخراج رابط البث المباشر للمقطع.")
    return str(direct_url), None, headers


def _extract_sync(
    query: str,
    mode: PlayMode,
    video_quality: str,
    cookies_file: str | None,
    max_duration_seconds: int,
) -> dict[str, Any]:
    target = query.strip() if is_http_url(query) else f"ytsearch1:{query.strip()}"
    opts = _build_ydl_opts(mode=mode, video_quality=video_quality, cookies_file=cookies_file)

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target, download=False)
    except yt_dlp.utils.DownloadError as exc:
        logger.warning("yt-dlp error for %r: %s", query, exc)
        raise MediaError(
            "ملقتش الفيديو أو حصل خطأ أثناء البحث. جرّب اسم أوضح أو رابط تاني."
        ) from exc
    except Exception as exc:
        logger.exception("Unexpected yt-dlp failure for %r", query)
        raise MediaError("حصل خطأ غير متوقع أثناء البحث عن الفيديو.") from exc

    if not info:
        raise MediaError("مفيش نتائج مطابقة لبحثك.")

    if "entries" in info:
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise MediaError("مفيش نتائج مطابقة لبحثك.")
        info = entries[0]

    is_live = bool(info.get("is_live"))
    duration = info.get("duration")
    if (
        not is_live
        and max_duration_seconds > 0
        and isinstance(duration, (int, float))
        and duration > max_duration_seconds
    ):
        raise MediaError(
            f"المقطع طويل جدًا. الحد الأقصى المسموح به هو {max_duration_seconds // 60} دقيقة."
        )

    media_url, audio_url, headers = _extract_stream_urls(info, mode=mode)
    return {
        "title": str(info.get("title") or "بدون عنوان"),
        "source_url": str(info.get("webpage_url") or info.get("original_url") or query),
        "media_url": media_url,
        "audio_url": audio_url,
        "duration": int(duration) if isinstance(duration, (int, float)) else None,
        "thumbnail": info.get("thumbnail"),
        "channel": info.get("uploader") or info.get("channel"),
        "is_live": is_live,
        "headers": headers,
    }


async def search_track(
    query: str,
    mode: PlayMode,
    requester_name: str,
    requester_id: int,
    video_quality: str = "SD_480p",
    cookies_file: str | None = None,
    max_duration_seconds: int = 7200,
) -> Track:
    if not query or not query.strip():
        raise MediaError("اكتب اسم الفيديو أو الأغنية بعد كلمة تشغيل.")

    data = await asyncio.to_thread(
        _extract_sync,
        query=query,
        mode=mode,
        video_quality=video_quality,
        cookies_file=cookies_file,
        max_duration_seconds=max_duration_seconds,
    )
    return Track(
        title=data["title"],
        mode=mode,
        requester_name=requester_name,
        requester_id=requester_id,
        source_url=data["source_url"],
        media_url=data["media_url"],
        audio_url=data["audio_url"],
        duration=data["duration"],
        thumbnail=data["thumbnail"],
        channel=data["channel"],
        is_live=data["is_live"],
        is_local_file=False,
        headers=data["headers"],
    )


# =====================================================================
# 5. مشغّل المكالمات (PyTgCalls Player)
# =====================================================================

_AUDIO_QUALITY_MAP = {
    "LOW": AudioQuality.LOW,
    "MEDIUM": AudioQuality.MEDIUM,
    "HIGH": AudioQuality.HIGH,
    "STUDIO": AudioQuality.STUDIO,
}

_VIDEO_QUALITY_MAP = {
    "SD_360p": VideoQuality.SD_360p,
    "SD_480p": VideoQuality.SD_480p,
    "HD_720p": VideoQuality.HD_720p,
    "FHD_1080p": VideoQuality.FHD_1080p,
}


def cleanup_track_file(track: Track | None) -> None:
    if not track or not track.is_local_file:
        return
    try:
        if os.path.exists(track.media_url):
            os.remove(track.media_url)
    except OSError as exc:
        logger.debug("Failed to remove temp file %s: %s", track.media_url, exc)


def build_media_stream(track: Track, config: Config) -> MediaStream:
    audio_q = _AUDIO_QUALITY_MAP.get(config.audio_quality, AudioQuality.HIGH)
    video_q = _VIDEO_QUALITY_MAP.get(config.video_quality, VideoQuality.SD_480p)
    headers = None if track.is_local_file or not track.headers else track.headers

    if track.mode == "audio":
        return MediaStream(
            media_path=track.media_url,
            audio_parameters=audio_q,
            audio_flags=MediaStream.Flags.REQUIRED,
            video_flags=MediaStream.Flags.IGNORE,
            headers=headers,
        )

    return MediaStream(
        media_path=track.media_url,
        audio_path=track.audio_url,
        audio_parameters=audio_q,
        video_parameters=video_q,
        audio_flags=MediaStream.Flags.AUTO_DETECT,
        video_flags=MediaStream.Flags.AUTO_DETECT,
        headers=headers,
    )


class MusicPlayer:
    def __init__(
        self,
        assistant: Client,
        config: Config,
        queues: QueueManager,
        notifier_client: Client | None = None,
    ) -> None:
        self.assistant = assistant
        self.config = config
        self.queues = queues
        self.notifier_client = notifier_client or assistant
        self.calls = PyTgCalls(assistant)
        self._register_updates()

    def _register_updates(self) -> None:
        @self.calls.on_update(call_filters.stream_end(StreamEnded.Type.AUDIO))
        async def _on_audio_stream_end(_, update: StreamEnded) -> None:
            logger.info("Stream ended in chat %s", update.chat_id)
            await self.advance_queue(update.chat_id)

        @self.calls.on_update(
            call_filters.chat_update(
                ChatUpdate.Status.KICKED
                | ChatUpdate.Status.LEFT_GROUP
                | ChatUpdate.Status.CLOSED_VOICE_CHAT
                | ChatUpdate.Status.DISCARDED_CALL
            )
        )
        async def _on_chat_update(_, update: ChatUpdate) -> None:
            logger.info("Call closed/left in chat %s (%s)", update.chat_id, update.status)
            for item in self.queues.clear(update.chat_id):
                cleanup_track_file(item)

    async def start(self) -> None:
        await self.calls.start()

    async def ensure_assistant_joined(self, chat_id: int) -> str | None:
        if self.notifier_client is self.assistant:
            return None

        try:
            me = await self.assistant.get_me()
            await self.notifier_client.get_chat_member(chat_id, me.id)
            return None
        except UserNotParticipant:
            pass
        except Exception as exc:
            logger.debug("Could not check assistant membership in %s: %s", chat_id, exc)

        try:
            invite_link = await self.notifier_client.export_chat_invite_link(chat_id)
            await self.assistant.join_chat(invite_link)
            return None
        except UserAlreadyParticipant:
            return None
        except (ChatAdminRequired, ChannelPrivate, InviteHashExpired) as exc:
            logger.warning("Assistant auto-join failed in %s: %s", chat_id, exc)
            me = await self.assistant.get_me()
            handle = f"@{me.username}" if me.username else me.first_name
            return (
                f"حساب المساعد ({handle}) مش موجود في الجروب ومش قادر يدخل تلقائي.\n"
                "ضيفه للجروب (أو ادّي البوت صلاحية دعوة المستخدمين) وجرّب تاني."
            )
        except FloodWait as exc:
            return f"تيليجرام طالب الانتظار {exc.value} ثانية قبل دخول الحساب المساعد."
        except Exception as exc:
            logger.warning("Unexpected assistant join error in %s: %s", chat_id, exc)
            return "تعذر إدخال حساب المساعد للجروب. تأكد إنه مضاف للجروب وجرّب تاني."

    async def play_or_enqueue(
        self, chat_id: int, track: Track, status_chat_id: int | None = None
    ) -> tuple[bool, int]:
        state = self.queues.get(chat_id)
        async with state.lock:
            state.status_chat_id = status_chat_id or chat_id
            if state.current is not None:
                return False, self.queues.enqueue(chat_id, track)
            await self._start_track(chat_id, track)
            return True, 0

    async def _start_track(self, chat_id: int, track: Track) -> None:
        state = self.queues.get(chat_id)
        stream = build_media_stream(track, self.config)
        call_cfg = GroupCallConfig(auto_start=self.config.auto_start_call)

        try:
            await self.calls.play(chat_id, stream, config=call_cfg)
        except NoActiveGroupCall as exc:
            raise RuntimeError(
                "مفيش مكالمة جماعية شغالة دلوقتي. افتح المكالمة في الجروب أو ادّي حساب المساعد صلاحية إدارة المكالمات."
            ) from exc
        except (NoAudioSourceFound, NoVideoSourceFound) as exc:
            if track.mode == "video":
                logger.warning("Video stream failed for %s; falling back to audio", track.title)
                track.mode = "audio"
                await self.calls.play(chat_id, build_media_stream(track, self.config), config=call_cfg)
            else:
                raise RuntimeError("تعذر تشغيل مصدر الصوت لهذا المقطع.") from exc
        except Exception as exc:
            err_name = type(exc).__name__
            if "ChatAdminRequired" in err_name or "GROUPCALL" in str(exc).upper():
                raise RuntimeError(
                    "مفيش مكالمة شغالة أو حساب المساعد معندوش صلاحية فتح المكالمة. افتح المكالمة في الجروب وجرّب تاني."
                ) from exc
            raise

        state.current = track
        state.paused = False
        state.muted = False

    async def advance_queue(self, chat_id: int) -> Track | None:
        state = self.queues.get(chat_id)
        async with state.lock:
            old_track = state.current
            state.current = None
            cleanup_track_file(old_track)

            while True:
                next_track = self.queues.pop_next(chat_id)
                if next_track is None:
                    break
                try:
                    await self._start_track(chat_id, next_track)
                    await self._notify_now_playing(chat_id, next_track)
                    return next_track
                except Exception as exc:
                    logger.warning("Failed to play queued track %r: %s", next_track.title, exc)
                    cleanup_track_file(next_track)
                    await self._send_notice(
                        state.status_chat_id or chat_id,
                        f"⚠️ تعذر تشغيل **{next_track.title}**، جاري الانتقال للي بعده...",
                    )

            state.paused = False
            state.muted = False
            if self.config.auto_leave_empty_queue:
                await self._safe_leave(chat_id)
                await self._send_notice(
                    state.status_chat_id or chat_id,
                    "✅ القائمة خلصت وتم الخروج من المكالمة.",
                )
            return None

    async def skip(self, chat_id: int) -> Track | None:
        if self.queues.get(chat_id).current is None:
            raise RuntimeError("مفيش حاجة شغالة دلوقتي عشان أتخطاها.")
        return await self.advance_queue(chat_id)

    async def pause(self, chat_id: int) -> bool:
        state = self.queues.get(chat_id)
        if state.current is None:
            raise RuntimeError("مفيش حاجة شغالة دلوقتي.")
        try:
            changed = await self.calls.pause(chat_id)
        except NotInCallError as exc:
            raise RuntimeError("الحساب مش موجود في المكالمة دلوقتي.") from exc
        state.paused = True
        return changed

    async def resume(self, chat_id: int) -> bool:
        state = self.queues.get(chat_id)
        if state.current is None:
            raise RuntimeError("مفيش حاجة شغالة دلوقتي.")
        try:
            changed = await self.calls.resume(chat_id)
        except NotInCallError as exc:
            raise RuntimeError("الحساب مش موجود في المكالمة دلوقتي.") from exc
        state.paused = False
        return changed

    async def mute(self, chat_id: int) -> bool:
        state = self.queues.get(chat_id)
        if state.current is None:
            raise RuntimeError("مفيش حاجة شغالة دلوقتي.")
        try:
            changed = await self.calls.mute(chat_id)
        except NotInCallError as exc:
            raise RuntimeError("الحساب مش موجود في المكالمة دلوقتي.") from exc
        state.muted = True
        return changed

    async def unmute(self, chat_id: int) -> bool:
        state = self.queues.get(chat_id)
        if state.current is None:
            raise RuntimeError("مفيش حاجة شغالة دلوقتي.")
        try:
            changed = await self.calls.unmute(chat_id)
        except NotInCallError as exc:
            raise RuntimeError("الحساب مش موجود في المكالمة دلوقتي.") from exc
        state.muted = False
        return changed

    async def set_volume(self, chat_id: int, volume: int) -> int:
        level = max(1, min(200, volume))
        state = self.queues.get(chat_id)
        if state.current is None:
            raise RuntimeError("مفيش حاجة شغالة دلوقتي.")
        try:
            await self.calls.change_volume_call(chat_id, level)
        except NotInCallError as exc:
            raise RuntimeError("الحساب مش موجود في المكالمة دلوقتي.") from exc
        state.volume = level
        return level

    async def stop(self, chat_id: int) -> None:
        state = self.queues.get(chat_id)
        async with state.lock:
            for item in self.queues.clear(chat_id):
                cleanup_track_file(item)
            await self._safe_leave(chat_id)

    async def _safe_leave(self, chat_id: int) -> None:
        try:
            await self.calls.leave_call(chat_id)
        except NotInCallError:
            pass
        except Exception as exc:
            logger.debug("Ignoring leave_call error in %s: %s", chat_id, exc)

    async def _send_notice(self, chat_id: int, text: str) -> None:
        try:
            await self.notifier_client.send_message(chat_id, text)
        except Exception as exc:
            logger.debug("Failed to send notice to %s: %s", chat_id, exc)

    async def _notify_now_playing(self, chat_id: int, track: Track) -> None:
        target_chat = self.queues.get(chat_id).status_chat_id or chat_id
        text = (
            f"▶️ **شغّال دلوقتي ({track.mode_label})**\n"
            f"🎬 **{track.title}**\n"
            f"⏱️ المدة: `{track.duration_text}`\n"
            f"👤 بواسطة: {track.requester_name}"
        )
        await self._send_notice(target_chat, text)


# =====================================================================
# 6. الرسائل والأزرار التفاعلية (Handlers)
# =====================================================================

HELP_TEXT = """🎵 **أوامر بوت الميوزك والفيديو في المكالمة**

**التشغيل (مسموح للجميع):**
• `تشغيل <اسم أو رابط>` — بحث وتشغيل في المكالمة
• `فيديو <اسم أو رابط>` — تشغيل فيديو + صوت في المكالمة
• `صوت <اسم أو رابط>` — تشغيل صوت فقط (أخف وأسرع)
• رد على فيديو أو صوت بـ `تشغيل` أو `فيديو`

**التحكم في التشغيل:**
• `مؤقت` / `/pause` — إيقاف مؤقت
• `استئناف` أو `كمل` / `/resume` — استكمال التشغيل
• `تخطي` أو `التالي` / `/skip` — الانتقال للمقطع اللي بعده
• `إيقاف` أو `انهاء` / `/stop` — إيقاف ومسح القائمة والخروج
• `كتم` / `/mute` — كتم الصوت
• `فك الكتم` / `/unmute` — إلغاء الكتم
• `الصوت <1-200>` / `/vol <1-200>` — ضبط مستوى الصوت

**معلومات:**
• `القائمة` / `/queue` — عرض قائمة الانتظار
• `الحالي` / `/now` — عرض اللي شغال دلوقتي
• `اوامر` / `/help` — عرض هذه الرسالة
"""


def _controls_keyboard(paused: bool = False, muted: bool = False) -> InlineKeyboardMarkup:
    pause_btn = (
        InlineKeyboardButton("▶️ استئناف", callback_data="mc:resume")
        if paused
        else InlineKeyboardButton("⏸️ مؤقت", callback_data="mc:pause")
    )
    mute_btn = (
        InlineKeyboardButton("🔊 فك الكتم", callback_data="mc:unmute")
        if muted
        else InlineKeyboardButton("🔇 كتم", callback_data="mc:mute")
    )
    return InlineKeyboardMarkup(
        [
            [
                pause_btn,
                InlineKeyboardButton("⏭️ تخطي", callback_data="mc:skip"),
                InlineKeyboardButton("⏹️ إيقاف", callback_data="mc:stop"),
            ],
            [
                mute_btn,
                InlineKeyboardButton("📋 القائمة", callback_data="mc:queue"),
            ],
        ]
    )


def _format_now_playing(track: Track, started_now: bool, queue_pos: int = 0) -> str:
    header = (
        f"▶️ **شغّال دلوقتي ({track.mode_label})**"
        if started_now
        else f"➕ **اتضاف للقائمة — الدور #{queue_pos} ({track.mode_label})**"
    )
    lines = [header, f"🎬 **{track.title}**"]
    if track.channel:
        lines.append(f"📺 القناة: {track.channel}")
    lines.append(f"⏱️ المدة: `{track.duration_text}`")
    lines.append(f"👤 بواسطة: {track.requester_name}")
    if track.source_url.startswith(("http://", "https://")):
        lines.append(f"🔗 [فتح الرابط]({track.source_url})")
    return "\n".join(lines)


def _format_queue(queues: QueueManager, chat_id: int) -> str:
    current, items, total = queues.snapshot_queue(chat_id, limit=10)
    if not current and not items:
        return "📭 القائمة فاضية دلوقتي."

    lines: list[str] = []
    if current:
        lines.append(
            f"▶️ **الشغّال حاليًا ({current.mode_label}):** {current.title} (`{current.duration_text}`)"
        )
    if items:
        lines.append("\n📋 **القادم في القائمة:**")
        for idx, track in enumerate(items, start=1):
            lines.append(
                f"`{idx}.` {track.title} ({track.mode_label}) — `{track.duration_text}`"
            )
        if total > len(items):
            lines.append(f"... و `{total - len(items)}` مقاطع أخرى.")
    else:
        lines.append("\nمفيش مقاطع تانية في الانتظار.")
    return "\n".join(lines)


async def _is_allowed_control(
    client: Client,
    chat_id: int,
    user_id: int | None,
    config: Config,
    queues: QueueManager,
) -> bool:
    if not config.admin_only_controls:
        return True
    if not user_id:
        return False
    state = queues.get(chat_id)
    if state.current and state.current.requester_id == user_id:
        return True
    try:
        member = await client.get_chat_member(chat_id, user_id)
        return member.status in {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR}
    except Exception:
        return False


def _requester_info(message: Message) -> tuple[str, int]:
    if message.from_user:
        return message.from_user.first_name or "مستخدم", message.from_user.id
    if message.sender_chat:
        return message.sender_chat.title or "المجموعة", message.sender_chat.id
    return "مستخدم", 0


def _extract_reply_media(message: Message) -> tuple[Message, str] | None:
    reply = message.reply_to_message
    if not reply:
        return None
    if reply.video:
        return reply, reply.video.file_name or "فيديو تيليجرام"
    if reply.audio:
        return reply, reply.audio.title or reply.audio.file_name or "صوت تيليجرام"
    if reply.voice:
        return reply, "رسالة صوتية"
    if reply.video_note:
        return reply, "فيديو دائري"
    if reply.document and reply.document.mime_type:
        if reply.document.mime_type.startswith(("audio/", "video/")):
            return reply, reply.document.file_name or "ملف وسائط"
    return None


def _get_media_duration(media_msg: Message) -> int | None:
    for attr in ("video", "audio", "voice", "video_note"):
        obj = getattr(media_msg, attr, None)
        if obj and getattr(obj, "duration", None):
            return int(obj.duration)
    return None


def register_handlers(
    control_client: Client,
    config: Config,
    queues: QueueManager,
    player: MusicPlayer,
) -> None:
    is_bot_client = config.is_dual_mode

    @control_client.on_message(pyro_filters.text & ~pyro_filters.channel)
    async def on_text_command(client: Client, message: Message) -> None:
        if message.chat.type == ChatType.PRIVATE:
            cmd = parse_command(
                message.text,
                default_play_mode=config.default_play_mode,  # type: ignore[arg-type]
            )
            if cmd and cmd.kind == "help":
                await message.reply_text(
                    HELP_TEXT + "\n\nℹ️ **أضفني لجروب واكتب `تشغيل` + اسم الفيديو!**",
                    disable_web_page_preview=True,
                )
            return

        if config.allowed_chats and message.chat.id not in config.allowed_chats:
            return

        cmd = parse_command(
            message.text,
            default_play_mode=config.default_play_mode,  # type: ignore[arg-type]
        )
        if cmd is None:
            return

        chat_id = message.chat.id
        req_name, req_id = _requester_info(message)

        if cmd.kind == "help":
            await message.reply_text(HELP_TEXT, disable_web_page_preview=True)
            return

        if cmd.kind == "queue":
            await message.reply_text(
                _format_queue(queues, chat_id),
                disable_web_page_preview=True,
            )
            return

        if cmd.kind == "now":
            state = queues.get(chat_id)
            if not state.current:
                await message.reply_text("مفيش حاجة شغالة دلوقتي.")
                return
            kb = _controls_keyboard(state.paused, state.muted) if is_bot_client else None
            await message.reply_text(
                _format_now_playing(state.current, started_now=True),
                disable_web_page_preview=True,
                reply_markup=kb,
            )
            return

        if cmd.kind == "play":
            mode: PlayMode = cmd.mode or config.default_play_mode  # type: ignore[assignment]
            reply_media = _extract_reply_media(message)

            if not cmd.query and not reply_media:
                await message.reply_text(
                    "اكتب اسم الفيديو أو الرابط بعد كلمة `تشغيل`، مثل:\n"
                    "`تشغيل عمرو دياب تملي معاك`\n"
                    "أو رد على فيديو/صوت بـ `تشغيل`."
                )
                return

            status_msg = await message.reply_text(
                "⏳ جاري التحضير والتشغيل..."
                if reply_media
                else f"🔎 جاري البحث عن: **{cmd.query}**..."
            )

            join_err = await player.ensure_assistant_joined(chat_id)
            if join_err:
                await status_msg.edit_text(f"❌ {join_err}")
                return

            track: Track | None = None
            try:
                if reply_media and not cmd.query:
                    media_msg, title = reply_media
                    temp_path = config.download_dir / f"{uuid.uuid4().hex}"
                    downloaded = await client.download_media(
                        media_msg, file_name=str(temp_path)
                    )
                    if not downloaded:
                        await status_msg.edit_text("❌ تعذر تحميل الملف من تيليجرام.")
                        return
                    track = Track(
                        title=title,
                        mode=mode,
                        requester_name=req_name,
                        requester_id=req_id,
                        source_url=f"telegram:{media_msg.id}",
                        media_url=str(Path(downloaded).resolve()),
                        duration=_get_media_duration(media_msg),
                        is_local_file=True,
                    )
                else:
                    track = await search_track(
                        query=cmd.query,
                        mode=mode,
                        requester_name=req_name,
                        requester_id=req_id,
                        video_quality=config.video_quality,
                        cookies_file=config.ytdlp_cookies_file,
                        max_duration_seconds=config.max_duration_seconds,
                    )

                started_now, pos = await player.play_or_enqueue(
                    chat_id=chat_id,
                    track=track,
                    status_chat_id=chat_id,
                )
                state = queues.get(chat_id)
                kb = (
                    _controls_keyboard(state.paused, state.muted)
                    if (is_bot_client and started_now)
                    else None
                )
                await status_msg.edit_text(
                    _format_now_playing(track, started_now=started_now, queue_pos=pos),
                    disable_web_page_preview=True,
                    reply_markup=kb,
                )
            except (MediaError, RuntimeError, ValueError) as exc:
                cleanup_track_file(track)
                await status_msg.edit_text(f"❌ {exc}")
            except Exception:
                cleanup_track_file(track)
                logger.exception("Unhandled error while handling play in chat %s", chat_id)
                await status_msg.edit_text(
                    "❌ حصل خطأ أثناء التشغيل. تأكد إن `ffmpeg` مثبت وإن المكالمة مفتوحة."
                )
            return

        allowed = await _is_allowed_control(
            client,
            chat_id,
            message.from_user.id if message.from_user else None,
            config,
            queues,
        )
        if not allowed:
            await message.reply_text("⛔ الأمر ده متاح للأدمن أو صاحب المقطع الحالي فقط.")
            return

        try:
            if cmd.kind == "pause":
                await player.pause(chat_id)
                await message.reply_text("⏸️ تم الإيقاف المؤقت.")
            elif cmd.kind == "resume":
                await player.resume(chat_id)
                await message.reply_text("▶️ تم استكمال التشغيل.")
            elif cmd.kind == "skip":
                if not await player.skip(chat_id):
                    await message.reply_text("⏭️ تم التخطي. مفيش مقاطع تانية في القائمة.")
            elif cmd.kind == "stop":
                await player.stop(chat_id)
                await message.reply_text("⏹️ تم إيقاف التشغيل ومسح القائمة والخروج من المكالمة.")
            elif cmd.kind == "mute":
                await player.mute(chat_id)
                await message.reply_text("🔇 تم كتم الصوت.")
            elif cmd.kind == "unmute":
                await player.unmute(chat_id)
                await message.reply_text("🔊 تم إلغاء الكتم.")
            elif cmd.kind == "volume" and cmd.volume is not None:
                level = await player.set_volume(chat_id, cmd.volume)
                await message.reply_text(f"🔊 تم ضبط الصوت على `{level}%`.")
        except RuntimeError as exc:
            await message.reply_text(f"❌ {exc}")

    if is_bot_client:

        @control_client.on_callback_query(pyro_filters.regex(r"^mc:"))
        async def on_control_callback(client: Client, callback: CallbackQuery) -> None:
            if not callback.message:
                return
            chat_id = callback.message.chat.id
            user_id = callback.from_user.id if callback.from_user else None
            action = callback.data.split(":", 1)[1]

            if action == "queue":
                await callback.answer()
                await callback.message.reply_text(
                    _format_queue(queues, chat_id),
                    disable_web_page_preview=True,
                )
                return

            if not await _is_allowed_control(client, chat_id, user_id, config, queues):
                await callback.answer("⛔ للأدمن أو صاحب المقطع فقط.", show_alert=True)
                return

            try:
                if action == "pause":
                    await player.pause(chat_id)
                    await callback.answer("تم الإيقاف المؤقت ⏸️")
                elif action == "resume":
                    await player.resume(chat_id)
                    await callback.answer("تم الاستئناف ▶️")
                elif action == "skip":
                    next_track = await player.skip(chat_id)
                    await callback.answer("تم التخطي ⏭️" if next_track else "القائمة خلصت ✅")
                elif action == "stop":
                    await player.stop(chat_id)
                    await callback.answer("تم الإيقاف والخروج ⏹️")
                    await callback.message.edit_reply_markup(reply_markup=None)
                    return
                elif action == "mute":
                    await player.mute(chat_id)
                    await callback.answer("تم الكتم 🔇")
                elif action == "unmute":
                    await player.unmute(chat_id)
                    await callback.answer("تم إلغاء الكتم 🔊")
                else:
                    await callback.answer("أمر غير معروف.")
                    return

                state = queues.get(chat_id)
                await callback.message.edit_reply_markup(
                    reply_markup=_controls_keyboard(state.paused, state.muted)
                    if state.current
                    else None
                )
            except RuntimeError as exc:
                await callback.answer(str(exc), show_alert=True)
            except Exception as exc:
                logger.debug("Callback update error: %s", exc)


# =====================================================================
# 7. التشغيل الرئيسي (Main)
# =====================================================================


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )
    logging.getLogger("pyrogram").setLevel(logging.WARNING)
    logging.getLogger("pytgcalls").setLevel(logging.INFO)


async def run() -> None:
    config = load_config()
    setup_logging(config.log_level)

    if not shutil.which("ffmpeg"):
        logger.warning(
            "تحذير: ffmpeg غير مثبت في النظام! قم بتثبيته (مثلاً: sudo apt install ffmpeg)."
        )

    assistant = Client(
        name="music_assistant",
        api_id=config.api_id,
        api_hash=config.api_hash,
        session_string=config.session_string,
        in_memory=True,
    )

    bot: Client | None = None
    if config.is_dual_mode:
        bot = Client(
            name="music_bot",
            api_id=config.api_id,
            api_hash=config.api_hash,
            bot_token=config.bot_token,
            in_memory=True,
        )

    queues = QueueManager(max_queue_size=config.max_queue_size)
    control_client = bot if bot is not None else assistant
    player = MusicPlayer(
        assistant=assistant,
        config=config,
        queues=queues,
        notifier_client=control_client,
    )

    register_handlers(
        control_client=control_client,
        config=config,
        queues=queues,
        player=player,
    )

    await assistant.start()
    me = await assistant.get_me()
    logger.info("Assistant started: %s (@%s)", me.first_name, me.username)

    if bot is not None:
        await bot.start()
        bot_me = await bot.get_me()
        logger.info("Bot started (Dual Mode): %s (@%s)", bot_me.first_name, bot_me.username)
    else:
        logger.info("Running in Account-Only Mode (no BOT_TOKEN set).")

    await player.start()
    logger.info(
        "PyTgCalls ready | default_mode=%s | video_quality=%s | auto_start_call=%s",
        config.default_play_mode,
        config.video_quality,
        config.auto_start_call,
    )

    try:
        await idle()
    finally:
        logger.info("Shutting down...")
        if bot is not None:
            await bot.stop()
        await assistant.stop()


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

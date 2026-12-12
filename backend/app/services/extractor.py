from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import RLock
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from app.config import Settings

import httpx
import yt_dlp
from yt_dlp.networking import exceptions as ytdlp_net_exceptions
from bs4 import BeautifulSoup

from app.models import AssetKind, MediaInfo, MediaOption
from app.services import x_public_media
from app.services.security import (
    UnsafeUrlError,
    guarded_dns_resolution,
    read_limited,
    stream_public_response,
    validate_public_url,
)


_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_BROWSER_COOKIE_MARKERS = (
    "fresh cookies",
    "cookies are needed",
    "cookies are required",
    "cookies (not necessarily logged in) are needed",
    "sign in to confirm you're not a bot",
    "sign in to confirm you’re not a bot",
    "use --cookies-from-browser or --cookies",
)
_DOUYIN_HOSTS = {
    "douyin.com",
    "www.douyin.com",
    "v.douyin.com",
    "iesdouyin.com",
    "www.iesdouyin.com",
}
_DOUYIN_MOBILE_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
    "AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36"
)
_DOUYIN_PLAY_HOSTS = {
    "aweme.snssdk.com",
    "api.amemv.com",
    "api-hl.amemv.com",
    "api-play.amemv.com",
    "api-play-hl.amemv.com",
}
_DOUYIN_PLAYWM_PATH = "/aweme/v1/playwm/"
_DOUYIN_PLAY_PATH = "/aweme/v1/play/"
_DOUYIN_VIDEO_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]{8,256}$")
_SAFE_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_DOUYIN_AUTH_COOKIE_NAMES = {
    "sessionid",
    "sessionid_ss",
    "sid_guard",
    "sid_tt",
    "uid_tt",
    "uid_tt_ss",
    "sid_ucp_v1",
    "ssid_ucp_v1",
}
_KUAISHOU_HOSTS = {
    "kuaishou.com",
    "chenzhongtech.com",
    "gifshow.com",
}
_KUAISHOU_MOBILE_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7 Pro) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Mobile Safari/537.36"
)
_XIAOHONGSHU_HOSTS = {
    "xiaohongshu.com",
    "xhslink.com",
}
_XIAOHONGSHU_DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_NETSCAPE_COMPANION_GROUPS = (
    ("youtube.com", "youtu.be", "google.com"),
    ("bilibili.com", "b23.tv"),
    ("douyin.com", "iesdouyin.com"),
    ("xiaohongshu.com", "xhslink.com"),
    ("kuaishou.com", "chenzhongtech.com", "gifshow.com"),
    ("x.com", "twitter.com"),
    ("weibo.com", "weibo.cn"),
    ("tiktok.com",),
    ("instagram.com",),
    ("facebook.com", "fb.watch"),
    ("vimeo.com",),
    ("reddit.com", "redd.it"),
)
_HTTP_URL_RE = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
_TRAILING_SHARE_PUNCTUATION = ")]}>，。！？；：、"
_BILIBILI_HOSTS = {"bilibili.com", "b23.tv"}
_BILIBILI_COOKIE_NAMES = {
    "SESSDATA",
    "bili_jct",
    "DedeUserID",
    "DedeUserID__ckMd5",
    "sid",
    "bili_ticket",
    "bili_ticket_expires",
}


class SafeYoutubeDL(yt_dlp.YoutubeDL):
    """Validate every extractor request and its final redirect target."""

    def __init__(
        self, *args: Any, allow_fake_ip_dns: bool = False, **kwargs: Any
    ) -> None:
        self._allow_fake_ip_dns = allow_fake_ip_dns
        super().__init__(*args, **kwargs)

    def urlopen(self, request: Any):  # yt-dlp owns the concrete request type.
        url = request if isinstance(request, str) else request.url
        validate_public_url(str(url), self._allow_fake_ip_dns)
        method = (
            "GET"
            if isinstance(request, str)
            else str(getattr(request, "method", None) or "GET").upper()
        )
        max_attempts = 4 if method in {"GET", "HEAD"} else 1
        response = None
        for attempt in range(max_attempts):
            try:
                with guarded_dns_resolution(self._allow_fake_ip_dns):
                    response = super().urlopen(request)
                break
            except ytdlp_net_exceptions.TransportError as exc:
                if isinstance(exc, ytdlp_net_exceptions.CertificateVerifyError):
                    raise
                if attempt >= max_attempts - 1:
                    raise
                time.sleep(0.25 * (attempt + 1))
        final_url = getattr(response, "url", None)
        if final_url:
            validate_public_url(str(final_url), self._allow_fake_ip_dns)
        return response


def clean_ytdlp_error(value: object) -> str:
    """Return a short, display-safe yt-dlp error without terminal escapes."""
    message = _ANSI_ESCAPE_RE.sub("", str(value))
    message = re.sub(r"^(?:\s*ERROR:\s*)+", "", message, flags=re.IGNORECASE)
    return " ".join(message.split()).strip()


def browser_cookies_required(value: object) -> bool:
    message = clean_ytdlp_error(value).lower()
    return any(marker in message for marker in _BROWSER_COOKIE_MARKERS)


def extract_http_url(value: str) -> str | None:
    match = _HTTP_URL_RE.search(value.strip())
    return match.group(0).rstrip(_TRAILING_SHARE_PUNCTUATION) if match else None


def _is_bilibili_url(value: str) -> bool:
    hostname = (urlparse(value).hostname or "").lower()
    return hostname in _BILIBILI_HOSTS or hostname.endswith(".bilibili.com")


def _normalize_bilibili_url(value: str) -> str:
    parsed = urlparse(value)
    if (parsed.hostname or "").lower() in {"m.bilibili.com", "bilibili.com"}:
        return parsed._replace(netloc="www.bilibili.com").geturl()
    return value


def _is_xiaohongshu_url(value: str) -> bool:
    hostname = (urlparse(value).hostname or "").lower()
    return any(
        hostname == domain or hostname.endswith(f".{domain}")
        for domain in _XIAOHONGSHU_HOSTS
    )


def _is_douyin_url(value: str) -> bool:
    hostname = (urlparse(value).hostname or "").lower()
    return hostname in _DOUYIN_HOSTS or hostname.endswith(".douyin.com")


def _is_tiktok_url(value: str) -> bool:
    hostname = (urlparse(value).hostname or "").lower()
    return hostname == "tiktok.com" or hostname.endswith(".tiktok.com")


def _host_matches_domain(hostname: str, domain: str) -> bool:
    clean_domain = domain.lstrip(".").lower()
    return bool(clean_domain) and (
        hostname == clean_domain or hostname.endswith(f".{clean_domain}")
    )


def _allowed_cookie_domains_for_url(url: str) -> tuple[str, ...]:
    hostname = (urlparse(url).hostname or "").lower()
    if not hostname:
        return ()
    for group in _NETSCAPE_COMPANION_GROUPS:
        if any(_host_matches_domain(hostname, domain) for domain in group):
            return group
    parts = hostname.split(".")
    if len(parts) >= 2:
        return (hostname, ".".join(parts[-2:]))
    return (hostname,)


def _clean_netscape_cookies(value: str | None, url: str) -> str | None:
    if not value or not value.strip():
        return None
    allowed_domains = _allowed_cookie_domains_for_url(url)
    if not allowed_domains:
        return None
    kept: list[str] = ["# Netscape HTTP Cookie File"]
    total = len(kept[0])
    for raw_line in value.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, flag, path, secure, expires, name, content = fields
        clean_domain = domain.strip().lower()
        name = name.strip()
        content = content.strip()
        if (
            not clean_domain
            or not _SAFE_COOKIE_NAME_RE.fullmatch(name)
            or not content
            or len(content) > 4096
            or "\r" in content
            or "\n" in content
        ):
            continue
        bare_domain = clean_domain.lstrip(".")
        if not any(
            bare_domain == allowed or bare_domain.endswith(f".{allowed}")
            for allowed in allowed_domains
        ):
            continue
        flag_norm = "TRUE" if flag.strip().upper() == "TRUE" else "FALSE"
        secure_norm = "TRUE" if secure.strip().upper() == "TRUE" else "FALSE"
        path_norm = path.strip() if path.strip().startswith("/") else "/"
        expires_norm = expires.strip() if expires.strip().isdigit() else "0"
        prefix = "#HttpOnly_" if http_only else ""
        formatted = (
            f"{prefix}{clean_domain}\t{flag_norm}\t{path_norm}\t"
            f"{secure_norm}\t{expires_norm}\t{name}\t{content}"
        )
        if total + len(formatted) + 1 > 200_000:
            break
        kept.append(formatted)
        total += len(formatted) + 1
    return "\n".join(kept) + "\n" if len(kept) > 1 else None


def _netscape_to_cookie_header(netscape_text: str | None, target_url: str) -> str | None:
    if not netscape_text:
        return None
    hostname = (urlparse(target_url).hostname or "").lower()
    if not hostname:
        return None
    pairs: dict[str, str] = {}
    for raw_line in netscape_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, _, _, _, _, name, content = fields
        if _host_matches_domain(hostname, domain) and name and content:
            pairs[name] = content
    if not pairs:
        return None
    return "; ".join(f"{name}={content}" for name, content in pairs.items())[:8192]


def _may_send_douyin_cookie(value: str) -> bool:
    parsed = urlparse(value)
    hostname = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and parsed.port in (None, 443) and (
        hostname == "douyin.com" or hostname.endswith(".douyin.com")
    )


def _clean_bilibili_cookie(value: str | None, url: str) -> str | None:
    if not value or not _is_bilibili_url(url) or "\r" in value or "\n" in value:
        return None
    pairs: list[str] = []
    for item in value.split(";"):
        name, separator, content = item.strip().partition("=")
        if separator and name in _BILIBILI_COOKIE_NAMES and content:
            pairs.append(f"{name}={content}")
    return (
        "; ".join(pairs)
        if any(item.startswith("SESSDATA=") for item in pairs)
        else None
    )


def _clean_douyin_cookie(value: str | None, url: str) -> str | None:
    if not value or not _is_douyin_url(url) or "\r" in value or "\n" in value:
        return None
    pairs: list[str] = []
    authenticated = False
    total = 0
    for item in value.split(";"):
        name, separator, content = item.strip().partition("=")
        if (
            not separator
            or not _SAFE_COOKIE_NAME_RE.fullmatch(name)
            or not content
            or len(content) > 4096
            or "\r" in content
            or "\n" in content
        ):
            continue
        pair = f"{name}={content}"
        next_total = total + (2 if pairs else 0) + len(pair)
        if next_total > 8192:
            continue
        pairs.append(pair)
        total = next_total
        authenticated = authenticated or name in _DOUYIN_AUTH_COOKIE_NAMES
    return "; ".join(pairs) if authenticated else None


@contextlib.contextmanager
def temporary_bilibili_cookie_file(cookie_header: str | None):
    if not cookie_header:
        yield None
        return
    descriptor, path = tempfile.mkstemp(prefix="langbai-bilibili-", suffix=".txt")
    os.close(descriptor)
    try:
        expires = int(time.time()) + 30 * 24 * 60 * 60
        lines = ["# Netscape HTTP Cookie File"]
        for item in cookie_header.split(";"):
            name, separator, value = item.strip().partition("=")
            if separator and name in _BILIBILI_COOKIE_NAMES:
                lines.append(
                    f".bilibili.com\tTRUE\t/\tTRUE\t{expires}\t{name}\t{value}"
                )
        with open(path, "w", encoding="utf-8", newline="\n") as output:
            output.write("\n".join(lines) + "\n")
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


@contextlib.contextmanager
def temporary_douyin_cookie_file(cookie_header: str | None):
    if not cookie_header:
        yield None
        return
    descriptor, path = tempfile.mkstemp(prefix="langbai-douyin-", suffix=".txt")
    os.close(descriptor)
    try:
        expires = int(time.time()) + 30 * 24 * 60 * 60
        lines = ["# Netscape HTTP Cookie File"]
        for item in cookie_header.split(";"):
            name, separator, value = item.strip().partition("=")
            if separator and _SAFE_COOKIE_NAME_RE.fullmatch(name) and value:
                lines.append(
                    f".douyin.com\tTRUE\t/\tTRUE\t{expires}\t{name}\t{value}"
                )
        with open(path, "w", encoding="utf-8", newline="\n") as output:
            output.write("\n".join(lines) + "\n")
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


@contextlib.contextmanager
def temporary_netscape_cookie_file(cookie_text: str | None):
    if not cookie_text:
        yield None
        return
    descriptor, path = tempfile.mkstemp(prefix="langbai-cookies-", suffix=".txt")
    os.close(descriptor)
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as output:
            output.write(cookie_text)
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


@dataclass(slots=True)
class DownloadSpec:
    option: MediaOption
    selector: str | None = None
    direct_url: str | None = None
    fallback_urls: tuple[str, ...] = ()
    preferred_codec: str | None = None
    preferred_quality: str | None = None
    cookie_header: str | None = None
    cookie_site: str | None = None
    headers: dict[str, str] | None = None
    extractor_source_url: str | None = None


@dataclass(slots=True)
class ResolvedEntry:
    media: MediaInfo
    specs: dict[str, DownloadSpec]
    created_at: float


def _human_bytes(value: int | None) -> str | None:
    if not value:
        return None
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return None


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _select_douyin_play_urls(play_addr: object) -> tuple[str | None, tuple[str, ...]]:
    """Prefer Douyin's watermark-free playback URLs and retain fallback mirrors."""
    if not isinstance(play_addr, dict):
        return None, ()
    raw_urls = play_addr.get("url_list")
    if not isinstance(raw_urls, list):
        raw_urls = []
    urls = list(
        dict.fromkeys(
            str(value)
            for value in raw_urls
            if str(value).startswith(("http://", "https://"))
        )
    )
    if not urls:
        return None, ()

    def has_watermark_flag(candidate: str) -> bool:
        parsed = urlparse(candidate)
        if parsed.path.rstrip("/") == _DOUYIN_PLAYWM_PATH.rstrip("/"):
            return True
        query = parse_qs(parsed.query)
        return (query.get("watermark") or ["0"])[0] == "1"

    clean_urls: list[str] = []
    watermark_urls: list[str] = []
    for candidate in urls:
        if has_watermark_flag(candidate):
            watermark_urls.append(candidate)
        else:
            clean_urls.append(candidate)

    if clean_urls:
        return clean_urls[0], tuple(clean_urls[1:] + watermark_urls)

    fallback_token = str(play_addr.get("uri") or "").strip()
    for candidate in watermark_urls:
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"} or host not in _DOUYIN_PLAY_HOSTS:
            continue
        query = parse_qs(parsed.query)
        video_token = str((query.get("video_id") or [fallback_token])[0]).strip()
        if not _DOUYIN_VIDEO_TOKEN_RE.fullmatch(video_token):
            continue
        ratio = str((query.get("ratio") or ["720p"])[0]).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", ratio):
            ratio = "720p"
        clean_query = {"video_id": video_token, "ratio": ratio}
        line = str((query.get("line") or [""])[0]).strip()
        if re.fullmatch(r"\d{1,3}", line):
            clean_query["line"] = line
        target_host = "aweme.snssdk.com" if host == "aweme.snssdk.com" else host
        clean_url = (
            f"https://{target_host}{_DOUYIN_PLAY_PATH}?{urlencode(clean_query)}"
        )
        return clean_url, tuple(watermark_urls)
    return watermark_urls[0], tuple(watermark_urls[1:])


def _as_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _format_has_video(item: dict[str, Any]) -> bool:
    """Treat missing codec metadata as unknown, not as an explicit audio-only flag."""
    codec = str(item.get("vcodec") or "").strip().lower()
    if codec == "none":
        return False
    if codec:
        return True
    if _as_int(item.get("width")) or _as_int(item.get("height")):
        return True
    video_extension = str(item.get("video_ext") or "").strip().lower()
    if video_extension and video_extension != "none":
        return True
    resolution = str(item.get("resolution") or "").strip().lower()
    return bool(resolution and resolution not in {"audio only", "unknown"})


def _format_audio_state(item: dict[str, Any]) -> bool | None:
    """Return explicit audio presence while preserving missing codec as unknown."""
    codec = str(item.get("acodec") or "").strip().lower()
    if codec == "none":
        return False
    if codec:
        return True
    return None


def _direct_headers(
    raw_headers: object,
    media_url: str,
    source_url: str,
    site_cookie: str | None = None,
) -> dict[str, str] | None:
    if not isinstance(raw_headers, dict):
        raw_headers = {}
    target_host = (urlparse(media_url).hostname or "").lower()
    source_host = (urlparse(source_url).hostname or "").lower()
    allowed = {"user-agent", "accept", "accept-language", "referer", "origin"}
    result = {
        str(key): str(value)
        for key, value in raw_headers.items()
        if str(key).lower() in allowed
        and "\r" not in str(value)
        and "\n" not in str(value)
    }
    if target_host == source_host:
        for key, value in raw_headers.items():
            if (
                str(key).lower() == "authorization"
                and "\r" not in str(value)
                and "\n" not in str(value)
            ):
                result[str(key)] = str(value)
    same_cookie_site = (
        _is_bilibili_url(source_url)
        and (target_host == "bilibili.com" or target_host.endswith(".bilibili.com"))
    ) or (
        _is_douyin_url(source_url)
        and _may_send_douyin_cookie(media_url)
    )
    if site_cookie and same_cookie_site:
        result["Cookie"] = site_cookie
    return result or None


class ResolverService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._cache: dict[str, ResolvedEntry] = {}
        self._source_cache: dict[str, str] = {}
        self._cache_lock = RLock()
        self._iesdouyin_ttwid: tuple[str, float] | None = None
        self._executor = ThreadPoolExecutor(
            max_workers=max(2, settings.max_concurrent_jobs * 2),
            thread_name_prefix="langbai-resolver",
        )

    async def _blocking(self, function, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: function(*args))

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def resolve(
        self,
        raw_url: str,
        bilibili_cookie: str | None = None,
        douyin_cookie: str | None = None,
        cookies_txt: str | None = None,
    ) -> MediaInfo:
        candidate = extract_http_url(raw_url)
        if not candidate:
            raise ValueError("未在粘贴内容中找到 http 或 https 链接")
        url = await self._blocking(
            validate_public_url, candidate, self._settings.allow_fake_ip_dns
        )
        url = _normalize_bilibili_url(url)
        bilibili_cookie_header = _clean_bilibili_cookie(bilibili_cookie, url)
        douyin_cookie_header = _clean_douyin_cookie(douyin_cookie, url)
        netscape_cookies = _clean_netscape_cookies(cookies_txt, url)
        cookie_header = (
            bilibili_cookie_header or douyin_cookie_header or netscape_cookies
        )
        cookie_site = (
            "bilibili"
            if bilibili_cookie_header
            else "douyin"
            if douyin_cookie_header
            else "netscape"
            if netscape_cookies
            else None
        )
        self._prune()
        source_cache_key = self._source_cache_key(url, cookie_header)
        cached_entry = self._get_by_source(source_cache_key)
        if cached_entry:
            return cached_entry.media
        direct_entry = self._resolve_direct_url(url)
        if direct_entry:
            self._store(direct_entry, source_cache_key)
            return direct_entry.media
        fallback_warnings: list[str] = []
        x_status = x_public_media.status_id(url)
        if x_status:
            try:
                entry = await self._blocking(self._resolve_x_post, url, x_status)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {401, 403, 404, 410, 429, 451}:
                    raise yt_dlp.utils.DownloadError(
                        f"X 未公开返回该帖子（HTTP {exc.response.status_code}）"
                    ) from exc
            except httpx.RequestError:
                pass  # A transient HTML/network failure may not affect yt-dlp.
            else:
                if entry is not None:
                    self._store(entry, source_cache_key)
                    return entry.media
        if self._is_kuaishou_url(url):
            try:
                entry = await self._blocking(self._resolve_kuaishou_share, url)
            except (
                httpx.HTTPError,
                json.JSONDecodeError,
                KeyError,
                TypeError,
                ValueError,
            ):
                fallback_warnings.append("快手专用解析器暂不可用，已尝试通用解析。")
            else:
                self._store(entry, source_cache_key)
                return entry.media
        if _is_xiaohongshu_url(url):
            xhs_cookie = _netscape_to_cookie_header(netscape_cookies, url)
            try:
                entry = await self._blocking(
                    self._resolve_xiaohongshu_share, url, xhs_cookie
                )
            except yt_dlp.utils.DownloadError:
                raise
            except (
                httpx.HTTPError,
                json.JSONDecodeError,
                KeyError,
                TypeError,
                ValueError,
            ):
                fallback_warnings.append("小红书专用解析器暂不可用，已尝试通用解析。")
            else:
                self._store(entry, source_cache_key)
                return entry.media
        if self._is_douyin_url(url):
            try:
                entry = await self._blocking(
                    self._resolve_douyin_share, url, douyin_cookie_header
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {401, 403, 404, 410, 429, 451}:
                    raise yt_dlp.utils.DownloadError(
                        f"抖音未公开返回该作品（HTTP {exc.response.status_code}）"
                    ) from exc
                fallback_warnings.append("抖音分享服务暂不可用，已尝试通用解析。")
            except (httpx.RequestError, KeyError, TypeError, ValueError):
                fallback_warnings.append("抖音专用解析器暂不可用，已尝试通用解析。")
            else:
                self._store(entry, source_cache_key)
                return entry.media
        try:
            entry = await self._blocking(
                self._resolve_with_ytdlp, url, cookie_header, cookie_site
            )
        except yt_dlp.utils.DownloadError as error:
            if self._is_douyin_url(url):
                # A template's OG image is not a downloadable video or album.
                raise yt_dlp.utils.DownloadError(
                    "抖音未返回可保存的视频或图文；请确认作品是否公开可见，或尝试登录后重试。"
                ) from error
            if _is_xiaohongshu_url(url):
                raise yt_dlp.utils.DownloadError(
                    "小红书未返回可保存的视频或图文；请复制 App 最新分享链接（含 xsec_token），或在设置中导入小红书 Cookie 后重试。"
                ) from error
            if x_status:
                # OpenGraph describes the entire page. Its first <video> can be a reply.
                raise yt_dlp.utils.DownloadError(
                    "未能获取该 X 帖子的公开媒体：" + clean_ytdlp_error(error)
                ) from error
            try:
                entry = await self._blocking(self._resolve_open_graph, url, str(error))
            except yt_dlp.utils.DownloadError:
                if browser_cookies_required(error):
                    raise yt_dlp.utils.DownloadError(
                        "该平台当前要求登录或人机验证；可在设置中导入对应站点 cookies.txt 后重试"
                    ) from error
                raise
        entry.media.warnings[:0] = fallback_warnings
        self._store(entry, source_cache_key)
        return entry.media

    @staticmethod
    def _source_cache_key(url: str, cookie_header: str | None) -> str:
        cookie_scope = (
            hashlib.sha256(cookie_header.encode("utf-8")).hexdigest()
            if cookie_header
            else "anonymous"
        )
        return f"{url}\n{cookie_scope}"

    @staticmethod
    def _is_douyin_url(url: str) -> bool:
        return _is_douyin_url(url)

    @staticmethod
    def _is_kuaishou_url(url: str) -> bool:
        hostname = (urlparse(url).hostname or "").lower()
        return any(
            hostname == domain or hostname.endswith(f".{domain}")
            for domain in _KUAISHOU_HOSTS
        )

    @staticmethod
    def _first_kuaishou_url(value: object) -> str | None:
        if not isinstance(value, list):
            return None
        for item in value:
            candidate = item.get("url") if isinstance(item, dict) else item
            if str(candidate).startswith(("http://", "https://")):
                return str(candidate)
        return None

    def _fetch_kuaishou_page(self, url: str) -> tuple[str, str]:
        def validate_kuaishou_redirect(candidate: str) -> None:
            if not self._is_kuaishou_url(candidate):
                raise ValueError("快手短链接跳转到了未知站点")

        with httpx.Client(
            headers={
                "User-Agent": _KUAISHOU_MOBILE_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": "https://v.kuaishou.com/",
            },
            timeout=25,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            with stream_public_response(
                client,
                "GET",
                url,
                allow_fake_ip_dns=self._settings.allow_fake_ip_dns,
                max_redirects=min(8, self._settings.max_redirects),
                redirect_validator=validate_kuaishou_redirect,
            ) as response:
                response.raise_for_status()
                encoding = response.encoding or "utf-8"
                body = read_limited(response, self._settings.max_html_bytes)
                return str(response.url), body.decode(encoding, errors="replace")

    def _resolve_kuaishou_share(self, url: str) -> ResolvedEntry:
        final_url, html = self._fetch_kuaishou_page(url)

        def parse_init_state(raw_html: str) -> dict[str, Any] | None:
            soup = BeautifulSoup(raw_html, "html.parser")
            state_script = next(
                (
                    script
                    for script in soup.find_all("script")
                    if (script.string or script.get_text())
                    .lstrip()
                    .startswith("window.INIT_STATE =")
                ),
                None,
            )
            if not state_script:
                return None
            script_text = (state_script.string or state_script.get_text()).strip()
            state = json.loads(script_text.split("=", 1)[1].strip().rstrip(";"))
            return next(
                (
                    value.get("photo")
                    for value in state.values()
                    if isinstance(value, dict) and isinstance(value.get("photo"), dict)
                ),
                None,
            )

        photo = parse_init_state(html)
        if not isinstance(photo, dict):
            photo_id_match = re.search(
                r"/(?:short-video|fw/photo|fw/long-video)/([A-Za-z0-9_-]{6,64})",
                urlparse(final_url).path or urlparse(url).path,
            )
            if photo_id_match:
                _, mobile_html = self._fetch_kuaishou_page(
                    f"https://v.m.chenzhongtech.com/fw/photo/{photo_id_match.group(1)}"
                )
                photo = parse_init_state(mobile_html)
        if not isinstance(photo, dict):
            raise ValueError("快手匿名分享页没有返回作品详情")

        media_id = uuid.uuid4().hex
        specs: dict[str, DownloadSpec] = {}
        options: list[MediaOption] = []
        kuaishou_headers = {
            "User-Agent": _KUAISHOU_MOBILE_USER_AGENT,
            "Referer": "https://v.kuaishou.com/",
        }

        post_image_urls: list[str] = []
        ext_params = (
            photo.get("ext_params") if isinstance(photo.get("ext_params"), dict) else {}
        )
        atlas = ext_params.get("atlas") if isinstance(ext_params.get("atlas"), dict) else {}
        atlas_cdns = [
            str(host).strip()
            for host in (atlas.get("cdn") or [])
            if isinstance(host, str) and host.strip()
        ]
        atlas_host = atlas_cdns[0] if atlas_cdns else "p2.a.yximgs.com"
        for item in atlas.get("list") or []:
            if isinstance(item, str) and item.strip():
                candidate = (
                    item.strip()
                    if item.strip().startswith(("http://", "https://"))
                    else f"https://{atlas_host}{item.strip() if item.strip().startswith('/') else '/' + item.strip()}"
                )
                if candidate not in post_image_urls:
                    post_image_urls.append(candidate)
        for key in ("imageUrls", "images"):
            values = photo.get(key)
            if not isinstance(values, list):
                continue
            for item in values:
                image_url = self._first_kuaishou_url(
                    item.get("urls") if isinstance(item, dict) else [item]
                )
                if not image_url and isinstance(item, dict):
                    image_url = self._first_kuaishou_url([item])
                if image_url and image_url not in post_image_urls:
                    post_image_urls.append(image_url)

        width = _as_int(photo.get("width"))
        height = _as_int(photo.get("height"))
        if not post_image_urls:
            def _is_hls(candidate: str) -> bool:
                lower = candidate.lower()
                path = urlparse(lower).path
                return path.endswith(".m3u8") or "/video-hls/" in path or "/hls-ts/" in path

            # key: (width, height) -> (primary, fallbacks, label, size, is_hls)
            video_streams: dict[tuple[int, int], tuple[str, tuple[str, ...], str | None, int | None, bool]] = {}
            main_urls = [
                str(item.get("url") if isinstance(item, dict) else item)
                for item in (photo.get("mainMvUrls") or [])
                if str(item.get("url") if isinstance(item, dict) else item).startswith(("http://", "https://"))
            ]
            if main_urls:
                main_is_hls = _is_hls(main_urls[0])
                video_streams[(width or 0, height or 0)] = (
                    main_urls[0],
                    tuple(main_urls[1:]),
                    None,
                    None,
                    main_is_hls,
                )

            manifest = photo.get("manifest") if isinstance(photo.get("manifest"), dict) else {}
            for aset in manifest.get("adaptationSet") or []:
                if not isinstance(aset, dict):
                    continue
                for rep in aset.get("representation") or []:
                    if not isinstance(rep, dict):
                        continue
                    rep_url = str(rep.get("url") or "").strip()
                    if not rep_url.startswith(("http://", "https://")):
                        continue
                    rep_is_hls = _is_hls(rep_url)
                    backups = [
                        str(b).strip()
                        for b in (rep.get("backupUrl") or [])
                        if isinstance(b, str) and str(b).startswith(("http://", "https://"))
                    ]
                    rw = _as_int(rep.get("width")) or width or 0
                    rh = _as_int(rep.get("height")) or height or 0
                    rsize = _as_int(rep.get("fileSize"))
                    rlabel = str(rep.get("qualityLabel") or "").strip() or None
                    key = (rw, rh)
                    prev = video_streams.get(key)
                    # At the same resolution, keep direct progressive MP4 over HLS.
                    if prev is None:
                        video_streams[key] = (rep_url, tuple(backups), rlabel, rsize, rep_is_hls)
                    elif prev[4] and not rep_is_hls:
                        video_streams[key] = (rep_url, tuple(backups), rlabel, rsize, False)
                    elif prev[4] == rep_is_hls and (rsize or 0) > (prev[3] or 0):
                        video_streams[key] = (rep_url, tuple(backups), rlabel, rsize, rep_is_hls)

            sorted_streams = sorted(
                video_streams.items(),
                key=lambda kv: (min(kv[0][0], kv[0][1]), max(kv[0][0], kv[0][1]), not kv[1][4], kv[1][3] or 0),
                reverse=True,
            )
            for idx, ((sw, sh), (primary, fallbacks, qlabel, fsize, is_hls)) in enumerate(sorted_streams):
                option_id = "video:kuaishou-share" if idx == 0 else f"video:kuaishou-share:{idx + 1}"
                res_text = f"{sw}x{sh}" if sw and sh else None
                quality_tag = qlabel or (f"{min(sw, sh)}p" if sw and sh else None)
                suffix = " · HLS 原画" if is_hls else ""
                label = (
                    f"{quality_tag} · 快手无水印 MP4{suffix}"
                    if quality_tag
                    else f"快手公开视频 · 无水印 MP4{suffix}"
                )
                option = MediaOption(
                    id=option_id,
                    kind=AssetKind.VIDEO,
                    label=label,
                    extension="mp4",
                    resolution=res_text,
                    filesize=fsize,
                    filesize_label=_human_bytes(fsize),
                    requires_merge=is_hls,
                )
                if is_hls:
                    specs[option.id] = DownloadSpec(
                        option=option,
                        selector="best",
                        extractor_source_url=primary,
                        headers=kuaishou_headers,
                    )
                else:
                    specs[option.id] = DownloadSpec(
                        option=option,
                        direct_url=primary,
                        fallback_urls=fallbacks,
                        headers=kuaishou_headers,
                    )
                options.append(option)

        cover_url = self._first_kuaishou_url(photo.get("coverUrls"))
        image_sources: list[tuple[str, str]] = []
        if post_image_urls:
            for idx, image_url in enumerate(post_image_urls[:40], start=1):
                image_sources.append((str(idx), image_url))
            cover_url = cover_url or post_image_urls[0]
        elif cover_url:
            image_sources.append(("cover", cover_url))

        seen_images: set[str] = set()
        for label, image_url in image_sources:
            if image_url in seen_images or len(seen_images) >= 40:
                continue
            seen_images.add(image_url)
            extension = urlparse(image_url).path.rsplit(".", 1)[-1].lower()
            if extension not in {"jpg", "jpeg", "png", "webp", "avif"}:
                extension = "jpg"
            option = MediaOption(
                id=f"image:{label}",
                kind=AssetKind.IMAGE,
                label="最高质量封面" if label == "cover" else f"图片 {label}",
                extension=extension,
                preview_url=image_url,
            )
            specs[option.id] = DownloadSpec(
                option=option, direct_url=image_url, headers=kuaishou_headers
            )
            options.append(option)
        if not options:
            raise ValueError("快手匿名分享页没有返回视频或图片地址")

        photo_id = str(photo.get("photoId") or "").strip()
        title = str(photo.get("caption") or "").strip() or (
            f"快手作品 {photo_id}" if photo_id else "快手作品"
        )
        duration_ms = _as_int(photo.get("duration")) or _as_int(ext_params.get("sound"))
        media = MediaInfo(
            media_id=media_id,
            source_url=url,
            title=title,
            creator=str(photo.get("userName") or "").strip() or None,
            platform="Kuaishou",
            duration_seconds=(duration_ms // 1000 if duration_ms else None),
            thumbnail_url=cover_url,
            options=options,
            warnings=[
                "不读取或上传你的登录 Cookie；匿名分享页可能使用站点临时 Cookie。"
            ],
        )
        return ResolvedEntry(media=media, specs=specs, created_at=time.time())

    def _fetch_xiaohongshu_page(
        self, url: str, cookie_header: str | None = None
    ) -> tuple[str, str]:
        def validate_xhs_redirect(candidate: str) -> None:
            if not _is_xiaohongshu_url(candidate):
                raise ValueError("小红书短链接跳转到了未知站点")

        headers = {
            "User-Agent": _XIAOHONGSHU_DESKTOP_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://www.xiaohongshu.com/",
        }
        if cookie_header:
            headers["Cookie"] = cookie_header
        with httpx.Client(
            headers=headers,
            timeout=20,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            with stream_public_response(
                client,
                "GET",
                url,
                allow_fake_ip_dns=self._settings.allow_fake_ip_dns,
                max_redirects=min(8, self._settings.max_redirects),
                redirect_validator=validate_xhs_redirect,
            ) as response:
                response.raise_for_status()
                encoding = response.encoding or "utf-8"
                body = read_limited(response, self._settings.max_html_bytes)
                return str(response.url), body.decode(encoding, errors="replace")

    @staticmethod
    def _clean_xhs_media_url(value: object) -> str | None:
        if not isinstance(value, str):
            return None
        candidate = value.strip().replace("\\u002F", "/")
        if candidate.startswith("//"):
            candidate = "https:" + candidate
        elif candidate.startswith("http://"):
            candidate = "https://" + candidate[len("http://") :]
        return candidate if candidate.startswith("https://") else None

    def _resolve_xiaohongshu_share(
        self, url: str, cookie_header: str | None = None
    ) -> ResolvedEntry:
        final_url, html = self._fetch_xiaohongshu_page(url, cookie_header)
        parsed_final = urlparse(final_url)
        if (
            "/404" in parsed_final.path
            or "error_code=300031" in parsed_final.query
            or "你访问的页面不见了" in html
            or "当前笔记暂时无法浏览" in html
        ):
            raise yt_dlp.utils.DownloadError(
                "小红书未公开返回该笔记；请复制 App 最新分享链接（含 xsec_token），或在设置中导入小红书 Cookie 后重试。"
            )

        marker = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
        if not marker:
            raise ValueError("小红书页面未包含笔记数据")
        tail = html[marker.end() :]
        end_script = tail.find("</script>")
        raw_state = (tail[:end_script] if end_script >= 0 else tail).strip().rstrip(";")
        sanitized = re.sub(r"(?<=[:,\[\s])undefined(?=[,\]\}\s])", "null", raw_state)
        state = json.loads(sanitized)
        if not isinstance(state, dict):
            raise ValueError("小红书笔记数据结构无效")

        note: dict[str, Any] | None = None
        note_section = state.get("note")
        if isinstance(note_section, dict):
            detail_map = note_section.get("noteDetailMap")
            if isinstance(detail_map, dict):
                for entry in detail_map.values():
                    if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
                        note = entry["note"]
                        if note.get("noteId") or note.get("title") or note.get("imageList") or note.get("video"):
                            break
        if note is None:
            note_data = state.get("noteData")
            if isinstance(note_data, dict):
                inner = note_data.get("data")
                if isinstance(inner, dict) and isinstance(inner.get("noteData"), dict):
                    note = inner["noteData"]
        if not isinstance(note, dict) or not (
            note.get("video") or note.get("imageList") or note.get("noteId")
        ):
            raise ValueError("小红书页面未返回可用笔记详情")

        xhs_headers = {
            "User-Agent": _XIAOHONGSHU_DESKTOP_USER_AGENT,
            "Referer": "https://www.xiaohongshu.com/",
        }
        media_id = uuid.uuid4().hex
        specs: dict[str, DownloadSpec] = {}
        options: list[MediaOption] = []

        video = note.get("video") if isinstance(note.get("video"), dict) else {}
        media_obj = video.get("media") if isinstance(video.get("media"), dict) else {}
        streams = media_obj.get("stream") if isinstance(media_obj.get("stream"), dict) else {}
        video_candidates: list[tuple[int, int, int, int, str, str, tuple[str, ...]]] = []
        for codec_key in ("h264", "h265", "av1"):
            items = streams.get(codec_key)
            if not isinstance(items, list):
                continue
            for st in items:
                if not isinstance(st, dict):
                    continue
                master = self._clean_xhs_media_url(st.get("masterUrl"))
                backups = [
                    u
                    for b in (st.get("backupUrls") or [])
                    if (u := self._clean_xhs_media_url(b))
                ]
                urls = list(dict.fromkeys(([master] if master else []) + backups))
                if not urls:
                    continue
                w = _as_int(st.get("width")) or 0
                h = _as_int(st.get("height")) or 0
                size = _as_int(st.get("size")) or 0
                codec_rank = 2 if codec_key == "h264" else 1 if codec_key == "h265" else 0
                video_candidates.append(
                    (min(w, h), max(w, h), codec_rank, size, codec_key.upper(), urls[0], tuple(urls[1:]))
                )
        consumer = video.get("consumer") if isinstance(video.get("consumer"), dict) else {}
        origin_key = str(consumer.get("originVideoKey") or "").strip().lstrip("/")
        if origin_key:
            origin_url = f"https://sns-video-bd.xhscdn.com/{origin_key}"
            if not any(c[5] == origin_url for c in video_candidates):
                video_candidates.insert(0, (9999, 9999, 3, 0, "原画", origin_url, ()))

        video_candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]), reverse=True)
        seen_xhs_videos: set[str] = set()
        for idx, (smin, smax, _, size, codec_label, primary, fallbacks) in enumerate(video_candidates):
            if primary in seen_xhs_videos:
                continue
            seen_xhs_videos.add(primary)
            option_id = "video:xhs" if idx == 0 else f"video:xhs:{idx + 1}"
            res = f"{smax}×{smin}" if 0 < smin < 9999 and 0 < smax < 9999 else None
            quality_tag = f"{smin}p" if 0 < smin < 9999 else "原画"
            option = MediaOption(
                id=option_id,
                kind=AssetKind.VIDEO,
                label=f"{quality_tag} · 小红书无水印 MP4 · {codec_label}",
                extension="mp4",
                resolution=res,
                filesize=size or None,
                filesize_label=_human_bytes(size or None),
            )
            specs[option.id] = DownloadSpec(
                option=option,
                direct_url=primary,
                fallback_urls=fallbacks,
                headers=xhs_headers,
            )
            options.append(option)

        image_list = note.get("imageList") if isinstance(note.get("imageList"), list) else []
        cover_url: str | None = None
        for idx, img in enumerate(image_list[:40], start=1):
            if not isinstance(img, dict):
                continue
            candidates: list[str] = []
            for info in img.get("infoList") or []:
                if isinstance(info, dict) and info.get("imageScene") == "WB_DFT":
                    u = self._clean_xhs_media_url(info.get("url"))
                    if u:
                        candidates.append(u)
            for field in ("urlDefault", "urlPre", "url"):
                u = self._clean_xhs_media_url(img.get(field))
                if u and u not in candidates:
                    candidates.append(u)
            if candidates:
                primary_img = candidates[0]
                cover_url = cover_url or primary_img
                is_video_cover = bool(video_candidates) and len(image_list) == 1
                option_id = "image:cover" if is_video_cover else f"image:{idx}"
                ext = urlparse(primary_img).path.rsplit(".", 1)[-1].lower()
                if ext not in {"jpg", "jpeg", "png", "webp", "avif"}:
                    ext = "webp" if "webp" in primary_img.lower() else "jpg"
                option = MediaOption(
                    id=option_id,
                    kind=AssetKind.IMAGE,
                    label="最高质量封面" if is_video_cover else f"图片 {idx}",
                    extension=ext,
                    preview_url=primary_img,
                )
                specs[option.id] = DownloadSpec(
                    option=option,
                    direct_url=primary_img,
                    fallback_urls=tuple(candidates[1:]),
                    headers=xhs_headers,
                )
                options.append(option)
            if img.get("livePhoto") and isinstance(img.get("stream"), dict):
                for codec_key in ("h264", "h265"):
                    live_items = img["stream"].get(codec_key)
                    if isinstance(live_items, list) and live_items:
                        first_live = live_items[0]
                        live_url = (
                            self._clean_xhs_media_url(first_live.get("masterUrl"))
                            if isinstance(first_live, dict)
                            else None
                        )
                        if live_url:
                            live_opt = MediaOption(
                                id=f"video:live:{idx}",
                                kind=AssetKind.VIDEO,
                                label=f"实况视频 {idx} · 无水印 MP4",
                                extension="mp4",
                            )
                            specs[live_opt.id] = DownloadSpec(
                                option=live_opt,
                                direct_url=live_url,
                                headers=xhs_headers,
                            )
                            options.append(live_opt)
                            break

        if not options:
            raise ValueError("小红书页面没有返回可下载的视频或图片")

        user = note.get("user") if isinstance(note.get("user"), dict) else {}
        note_id = str(note.get("noteId") or "").strip()
        title = (
            str(note.get("title") or "").strip()
            or str(note.get("desc") or "").strip()
            or (f"小红书笔记 {note_id}" if note_id else "小红书笔记")
        )
        duration_sec = _as_int((video.get("capa") or {}).get("duration")) if isinstance(video.get("capa"), dict) else None
        media = MediaInfo(
            media_id=media_id,
            source_url=final_url,
            title=title[:200],
            creator=str(user.get("nickname") or "").strip() or None,
            platform="Xiaohongshu",
            duration_seconds=duration_sec,
            thumbnail_url=cover_url,
            options=options,
            warnings=(
                ["已使用本机配置的小红书 Cookie 解析无水印资源。"]
                if cookie_header
                else ["媒体来自小红书公开笔记页（无水印优先）。"]
            ),
        )
        return ResolvedEntry(media=media, specs=specs, created_at=time.time())

    @staticmethod
    def _douyin_video_id(value: str) -> str | None:
        parsed = urlparse(value)
        match = re.search(r"/(?:video|note|slides)/([0-9]{10,20})(?:/|$)", parsed.path)
        if match:
            return match.group(1)
        query = parse_qs(parsed.query)
        for key in ("modal_id", "aweme_id", "item_id", "vid"):
            item_id = (query.get(key) or [""])[0]
            if re.fullmatch(r"[0-9]{10,20}", item_id):
                return item_id
        return None

    @staticmethod
    def _douyin_content_kind(value: str) -> str:
        return "note" if re.search(r"/(?:note|slides)/", urlparse(value).path) else "video"

    def _record_iesdouyin_ttwid(self, value: str | None) -> str | None:
        if not value or any(ch in value for ch in ("\r", "\n", ";")) or len(value) > 512:
            return None
        with self._cache_lock:
            self._iesdouyin_ttwid = (value, time.monotonic())
        return value

    def _get_cached_iesdouyin_ttwid(self) -> str | None:
        with self._cache_lock:
            cached = self._iesdouyin_ttwid
        if cached and (time.monotonic() - cached[1]) < 1200.0:
            return cached[0]
        return None

    def _clear_iesdouyin_ttwid(self) -> None:
        with self._cache_lock:
            self._iesdouyin_ttwid = None

    def _fetch_douyin_page(
        self, url: str, cookie_header: str | None = None
    ) -> tuple[str, str]:
        def validate_douyin_redirect(candidate: str) -> None:
            hostname = (urlparse(candidate).hostname or "").lower()
            if hostname not in _DOUYIN_HOSTS and not hostname.endswith(".douyin.com"):
                raise ValueError("抖音短链接跳转到了未知站点")

        with httpx.Client(
            headers={"User-Agent": _DOUYIN_MOBILE_USER_AGENT},
            timeout=20,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            with stream_public_response(
                client,
                "GET",
                url,
                headers={"Cookie": cookie_header}
                if cookie_header and _may_send_douyin_cookie(url)
                else None,
                allow_fake_ip_dns=self._settings.allow_fake_ip_dns,
                max_redirects=self._settings.max_redirects,
                redirect_validator=validate_douyin_redirect,
            ) as response:
                response.raise_for_status()
                encoding = response.encoding or "utf-8"
                body = read_limited(response, self._settings.max_html_bytes)
                final_url = str(response.url)
                final_host = (urlparse(final_url).hostname or "").lower()
                if final_host == "iesdouyin.com" or final_host.endswith(".iesdouyin.com"):
                    self._record_iesdouyin_ttwid(
                        response.cookies.get("ttwid") or client.cookies.get("ttwid")
                    )
                return final_url, body.decode(encoding, errors="replace")

    def _fetch_douyin_video_ssr(self, video_id: str) -> str:
        def validate_douyin_redirect(candidate: str) -> None:
            hostname = (urlparse(candidate).hostname or "").lower()
            if hostname not in _DOUYIN_HOSTS and not hostname.endswith(".douyin.com"):
                raise ValueError("抖音分享页跳转到了未知站点")

        with httpx.Client(
            headers={"User-Agent": _DOUYIN_MOBILE_USER_AGENT},
            timeout=20,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            ttwid = self._get_cached_iesdouyin_ttwid()
            if not ttwid:
                with contextlib.suppress(UnsafeUrlError, httpx.RequestError):
                    with stream_public_response(
                        client,
                        "HEAD",
                        "https://www.iesdouyin.com/",
                        allow_fake_ip_dns=self._settings.allow_fake_ip_dns,
                        max_redirects=0,
                    ):
                        pass
                ttwid = self._record_iesdouyin_ttwid(client.cookies.get("ttwid"))
            target = f"https://www.iesdouyin.com/share/video/{video_id}/"
            with stream_public_response(
                client,
                "GET",
                target,
                headers={"Cookie": f"ttwid={ttwid}"} if ttwid else None,
                allow_fake_ip_dns=self._settings.allow_fake_ip_dns,
                max_redirects=self._settings.max_redirects,
                redirect_validator=validate_douyin_redirect,
            ) as response:
                response.raise_for_status()
                encoding = response.encoding or "utf-8"
                body = read_limited(response, self._settings.max_html_bytes)
                self._record_iesdouyin_ttwid(
                    response.cookies.get("ttwid") or client.cookies.get("ttwid")
                )
                return body.decode(encoding, errors="replace")

    @staticmethod
    def _extract_douyin_router_item(
        html: str, video_id: str
    ) -> tuple[dict[str, Any] | None, bool]:
        soup = BeautifulSoup(html or "", "html.parser")

        def matching(items: object) -> dict[str, Any] | None:
            return (
                next(
                    (
                        v
                        for v in items
                        if isinstance(v, dict) and str(v.get("aweme_id")) == video_id
                    ),
                    None,
                )
                if isinstance(items, list)
                else None
            )

        filtered = False
        for script in soup.find_all("script"):
            script_text = script.string or script.get_text()
            marker = re.match(r"\s*window\s*\.\s*_ROUTER_DATA\s*=\s*", script_text)
            if not marker:
                continue
            try:
                router, _ = json.JSONDecoder().raw_decode(script_text[marker.end() :])
            except json.JSONDecodeError:
                continue
            loader = router.get("loaderData") if isinstance(router, dict) else None
            for page in loader.values() if isinstance(loader, dict) else ():
                if not isinstance(page, dict):
                    continue
                for field in ("videoInfoRes", "noteInfoRes"):
                    info = page.get(field)
                    if not isinstance(info, dict):
                        continue
                    item = matching(info.get("item_list"))
                    if item:
                        return item, False
                    if matching(info.get("filter_list")):
                        filtered = True
        return None, filtered

    @staticmethod
    def _is_douyin_captcha_html(html: str) -> bool:
        return bool(html) and "_ROUTER_DATA" not in html and (
            "验证码中间页" in html or "captcha" in html.lower()
        )

    def _resolve_douyin_share(
        self, url: str, cookie_header: str | None = None
    ) -> ResolvedEntry:
        video_id = self._douyin_video_id(url)
        content_kind = self._douyin_content_kind(url)
        landing_html = None
        if not video_id:
            final_url, landing_html = self._fetch_douyin_page(url, cookie_header)
            video_id = self._douyin_video_id(final_url)
            content_kind = self._douyin_content_kind(final_url)
            if not video_id:
                # A home/error page can also contain recommendations. Its first
                # arbitrary video URL is not an identifier for this short link.
                tag = BeautifulSoup(landing_html, "html.parser").select_one('link[rel~="canonical"][href]')
                canonical = urljoin(final_url, str(tag["href"])) if tag else ""
                if _is_douyin_url(canonical):
                    video_id = self._douyin_video_id(canonical)
                    content_kind = self._douyin_content_kind(canonical)
        if not video_id:
            raise ValueError("无法从抖音链接识别作品 ID")

        share_route = "slides" if content_kind == "note" else "video"
        share_url = f"https://www.iesdouyin.com/share/{share_route}/{video_id}/"
        if landing_html is None:
            try:
                _, landing_html = self._fetch_douyin_page(share_url, cookie_header)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {401, 403, 404, 410, 429, 451}:
                    raise
                landing_html = ""
            except (httpx.RequestError, ValueError):
                landing_html = ""

        def matching(items):
            return next(
                (v for v in items if isinstance(v, dict) and str(v.get("aweme_id")) == video_id),
                None,
            ) if isinstance(items, list) else None

        item, router_filtered = self._extract_douyin_router_item(
            landing_html or "", video_id
        )
        slidesinfo_filtered = False
        captcha_blocked = False
        if not item and not router_filtered:
            # Current share pages often render only a shell; the public page
            # loads its post by ID from this first-party JSON resource. Single-
            # image graphic notes can return filter_list reason=8 for
            # request_source=200 yet return full aweme_details when queried
            # without request_source using Douyin's mobile client parameters.
            primary_params = {"aweme_ids": f"[{video_id}]"}
            if content_kind == "note":
                # This is the request made by the public slides page itself.
                primary_params["request_source"] = "200"
            retry_params = {
                "aweme_ids": f"[{video_id}]",
                "aid": "1128",
                "version_name": "23.5.0",
                "device_platform": "android",
                "os_version": "2333",
            }
            for params in (primary_params, retry_params):
                query = urlencode(params)
                try:
                    _, raw = self._fetch_douyin_page(
                        f"https://www.iesdouyin.com/web/api/v2/aweme/slidesinfo/?{query}"
                    )
                    data = json.loads(raw)
                except (httpx.HTTPError, json.JSONDecodeError, ValueError):
                    data = None
                if isinstance(data, dict) and data.get("status_code") == 0:
                    if matching(data.get("filter_list")):
                        slidesinfo_filtered = True
                    else:
                        item = matching(data.get("aweme_details"))
                        if item:
                            slidesinfo_filtered = False
                            break
        if not item and not router_filtered:
            # Single-image / graphic notes often receive filter_list reason=8
            # from slidesinfo even while public; /share/video/<id>/ with an
            # anonymous iesdouyin ttwid cookie serves full SSR _ROUTER_DATA.
            try:
                ssr_html = self._fetch_douyin_video_ssr(video_id)
            except (httpx.HTTPError, ValueError):
                ssr_html = ""
            if ssr_html:
                item, ssr_filtered = self._extract_douyin_router_item(
                    ssr_html, video_id
                )
                if ssr_filtered:
                    router_filtered = True
                elif not item and self._is_douyin_captcha_html(ssr_html):
                    self._clear_iesdouyin_ttwid()
                    captcha_blocked = True
        if not item:
            if router_filtered:
                raise yt_dlp.utils.DownloadError("抖音未公开返回该作品，无法获取可保存的媒体")
            if captcha_blocked:
                raise ValueError("抖音当前触发安全验证，请稍等片刻后重试")
            if slidesinfo_filtered:
                raise yt_dlp.utils.DownloadError("抖音未公开返回该作品，无法获取可保存的媒体")
            raise ValueError("抖音公开分享页没有返回对应作品")
        status = item.get("status")
        if isinstance(status, dict) and any(
            status.get(key) is True for key in ("is_private", "is_delete", "is_prohibited", "self_see")
        ):
            raise yt_dlp.utils.DownloadError("抖音未公开返回该作品，无法获取可保存的媒体")

        media_id = uuid.uuid4().hex
        specs: dict[str, DownloadSpec] = {}
        douyin_headers = {"User-Agent": _DOUYIN_MOBILE_USER_AGENT}
        video = item.get("video") if isinstance(item.get("video"), dict) else {}

        def urls_for(address, *fields):
            if not isinstance(address, dict):
                return []
            return list(dict.fromkeys(
                value for key in fields
                if isinstance(address.get(key), list)
                for value in address[key]
                if isinstance(value, str) and value.startswith(("https://", "http://"))
            ))

        album = item.get("image_post_info")
        album = album if isinstance(album, dict) else {}
        images = item.get("images") or album.get("images") or album.get("image_list")
        images = images if isinstance(images, list) else []
        # A still-image post may also expose a generated slideshow or BGM MP3.
        # Preserve the actual images rather than treating the slideshow as the post.
        gallery = bool(images) or content_kind == "note" or item.get("aweme_type") in (2, 68, 150)
        previews = []
        for image in images:
            for candidate in urls_for(image, "url_list"):
                if (len(candidate) <= 4096 and re.fullmatch(
                    r"https://(?:[a-z0-9-]+\.)*(?:douyinpic\.com|douyincdn\.com|byteimg\.com)/[^\s\\]+",
                    candidate, re.ASCII | re.IGNORECASE,
                )):
                    previews.append(candidate)
                    break

        default_width = _as_int(video.get("width"))
        default_height = _as_int(video.get("height"))
        if not gallery:
            # Prefer watermark-free play_addr & bit_rate streams over download_addr
            # (which often embeds platform watermarks at lower resolution).
            raw_streams: list[dict[str, Any]] = []
            for br_item in video.get("bit_rate") or []:
                if not isinstance(br_item, dict):
                    continue
                pa = br_item.get("play_addr")
                primary, fallbacks = _select_douyin_play_urls(pa)
                if not primary:
                    continue
                sw = _as_int(pa.get("width")) if isinstance(pa, dict) else None
                sh = _as_int(pa.get("height")) if isinstance(pa, dict) else None
                size = _as_int(pa.get("data_size")) if isinstance(pa, dict) else None
                raw_streams.append(
                    {
                        "primary": primary,
                        "fallbacks": fallbacks,
                        "width": sw or default_width,
                        "height": sh or default_height,
                        "is_h265": bool(br_item.get("is_h265")),
                        "fps": _as_float(br_item.get("FPS") or br_item.get("fps")),
                        "data_size": size,
                        "bit_rate": _as_int(br_item.get("bit_rate")),
                    }
                )
            for addr_key in ("play_addr", "play_addr_h264"):
                pa = video.get(addr_key)
                primary, fallbacks = _select_douyin_play_urls(pa)
                if not primary:
                    continue
                sw = _as_int(pa.get("width")) if isinstance(pa, dict) else None
                sh = _as_int(pa.get("height")) if isinstance(pa, dict) else None
                size = _as_int(pa.get("data_size")) if isinstance(pa, dict) else None
                raw_streams.append(
                    {
                        "primary": primary,
                        "fallbacks": fallbacks,
                        "width": sw or default_width,
                        "height": sh or default_height,
                        "is_h265": False,
                        "fps": None,
                        "data_size": size,
                        "bit_rate": None,
                    }
                )
            clean_downloads = [
                u
                for u in urls_for(video.get("download_addr"), "url_list")
                if "watermark=1" not in u and "/playwm/" not in u
            ]
            if not raw_streams:
                dl_primary, dl_fallbacks = _select_douyin_play_urls(
                    video.get("download_addr")
                )
                if dl_primary:
                    raw_streams.append(
                        {
                            "primary": dl_primary,
                            "fallbacks": dl_fallbacks,
                            "width": default_width,
                            "height": default_height,
                            "is_h265": False,
                            "fps": None,
                            "data_size": None,
                            "bit_rate": None,
                        }
                    )

            deduped: dict[tuple[int | None, int | None, bool], dict[str, Any]] = {}
            for stream in raw_streams:
                key = (stream["width"], stream["height"], stream["is_h265"])
                existing = deduped.get(key)
                if existing is None:
                    deduped[key] = stream
                else:
                    existing_score = (existing["data_size"] or 0, existing["bit_rate"] or 0)
                    new_score = (stream["data_size"] or 0, stream["bit_rate"] or 0)
                    merged_fallbacks = tuple(
                        dict.fromkeys(
                            (
                                *(existing["fallbacks"]),
                                stream["primary"],
                                *(stream["fallbacks"]),
                            )
                        )
                    )
                    if new_score > existing_score:
                        stream["fallbacks"] = tuple(
                            u for u in merged_fallbacks if u != stream["primary"]
                        )
                        deduped[key] = stream
                    else:
                        existing["fallbacks"] = tuple(
                            u for u in merged_fallbacks if u != existing["primary"]
                        )

            sorted_streams = sorted(
                deduped.values(),
                key=lambda s: (
                    min(s["width"], s["height"]) if s["width"] and s["height"] else 0,
                    max(s["width"], s["height"]) if s["width"] and s["height"] else 0,
                    0 if s["is_h265"] else 1,
                    s["data_size"] or 0,
                    s["bit_rate"] or 0,
                ),
                reverse=True,
            )
            for idx, stream in enumerate(sorted_streams[:8]):
                play_url = stream["primary"]
                extra_dl = clean_downloads if idx == 0 else []
                fallbacks = tuple(
                    u
                    for u in dict.fromkeys((*stream["fallbacks"], *extra_dl))
                    if u != play_url
                )
                sw, sh = stream["width"], stream["height"]
                ratio_match = re.search(r"(?:[?&])ratio=([^&]+)", play_url)
                resolution = (
                    ratio_match.group(1)
                    if ratio_match
                    else f"{sw}×{sh}"
                    if sw and sh
                    else None
                )
                quality_tag = (
                    f"{min(sw, sh)}p"
                    if sw and sh
                    else ratio_match.group(1)
                    if ratio_match
                    else None
                )
                codec_tag = "H.265" if stream["is_h265"] else "H.264"
                label_parts = [part for part in (quality_tag, "无水印 MP4", codec_tag) if part]
                if stream["fps"] and stream["fps"] > 30:
                    label_parts.insert(1, f"{stream['fps']:g}fps")
                option_id = (
                    "video:douyin-share" if idx == 0 else f"video:douyin-share:{idx + 1}"
                )
                option = MediaOption(
                    id=option_id,
                    kind=AssetKind.VIDEO,
                    label=" · ".join(label_parts),
                    extension="mp4",
                    resolution=resolution,
                    fps=stream["fps"],
                    bitrate_kbps=(stream["bit_rate"] // 1000 if stream["bit_rate"] else None),
                    filesize=stream["data_size"],
                    filesize_label=_human_bytes(stream["data_size"]),
                )
                specs[option.id] = DownloadSpec(
                    option=option,
                    direct_url=play_url,
                    fallback_urls=fallbacks,
                    headers=douyin_headers,
                )

        # LivePhoto videos attached to individual gallery images
        if gallery:
            for index, image in enumerate(images, start=1):
                if not isinstance(image, dict):
                    continue
                img_video = image.get("video")
                if not isinstance(img_video, dict):
                    continue
                live_url, live_fallbacks = _select_douyin_play_urls(
                    img_video.get("play_addr")
                )
                if live_url and not urlparse(live_url).path.lower().endswith(".mp3"):
                    live_opt = MediaOption(
                        id=f"video:live:{index}",
                        kind=AssetKind.VIDEO,
                        label=f"实况视频 {index} · 无水印 MP4",
                        extension="mp4",
                    )
                    specs[live_opt.id] = DownloadSpec(
                        option=live_opt,
                        direct_url=live_url,
                        fallback_urls=live_fallbacks,
                        headers=douyin_headers,
                    )

        # Direct audio / BGM track when provided by Douyin
        music = item.get("music") if isinstance(item.get("music"), dict) else {}
        audio_urls = urls_for(music.get("play_url"), "url_list")
        if not audio_urls and gallery:
            play_addr = video.get("play_addr") if isinstance(video.get("play_addr"), dict) else {}
            candidate_audio: list[str] = []
            uri = str(play_addr.get("uri") or "").strip()
            if uri.startswith(("https://", "http://")):
                candidate_audio.append(uri)
            for candidate in urls_for(play_addr, "url_list"):
                candidate_audio.append(candidate)
                embedded = str(
                    (parse_qs(urlparse(candidate).query).get("video_id") or [""])[0]
                ).strip()
                if embedded.startswith(("https://", "http://")):
                    candidate_audio.append(embedded)
            audio_urls = list(
                dict.fromkeys(
                    u
                    for u in candidate_audio
                    if urlparse(u).path.lower().endswith((".mp3", ".m4a", ".aac", ".ogg", ".wav"))
                )
            )
        if audio_urls:
            audio_ext = urlparse(audio_urls[0]).path.rsplit(".", 1)[-1].lower()
            if audio_ext not in {"mp3", "m4a", "aac", "ogg", "wav"}:
                audio_ext = "mp3"
            music_title = str(music.get("title") or "").strip()
            audio_label = (
                f"原声音乐 · {music_title[:24]} ({audio_ext.upper()})"
                if music_title
                else f"原声音乐 · {audio_ext.upper()}"
            )
            audio_opt = MediaOption(
                id="audio:douyin-music",
                kind=AssetKind.AUDIO,
                label=audio_label,
                extension=audio_ext,
            )
            specs[audio_opt.id] = DownloadSpec(
                option=audio_opt,
                direct_url=audio_urls[0],
                fallback_urls=tuple(audio_urls[1:]),
                headers=douyin_headers,
            )

        image_sources: list[tuple[str, str, tuple[str, ...]]] = []
        cover_urls = urls_for(video.get("origin_cover"), "url_list") or urls_for(
            video.get("cover"), "url_list"
        )
        cover_url = cover_urls[0] if cover_urls else None
        if cover_url and specs and not images:
            image_sources.append(("cover", cover_url, tuple(cover_urls[1:])))
        for index, image in enumerate(images, start=1):
            raw_urls = urls_for(image, "url_list", "download_url_list")
            if raw_urls:
                clean_urls = [
                    u for u in raw_urls if "-water:" not in u and "watermark=1" not in u
                ]
                pool = clean_urls or raw_urls
                preferred = [
                    u
                    for u in pool
                    if urlparse(u).path.rsplit(".", 1)[-1].lower() in {"jpeg", "jpg", "png"}
                ]
                ordered = preferred + [u for u in pool if u not in preferred]
                cover_url = cover_url or ordered[0]
                image_sources.append((str(index), ordered[0], tuple(ordered[1:])))
        for label, image_url, img_fallbacks in image_sources:
            extension = urlparse(image_url).path.rsplit(".", 1)[-1].lower()
            if extension not in {"jpg", "jpeg", "png", "webp", "avif"}:
                extension = "jpg"
            option = MediaOption(
                id=f"image:{label}",
                kind=AssetKind.IMAGE,
                label="最高质量封面" if label == "cover" else f"图片 {label}",
                extension=extension,
                preview_url=image_url,
            )
            specs[option.id] = DownloadSpec(
                option=option,
                direct_url=image_url,
                fallback_urls=img_fallbacks,
                headers=douyin_headers,
            )
        if not specs:
            raise ValueError("匿名分享页没有返回视频或图片地址")

        author = item.get("author") if isinstance(item.get("author"), dict) else {}
        title = str(item.get("desc") or "").strip() or f"抖音作品 {video_id}"
        media = MediaInfo(
            media_id=media_id,
            source_url=f"https://www.douyin.com/{'note' if gallery else 'video'}/{video_id}",
            title=title,
            creator=str(author.get("nickname") or "").strip() or None,
            platform="Douyin",
            duration_seconds=(_as_int(video.get("duration")) or 0) // 1000 or None,
            thumbnail_url=cover_url,
            preview_image_urls=previews,
            options=[spec.option for spec in specs.values()],
            warnings=["媒体来自抖音匿名分享页（已优先选取无水印高清源）。"],
        )
        return ResolvedEntry(media=media, specs=specs, created_at=time.time())

    def _resolve_direct_url(self, url: str) -> ResolvedEntry | None:
        path = urlparse(url).path
        extension = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        image_extensions = {"jpg", "jpeg", "png", "webp", "avif", "gif"}
        video_extensions = {"mp4", "webm", "mov", "m4v", "mkv", "avi"}
        audio_extensions = {"mp3", "m4a", "aac", "ogg", "opus", "wav", "flac"}
        if extension in image_extensions:
            kind = AssetKind.IMAGE
            label = f"原始图片 · {extension.upper()}"
        elif extension in video_extensions:
            kind = AssetKind.VIDEO
            label = f"原始视频 · {extension.upper()}"
        elif extension in audio_extensions:
            kind = AssetKind.AUDIO
            label = f"原始音频 · {extension.upper()}"
        else:
            return None

        media_id = uuid.uuid4().hex
        option = MediaOption(
            id=f"{kind.value}:direct",
            kind=kind,
            label=label,
            extension=extension,
            preview_url=url if kind == AssetKind.IMAGE else None,
        )
        title = path.rsplit("/", 1)[-1].rsplit(".", 1)[0] or "直接媒体"
        spec = DownloadSpec(option=option, direct_url=url)
        media = MediaInfo(
            media_id=media_id,
            source_url=url,
            title=title,
            platform=urlparse(url).hostname or "直接链接",
            thumbnail_url=url if kind == AssetKind.IMAGE else None,
            options=[option],
        )
        return ResolvedEntry(
            media=media,
            specs={option.id: spec},
            created_at=time.time(),
        )

    def get(self, media_id: str) -> ResolvedEntry | None:
        self._prune()
        with self._cache_lock:
            return self._cache.get(media_id)

    def _get_by_source(self, source_cache_key: str) -> ResolvedEntry | None:
        with self._cache_lock:
            media_id = self._source_cache.get(source_cache_key)
            if not media_id:
                return None
            entry = self._cache.get(media_id)
            if entry is None:
                self._source_cache.pop(source_cache_key, None)
            return entry

    def _store(self, entry: ResolvedEntry, source_cache_key: str | None = None) -> None:
        with self._cache_lock:
            if len(self._cache) >= 128:
                oldest = min(self._cache, key=lambda key: self._cache[key].created_at)
                self._cache.pop(oldest, None)
                self._source_cache = {
                    key: value
                    for key, value in self._source_cache.items()
                    if value != oldest
                }
            self._cache[entry.media.media_id] = entry
            if source_cache_key:
                self._source_cache[source_cache_key] = entry.media.media_id

    def _base_ytdlp_options(self, cookie_file: str | None = None) -> dict[str, Any]:
        if self._settings.ffmpeg_location:
            tool_dir = (
                self._settings.ffmpeg_location
                if self._settings.ffmpeg_location.is_dir()
                else self._settings.ffmpeg_location.parent
            )
            tool_dir_str = str(tool_dir)
            current_path = os.environ.get("PATH", "")
            if tool_dir_str and tool_dir_str not in current_path.split(os.pathsep):
                os.environ["PATH"] = (
                    f"{tool_dir_str}{os.pathsep}{current_path}"
                    if current_path
                    else tool_dir_str
                )
        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "socket_timeout": 20,
            "retries": 4,
            "extractor_retries": 4,
        }
        if cookie_file:
            options["cookiefile"] = cookie_file
        return options

    def _resolve_with_ytdlp(
        self,
        url: str,
        cookie_header: str | None = None,
        cookie_site: str | None = None,
    ) -> ResolvedEntry:
        cookie_context = (
            temporary_netscape_cookie_file(cookie_header)
            if cookie_site == "netscape"
            else temporary_douyin_cookie_file(cookie_header)
            if cookie_site == "douyin"
            else temporary_bilibili_cookie_file(cookie_header)
        )
        with cookie_context as cookie_file:
            max_attempts = 3 if _is_tiktok_url(url) else 1
            raw_info = None
            for attempt in range(max_attempts):
                try:
                    with SafeYoutubeDL(
                        self._base_ytdlp_options(cookie_file),
                        allow_fake_ip_dns=self._settings.allow_fake_ip_dns,
                    ) as ydl:
                        raw_info = ydl.extract_info(url, download=False)
                    break
                except yt_dlp.utils.DownloadError as exc:
                    if (
                        attempt < max_attempts - 1
                        and "403" in str(exc)
                        and "tiktok" in str(exc).lower()
                    ):
                        time.sleep(0.4 * (attempt + 1))
                        continue
                    raise

        if not raw_info:
            raise yt_dlp.utils.DownloadError("解析器未返回媒体信息")

        warnings: list[str] = []
        info = raw_info
        entries = raw_info.get("entries") if isinstance(raw_info, dict) else None
        collection_entries = [item for item in entries or [] if item]
        if entries:
            first = next((item for item in collection_entries if item), None)
            if not first:
                raise yt_dlp.utils.DownloadError("合集内没有可解析项目")
            info = first
            warnings.append("检测到合集链接，当前任务只处理第一项。")

        formats = list(info.get("formats") or [])
        if not formats and not info.get("url"):
            raise yt_dlp.utils.DownloadError("没有找到可下载的视频或音频格式")

        media_id = uuid.uuid4().hex
        specs: dict[str, DownloadSpec] = {}
        video_candidates: dict[tuple[Any, ...], dict[str, Any]] = {}
        audio_formats = [
            item
            for item in formats
            if _format_audio_state(item) is True and not _format_has_video(item)
        ]
        has_separate_audio = bool(audio_formats)

        def format_has_audio(item: dict[str, Any]) -> bool:
            state = _format_audio_state(item)
            if state is not None:
                return state
            # Some extractors omit both codec fields for a muxed public MP4/HLS.
            # If they also expose a dedicated audio-only stream, keep unknown
            # video formats mergeable instead of silently producing no audio.
            return _format_has_video(item) and not has_separate_audio

        for item in formats:
            if not item.get("format_id") or not _format_has_video(item):
                continue
            extension = str(item.get("ext") or "mp4").lower()
            video_codec = str(item.get("vcodec") or "unknown").lower()
            if (
                extension in {"jpg", "jpeg", "png", "webp", "mhtml"}
                or video_codec == "images"
                or "storyboard" in str(item.get("format_id") or "").lower()
            ):
                continue
            height = _as_int(item.get("height"))
            width = _as_int(item.get("width"))
            fps = _as_float(item.get("fps"))
            has_audio = format_has_audio(item)
            dynamic_range = str(item.get("dynamic_range") or "SDR")
            key = (
                height,
                width,
                round(fps or 0),
                extension,
                video_codec,
                has_audio,
                dynamic_range,
            )
            score = (
                _as_int(item.get("filesize") or item.get("filesize_approx")) or 0,
                _as_float(item.get("tbr")) or 0,
            )
            current = video_candidates.get(key)
            current_score = (
                (
                    _as_int(current.get("filesize") or current.get("filesize_approx"))
                    or 0,
                    _as_float(current.get("tbr")) or 0,
                )
                if current
                else (-1, -1)
            )
            if score >= current_score:
                video_candidates[key] = item

        sorted_videos = sorted(
            video_candidates.values(),
            key=lambda item: (
                _as_int(item.get("height")) or 0,
                _as_float(item.get("fps")) or 0,
                _as_float(item.get("tbr")) or 0,
            ),
            reverse=True,
        )[:30]

        for item in sorted_videos:
            format_id = str(item["format_id"])
            height = _as_int(item.get("height"))
            width = _as_int(item.get("width"))
            fps = _as_float(item.get("fps"))
            extension = str(item.get("ext") or "mp4").lower()
            video_codec = str(item.get("vcodec") or "unknown").split(".", 1)[0].upper()
            has_audio = format_has_audio(item)
            size = _as_int(item.get("filesize") or item.get("filesize_approx"))
            resolution = (
                f"{width}×{height}"
                if width and height
                else f"{height}p"
                if height
                else None
            )
            label_parts = [
                f"{height}p" if height else str(item.get("format_note") or "视频")
            ]
            if fps and fps > 30:
                label_parts.append(f"{fps:g}fps")
            if str(item.get("dynamic_range") or "SDR") != "SDR":
                label_parts.append(str(item["dynamic_range"]))
            label_parts.append(extension.upper())
            label_parts.append(video_codec)
            label_parts.append("音画合一" if has_audio else "自动合并音频")
            option = MediaOption(
                id=f"video:{format_id}",
                kind=AssetKind.VIDEO,
                label=" · ".join(label_parts),
                extension=extension,
                resolution=resolution,
                fps=fps,
                filesize=size,
                filesize_label=_human_bytes(size),
                requires_merge=not has_audio,
            )
            if has_audio:
                selector = format_id
            elif extension in {"mp4", "m4v", "mov"}:
                selector = f"{format_id}+bestaudio[ext=m4a]/{format_id}+bestaudio/best"
            else:
                selector = f"{format_id}+bestaudio/best"
            specs[option.id] = DownloadSpec(
                option=option,
                selector=selector,
            )

        direct_url = info.get("url") if not formats else None
        direct_extension = str(info.get("ext") or "").lower()
        image_extensions = {"jpg", "jpeg", "png", "webp", "avif", "gif"}
        if direct_url and direct_extension in image_extensions:
            option = MediaOption(
                id="image:source",
                kind=AssetKind.IMAGE,
                label=f"原始图片 · {direct_extension.upper()}",
                extension=direct_extension,
                preview_url=str(direct_url),
            )
            specs[option.id] = DownloadSpec(
                option=option,
                direct_url=str(direct_url),
                headers=_direct_headers(
                    info.get("http_headers"), str(direct_url), url, cookie_header
                ),
            )
        elif direct_url and not sorted_videos:
            extension = direct_extension or "mp4"
            option = MediaOption(
                id="video:direct",
                kind=AssetKind.VIDEO,
                label=f"网页原始视频 · {extension.upper()}",
                extension=extension,
            )
            specs[option.id] = DownloadSpec(
                option=option,
                direct_url=str(direct_url),
                headers=_direct_headers(
                    info.get("http_headers"), str(direct_url), url, cookie_header
                ),
            )

        for index, item in enumerate(collection_entries, start=1):
            item_url = item.get("url")
            item_extension = str(item.get("ext") or "").lower()
            if not item_url or item_extension not in image_extensions:
                continue
            option_id = f"image:collection:{index}"
            if option_id in specs:
                continue
            option = MediaOption(
                id=option_id,
                kind=AssetKind.IMAGE,
                label=f"图集图片 {index} · {item_extension.upper()}",
                extension=item_extension,
                preview_url=str(item_url),
            )
            specs[option.id] = DownloadSpec(
                option=option,
                direct_url=str(item_url),
                headers=_direct_headers(
                    item.get("http_headers") or info.get("http_headers"),
                    str(item_url),
                    url,
                    cookie_header,
                ),
            )

        has_audio = (
            bool(audio_formats)
            or any(format_has_audio(item) for item in formats)
            or (
                bool(direct_url)
                and direct_extension not in image_extensions
                and str(info.get("acodec") or "").lower() != "none"
            )
        )
        if has_audio:
            best_audio_format = max(
                audio_formats,
                key=lambda item: (
                    _as_float(item.get("abr")) or 0,
                    _as_float(item.get("tbr")) or 0,
                ),
                default=info,
            )
            best_audio_extension = str(best_audio_format.get("ext") or "m4a").lower()
            audio_presets = []
            if audio_formats:
                audio_presets.append(
                    (
                        "audio:best",
                        f"最佳原始音频 · {best_audio_extension.upper()}",
                        best_audio_extension,
                        None,
                        None,
                    )
                )
            audio_presets.extend(
                (
                    ("audio:mp3:320", "MP3 · 320 kbps", "mp3", "mp3", "320"),
                    ("audio:mp3:192", "MP3 · 192 kbps", "mp3", "mp3", "192"),
                    ("audio:m4a:256", "M4A · 256 kbps", "m4a", "m4a", "256"),
                )
            )
            for option_id, label, extension, codec, quality in audio_presets:
                bitrate = _as_int(quality)
                option = MediaOption(
                    id=option_id,
                    kind=AssetKind.AUDIO,
                    label=label,
                    extension=extension,
                    bitrate_kbps=bitrate,
                )
                specs[option.id] = DownloadSpec(
                    option=option,
                    selector="bestaudio/best",
                    preferred_codec=codec,
                    preferred_quality=quality,
                    headers=_direct_headers(
                        best_audio_format.get("http_headers")
                        or info.get("http_headers"),
                        str(best_audio_format.get("url") or url),
                        url,
                        cookie_header,
                    ),
                )

        thumbnail = info.get("thumbnail")
        if not thumbnail:
            thumbnail_items = [
                item for item in info.get("thumbnails") or [] if item.get("url")
            ]
            if thumbnail_items:
                thumbnail = thumbnail_items[-1]["url"]
        if thumbnail:
            extension = str(thumbnail).split("?", 1)[0].rsplit(".", 1)[-1].lower()
            if extension not in {"jpg", "jpeg", "png", "webp", "avif"}:
                extension = "jpg"
            cover = MediaOption(
                id="image:cover",
                kind=AssetKind.IMAGE,
                label=f"最高质量封面 · {extension.upper()}",
                extension=extension,
                preview_url=str(thumbnail),
            )
            specs[cover.id] = DownloadSpec(
                option=cover,
                direct_url=str(thumbnail),
                headers=_direct_headers(
                    info.get("http_headers"), str(thumbnail), url, cookie_header
                ),
            )

        if not specs:
            raise yt_dlp.utils.DownloadError("没有找到可下载资源")

        if cookie_header:
            for spec in specs.values():
                spec.cookie_header = cookie_header
                spec.cookie_site = cookie_site
            warnings.insert(
                0,
                "已使用当前设备导入的站点 Cookie 进行解析。"
                if cookie_site == "netscape"
                else "已使用当前设备加密保存的抖音登录会话。"
                if cookie_site == "douyin"
                else "已使用本机B站登录会话请求账号可见的最高画质。",
            )

        media = MediaInfo(
            media_id=media_id,
            source_url=str(info.get("webpage_url") or url),
            title=str(info.get("title") or "未命名媒体"),
            creator=info.get("uploader") or info.get("creator") or info.get("channel"),
            platform=str(
                info.get("extractor_key") or info.get("extractor") or "通用解析"
            ),
            duration_seconds=_as_int(info.get("duration")),
            thumbnail_url=str(thumbnail) if thumbnail else None,
            options=[spec.option for spec in specs.values()],
            warnings=warnings,
        )
        return ResolvedEntry(media=media, specs=specs, created_at=time.time())

    def _resolve_x_post(self, url: str, post_id: str) -> ResolvedEntry | None:
        def check_redirect(target: str) -> None:
            if x_public_media.status_id(target) != post_id:
                raise yt_dlp.utils.DownloadError("X 未返回该帖子，可能已删除或需要登录。")

        with httpx.Client(timeout=12, trust_env=False) as client:
            with stream_public_response(
                client, "GET", x_public_media.page_url(url),
                allow_fake_ip_dns=self._settings.allow_fake_ip_dns,
                max_redirects=self._settings.max_redirects, redirect_validator=check_redirect,
                headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"},
            ) as response:
                response.raise_for_status()
                html = read_limited(response, self._settings.max_html_bytes).decode("utf-8", errors="replace")
        post = x_public_media.parse_post(html, post_id)
        if post is None or (not post["assets"] and post.get("fallback_video")):
            return None
        if not post["assets"]:
            raise yt_dlp.utils.DownloadError("该 X 帖子没有可公开下载的视频或图片。")
        specs: dict[str, DownloadSpec] = {}
        for i, asset in enumerate(post["assets"], 1):
            preview = asset["preview_url"]
            if asset["kind"] == "image":
                option = MediaOption(id=f"image:{i}", kind=AssetKind.IMAGE, label=f"图片 {i}",
                                     extension=asset["extension"], preview_url=preview)
                specs[option.id] = DownloadSpec(option=option, direct_url=asset["url"])
                continue
            for j, variant in enumerate(asset["variants"], 1):
                size = f'{variant["width"]}x{variant["height"]}' if variant["width"] else None
                option = MediaOption(
                    id=f"video:{i}:{j}", kind=AssetKind.VIDEO, extension="mp4",
                    label=f"视频 {i} · {size or 'MP4'}", resolution=size,
                    bitrate_kbps=variant["bitrate_kbps"], preview_url=preview,
                )
                specs[option.id] = DownloadSpec(option=option, direct_url=variant["url"])
            if preview:
                ext = urlparse(preview).path.rpartition(".")[2].lower()
                if ext in {"jpg", "jpeg", "png", "webp"}:
                    option = MediaOption(id=f"image:cover:{i}", kind=AssetKind.IMAGE,
                                         label=f"视频 {i} 封面", extension=ext, preview_url=preview)
                    specs[option.id] = DownloadSpec(option=option, direct_url=preview)
            if not asset["animated"]:
                for ext, codec, kbps in [("mp3", "mp3", 320), ("mp3", "mp3", 192), ("m4a", "m4a", 256)]:
                    option = MediaOption(id=f"audio:{i}:{ext}:{kbps}", kind=AssetKind.AUDIO,
                                         label=f"视频 {i} 音频 · {ext.upper()} {kbps} kbps",
                                         extension=ext, bitrate_kbps=kbps)
                    specs[option.id] = DownloadSpec(option=option, selector="best",
                                                    preferred_codec=codec, preferred_quality=str(kbps),
                                                    extractor_source_url=asset["url"])
        first = post["assets"][0]
        return ResolvedEntry(media=MediaInfo(
            media_id=uuid.uuid4().hex, source_url=x_public_media.page_url(url),
            title=post["title"], creator=post["creator"], platform="X / Twitter",
            thumbnail_url=first["preview_url"], duration_seconds=first.get("duration_seconds"),
            options=[spec.option for spec in specs.values()],
        ), specs=specs, created_at=time.time())

    def _resolve_open_graph(self, url: str, extractor_error: str) -> ResolvedEntry:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
            )
        }
        with httpx.Client(
            headers=headers,
            timeout=20,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            with stream_public_response(
                client,
                "GET",
                url,
                allow_fake_ip_dns=self._settings.allow_fake_ip_dns,
                max_redirects=self._settings.max_redirects,
            ) as response:
                response.raise_for_status()
                page_url = str(response.url)
                encoding = response.encoding or "utf-8"
                page_text = read_limited(
                    response, self._settings.max_html_bytes
                ).decode(encoding, errors="replace")
        soup = BeautifulSoup(page_text, "html.parser")

        def meta_value(*keys: str) -> str | None:
            for key in keys:
                tag = soup.find("meta", attrs={"property": key}) or soup.find(
                    "meta", attrs={"name": key}
                )
                if tag and tag.get("content"):
                    return str(tag["content"])
            return None

        title = meta_value("og:title", "twitter:title")
        if not title and soup.title and soup.title.string:
            title = soup.title.string.strip()
        platform = (
            meta_value("og:site_name") or urlparse(page_url).hostname or "通用网页"
        )
        image_urls: list[str] = []
        for tag in soup.find_all("meta"):
            key = tag.get("property") or tag.get("name")
            if key in {"og:image", "og:image:url", "twitter:image"} and tag.get(
                "content"
            ):
                candidate = urljoin(page_url, str(tag["content"]))
                if candidate not in image_urls:
                    image_urls.append(candidate)
        video_url = meta_value("og:video", "og:video:url", "twitter:player:stream")
        if video_url:
            video_url = urljoin(page_url, video_url)
        audio_url = meta_value("og:audio", "og:audio:url")
        if audio_url:
            audio_url = urljoin(page_url, audio_url)
        video_urls = [video_url] if video_url else []
        audio_urls = [audio_url] if audio_url else []
        for tag in soup.find_all(["video", "audio", "source"]):
            candidate = tag.get("src") or tag.get("data-src")
            if not candidate:
                continue
            absolute = urljoin(page_url, str(candidate))
            mime = str(tag.get("type") or "").lower()
            extension = urlparse(absolute).path.rsplit(".", 1)[-1].lower()
            if (
                tag.name == "audio"
                or mime.startswith("audio/")
                or extension in {"mp3", "m4a", "aac", "ogg", "opus", "wav", "flac"}
            ):
                if absolute not in audio_urls:
                    audio_urls.append(absolute)
            elif absolute not in video_urls:
                video_urls.append(absolute)

        media_id = uuid.uuid4().hex
        specs: dict[str, DownloadSpec] = {}
        for index, video_url in enumerate(video_urls[:20], start=1):
            try:
                validate_public_url(video_url, self._settings.allow_fake_ip_dns)
            except ValueError:
                continue
            extension = video_url.split("?", 1)[0].rsplit(".", 1)[-1].lower()
            if extension not in {"mp4", "webm", "mov", "m4v"}:
                extension = "mp4"
            option = MediaOption(
                id=f"video:direct:{index}",
                kind=AssetKind.VIDEO,
                label=f"网页原始视频 · {extension.upper()}",
                extension=extension,
            )
            specs[option.id] = DownloadSpec(
                option=option,
                direct_url=video_url,
                headers={"Referer": page_url},
            )
        for index, audio_url in enumerate(audio_urls[:20], start=1):
            try:
                validate_public_url(audio_url, self._settings.allow_fake_ip_dns)
            except ValueError:
                continue
            extension = audio_url.split("?", 1)[0].rsplit(".", 1)[-1].lower()
            if extension not in {"mp3", "m4a", "aac", "ogg", "opus", "wav", "flac"}:
                extension = "m4a"
            option = MediaOption(
                id=f"audio:direct:{index}",
                kind=AssetKind.AUDIO,
                label=f"网页原始音频 · {extension.upper()}",
                extension=extension,
            )
            specs[option.id] = DownloadSpec(
                option=option,
                direct_url=audio_url,
                headers={"Referer": page_url},
            )
        for index, image_url in enumerate(image_urls[:20], start=1):
            try:
                validate_public_url(image_url, self._settings.allow_fake_ip_dns)
            except ValueError:
                continue
            extension = image_url.split("?", 1)[0].rsplit(".", 1)[-1].lower()
            if extension not in {"jpg", "jpeg", "png", "webp", "avif"}:
                extension = "jpg"
            option = MediaOption(
                id=f"image:{index}",
                kind=AssetKind.IMAGE,
                label=f"图片 {index} · {extension.upper()}",
                extension=extension,
                preview_url=image_url,
            )
            specs[option.id] = DownloadSpec(
                option=option,
                direct_url=image_url,
                headers={"Referer": page_url},
            )

        if not specs:
            message = clean_ytdlp_error(extractor_error)
            raise yt_dlp.utils.DownloadError(
                f"该页面暂未发现公开媒体资源：{message[:240]}"
            )

        media = MediaInfo(
            media_id=media_id,
            source_url=page_url,
            title=title or "未命名网页媒体",
            platform=platform,
            thumbnail_url=next(
                (
                    spec.direct_url
                    for spec in specs.values()
                    if spec.option.kind == AssetKind.IMAGE and spec.direct_url
                ),
                None,
            ),
            options=[spec.option for spec in specs.values()],
            warnings=["站点专用解析器不可用，已使用通用网页媒体解析。"],
        )
        return ResolvedEntry(media=media, specs=specs, created_at=time.time())

    def _prune(self) -> None:
        cutoff = time.time() - self._settings.cache_ttl_seconds
        with self._cache_lock:
            expired = [
                key for key, value in self._cache.items() if value.created_at < cutoff
            ]
            for key in expired:
                self._cache.pop(key, None)
            if expired:
                expired_ids = set(expired)
                self._source_cache = {
                    key: value
                    for key, value in self._source_cache.items()
                    if value not in expired_ids
                }

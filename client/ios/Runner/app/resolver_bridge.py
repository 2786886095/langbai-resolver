from __future__ import annotations

import contextlib
import http.cookiejar
import json
import os
import re
import ssl
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import certifi
import yt_dlp

import x_public_media

from media_url_utils import (
    is_obvious_text_media_error,
    normalize_douyin_play_url,
    should_expose_douyin_video,
)


_CACHE: dict[str, dict[str, Any]] = {}
_IESDOUYIN_TTWID: tuple[str, float] | None = None
_IESDOUYIN_TTWID_TTL_SECONDS = 1200.0
_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "avif", "gif"}
_AUDIO_EXTENSIONS = {"mp3", "m4a", "aac", "ogg", "opus", "wav", "flac"}
_IOS_VIDEO_EXTENSIONS = {"mp4", "m4v", "mov"}
_IOS_VIDEO_CODECS = ("avc1", "h264", "hevc", "h265")
_SAFE_HTTP_HEADERS = {
    "user-agent": "User-Agent",
    "referer": "Referer",
    "origin": "Origin",
    "accept": "Accept",
    "accept-language": "Accept-Language",
    "range": "Range",
}
_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1"
)
_YTDLP_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) "
    "AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
)
_HTTP_URL_RE = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
_TRAILING_SHARE_PUNCTUATION = ")]}>，。！？；：、"
_KUAISHOU_HOSTS = {"kuaishou.com", "chenzhongtech.com", "gifshow.com"}
_MAX_HTML_BYTES = 8 * 1024 * 1024
_MAX_DOWNLOAD_BYTES = 8 * 1024 * 1024 * 1024
_CA_BUNDLE = certifi.where()
os.environ["SSL_CERT_FILE"] = _CA_BUNDLE
os.environ["REQUESTS_CA_BUNDLE"] = _CA_BUNDLE
_SSL_CONTEXT = ssl.create_default_context(cafile=_CA_BUNDLE)
_BILIBILI_COOKIE_NAMES = {
    "SESSDATA",
    "bili_jct",
    "DedeUserID",
    "DedeUserID__ckMd5",
    "sid",
    "bili_ticket",
    "bili_ticket_expires",
}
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


def _text(value: object) -> str | None:
    if value is None:
        return None
    result = str(value).strip()
    return result or None


def _extract_http_url(value: str) -> str | None:
    match = _HTTP_URL_RE.search(value.strip())
    return match.group(0).rstrip(_TRAILING_SHARE_PUNCTUATION) if match else None


def _read_limited_html(response: Any) -> str:
    payload = response.read(_MAX_HTML_BYTES + 1)
    if len(payload) > _MAX_HTML_BYTES:
        raise RuntimeError("页面响应体超过 8 MB 安全上限")
    return payload.decode("utf-8", "replace")


def _is_bilibili_url(value: str) -> bool:
    host = (urllib.parse.urlparse(value).hostname or "").lower()
    return host in {"bilibili.com", "b23.tv"} or host.endswith(".bilibili.com")


def _may_send_bilibili_cookie(source_url: str, target_url: str) -> bool:
    if not _is_bilibili_url(source_url):
        return False
    host = (urllib.parse.urlparse(target_url).hostname or "").lower()
    return host == "bilibili.com" or host.endswith(".bilibili.com")


def _safe_http_headers(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, str] = {}
    for raw_name, raw_value in value.items():
        name = _SAFE_HTTP_HEADERS.get(str(raw_name).lower())
        header_value = str(raw_value).strip()
        if (
            name
            and header_value
            and "\r" not in header_value
            and "\n" not in header_value
        ):
            result[name] = header_value[:2048]
    return result


def _ios_video_compatible(item: dict[str, Any]) -> bool:
    extension = str(item.get("ext") or "").lower()
    codec = str(item.get("vcodec") or "").lower()
    return extension in _IOS_VIDEO_EXTENSIONS and codec.startswith(_IOS_VIDEO_CODECS)


def _normalize_bilibili_url(value: str) -> str:
    parsed = urllib.parse.urlparse(value)
    if (parsed.hostname or "").lower() in {"m.bilibili.com", "bilibili.com"}:
        return urllib.parse.urlunparse(parsed._replace(netloc="www.bilibili.com"))
    return value


def _clean_bilibili_cookie(value: object, url: str) -> str | None:
    raw = _text(value)
    if not raw or not _is_bilibili_url(url) or "\r" in raw or "\n" in raw:
        return None
    pairs = []
    for item in raw.split(";"):
        name, separator, content = item.strip().partition("=")
        if separator and name in _BILIBILI_COOKIE_NAMES and content:
            pairs.append(f"{name}={content}")
    return "; ".join(pairs) if any(x.startswith("SESSDATA=") for x in pairs) else None


def _clean_douyin_cookie(value: object, url: str) -> str | None:
    raw = _text(value)
    if not raw or not _is_douyin_url(url) or "\r" in raw or "\n" in raw:
        return None
    pairs: list[str] = []
    authenticated = False
    total = 0
    for item in raw.split(";"):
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
def _temporary_bilibili_cookie_file(cookie_header: str | None):
    if not cookie_header:
        yield None
        return
    descriptor, path = tempfile.mkstemp(prefix="langbai-bilibili-", suffix=".txt")
    os.close(descriptor)
    try:
        lines = ["# Netscape HTTP Cookie File"]
        expires = 4_102_444_800
        for item in cookie_header.split(";"):
            name, separator, content = item.strip().partition("=")
            if separator and name in _BILIBILI_COOKIE_NAMES:
                lines.append(
                    f".bilibili.com\tTRUE\t/\tTRUE\t{expires}\t{name}\t{content}"
                )
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


@contextlib.contextmanager
def _temporary_douyin_cookie_file(cookie_header: str | None):
    if not cookie_header:
        yield None
        return
    descriptor, path = tempfile.mkstemp(prefix="langbai-douyin-", suffix=".txt")
    os.close(descriptor)
    try:
        lines = ["# Netscape HTTP Cookie File"]
        expires = 4_102_444_800
        for item in cookie_header.split(";"):
            name, separator, content = item.strip().partition("=")
            if separator and _SAFE_COOKIE_NAME_RE.fullmatch(name) and content:
                lines.append(
                    f".douyin.com\tTRUE\t/\tTRUE\t{expires}\t{name}\t{content}"
                )
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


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


def _clean_netscape_cookies(value: object, url: str) -> str | None:
    raw = _text(value)
    if not raw:
        return None
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host:
        return None
    allowed = next(
        (
            group
            for group in _NETSCAPE_COMPANION_GROUPS
            if any(host == d or host.endswith(f".{d}") for d in group)
        ),
        tuple(
            {host, ".".join(host.split(".")[-2:])}
            if len(host.split(".")) >= 2
            else {host}
        ),
    )
    kept = ["# Netscape HTTP Cookie File"]
    total = len(kept[0])
    for raw_line in raw.splitlines():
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
        domain = fields[0].strip().lower()
        name = fields[5].strip()
        content = fields[6].strip()
        if (
            not domain
            or not _SAFE_COOKIE_NAME_RE.fullmatch(name)
            or not content
            or len(content) > 4096
            or "\r" in content
            or "\n" in content
        ):
            continue
        bare = domain.lstrip(".")
        if not any(bare == a or bare.endswith(f".{a}") for a in allowed):
            continue
        flag = "TRUE" if fields[1].strip().upper() == "TRUE" else "FALSE"
        path = fields[2].strip() if fields[2].strip().startswith("/") else "/"
        secure = "TRUE" if fields[3].strip().upper() == "TRUE" else "FALSE"
        expires = fields[4].strip() if fields[4].strip().isdigit() else "0"
        prefix = "#HttpOnly_" if http_only else ""
        formatted = f"{prefix}{domain}\t{flag}\t{path}\t{secure}\t{expires}\t{name}\t{content}"
        if total + len(formatted) + 1 > 200_000:
            break
        kept.append(formatted)
        total += len(formatted) + 1
    return "\n".join(kept) + "\n" if len(kept) > 1 else None


@contextlib.contextmanager
def _temporary_netscape_cookie_file(cookie_text: str | None):
    if not cookie_text:
        yield None
        return
    descriptor, path = tempfile.mkstemp(prefix="langbai-cookies-", suffix=".txt")
    os.close(descriptor)
    try:
        Path(path).write_text(cookie_text, encoding="utf-8")
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def _integer(value: object) -> int | None:
    try:
        result = int(float(value))
        return result if result > 0 else None
    except (TypeError, ValueError):
        return None


def _number(value: object) -> float | None:
    try:
        result = float(value)
        return result if result > 0 else None
    except (TypeError, ValueError):
        return None


def _human_bytes(value: int | None) -> str | None:
    if not value:
        return None
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return None


def _option(
    option_id: str,
    kind: str,
    label: str,
    extension: str,
    *,
    resolution: str | None = None,
    bitrate: int | None = None,
    fps: float | None = None,
    filesize: int | None = None,
    requires_merge: bool = False,
    preview_url: str | None = None,
) -> dict[str, object]:
    return {
        "id": option_id,
        "kind": kind,
        "label": label,
        "extension": extension,
        "resolution": resolution,
        "bitrate_kbps": bitrate,
        "fps": fps,
        "filesize": filesize,
        "filesize_label": _human_bytes(filesize),
        "requires_merge": requires_merge,
        "preview_url": preview_url,
    }


def _base_options(cookie_file: str | None = None) -> dict[str, Any]:
    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 1,
        "extractor_retries": 1,
        "http_headers": {"User-Agent": _YTDLP_USER_AGENT},
        "extractor_args": {
            "youtube": {"player_client": ["ios", "android_vr", "web_safari"]}
        },
    }
    if cookie_file:
        options["cookiefile"] = cookie_file
    return options


def _check_cancelled(cancel_path: Path | None) -> None:
    if cancel_path and cancel_path.exists():
        raise RuntimeError("下载已取消")


def _write_progress(
    progress_path: Path | None,
    progress: float,
    status: str,
    *,
    eta_seconds: int | None = None,
    downloaded_bytes: int | None = None,
    total_bytes: int | None = None,
    speed_bytes_per_second: float | None = None,
    average_speed_bytes_per_second: float | None = None,
) -> None:
    if not progress_path:
        return
    payload = {
        "progress": max(0.0, min(100.0, progress)),
        "status": status,
        "eta_seconds": eta_seconds,
        "downloaded_bytes": downloaded_bytes,
        "total_bytes": total_bytes,
        "speed_bytes_per_second": speed_bytes_per_second,
        "average_speed_bytes_per_second": average_speed_bytes_per_second,
    }
    temporary = progress_path.with_suffix(progress_path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.replace(progress_path)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()


def _progress_hook(
    progress_path: Path | None,
    cancel_path: Path | None,
    *,
    offset: float = 0.0,
    scale: float = 1.0,
):
    def hook(value: dict[str, Any]) -> None:
        _check_cancelled(cancel_path)
        downloaded = _number(value.get("downloaded_bytes")) or 0.0
        if downloaded > _MAX_DOWNLOAD_BYTES:
            raise RuntimeError("文件超过 8 GB 安全上限")
        total = _number(value.get("total_bytes")) or _number(
            value.get("total_bytes_estimate")
        )
        raw_progress = (downloaded * 100.0 / total) if total else 0.0
        status = str(value.get("status") or "downloading")
        if status == "finished":
            raw_progress = 100.0
        _write_progress(
            progress_path,
            offset + raw_progress * scale,
            "正在下载" if status == "downloading" else "正在处理",
            eta_seconds=_integer(value.get("eta")),
            downloaded_bytes=int(downloaded) if downloaded else None,
            total_bytes=int(total) if total else None,
            speed_bytes_per_second=_number(value.get("speed")),
            average_speed_bytes_per_second=(
                downloaded / elapsed
                if (elapsed := _number(value.get("elapsed")))
                else None
            ),
        )

    return hook


def _friendly_ytdlp_error(error: Exception) -> str:
    message = " ".join(str(error).split())
    lower = message.lower()
    cookie_markers = (
        "fresh cookies",
        "cookies (not necessarily logged in) are needed",
        "cookies are needed",
        "cookies are required",
        "sign in to confirm you're not a bot",
        "sign in to confirm you’re not a bot",
        "use --cookies-from-browser or --cookies",
    )
    if any(marker in lower for marker in cookie_markers):
        return (
            "该作品需要抖音登录，请在 langbai解析内登录后重试"
            if "douyin" in lower or "抖音" in lower
            else "该平台当前要求登录验证；请登录对应平台后重试"
        )
    if "ip address is blocked" in lower:
        return "当前网络出口被该平台限制，请切换网络后重试"
    if "impersonate targets are available" in lower:
        return "该平台需要浏览器模拟组件，当前 iPhone 本地解析器暂不支持"
    if "phantomjs not found" in lower:
        return "斗鱼当前解析接口需要额外浏览器组件，iPhone 本地解析暂不支持"
    return message[:500] or "iPhone 本地解析失败，请更新解析器后重试"


def _is_douyin_url(value: str) -> bool:
    host = (urllib.parse.urlparse(value).hostname or "").lower()
    return (
        host == "douyin.com"
        or host.endswith(".douyin.com")
        or host == "iesdouyin.com"
        or host.endswith(".iesdouyin.com")
    )


def _may_send_douyin_cookie(value: str) -> bool:
    host = (urllib.parse.urlparse(value).hostname or "").lower()
    return host == "douyin.com" or host.endswith(".douyin.com")


def _is_kuaishou_url(value: str) -> bool:
    host = (urllib.parse.urlparse(value).hostname or "").lower()
    return any(
        host == domain or host.endswith(f".{domain}") for domain in _KUAISHOU_HOSTS
    )


def _first_kuaishou_url(value: object) -> str | None:
    if not isinstance(value, list):
        return None
    for item in value:
        candidate = item.get("url") if isinstance(item, dict) else item
        result = _text(candidate)
        if result and result.startswith(("http://", "https://")):
            return result
    return None


def _find_kuaishou_photo(value: object, depth: int = 0) -> dict[str, Any] | None:
    if depth > 6:
        return None
    if isinstance(value, dict):
        photo = value.get("photo")
        if isinstance(photo, dict):
            return photo
        for item in value.values():
            found = _find_kuaishou_photo(item, depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_kuaishou_photo(item, depth + 1)
            if found:
                return found
    return None


class _KuaishouRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_kuaishou_url(newurl):
            raise RuntimeError("快手短链接跳转到了未知站点")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _SensitiveHeaderRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, source_url: str):
        super().__init__()
        self._source_url = source_url

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and not _may_send_bilibili_cookie(self._source_url, newurl):
            redirected.remove_header("Cookie")
            redirected.remove_header("Authorization")
        return redirected


def _resolve_kuaishou_share(url: str) -> dict[str, Any]:
    cookie_jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cookie_jar),
        _KuaishouRedirectHandler(),
        urllib.request.HTTPSHandler(context=_SSL_CONTEXT),
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://v.kuaishou.com/",
        },
    )
    with opener.open(request, timeout=25) as response:
        final_url = response.geturl()
        html = _read_limited_html(response)
    if not _is_kuaishou_url(final_url):
        raise RuntimeError("快手短链接跳转到了未知站点")

    marker = "window.INIT_STATE ="
    marker_index = html.find(marker)
    json_start = html.find("{", marker_index + len(marker))
    script_end = html.find("</script>", json_start)
    if marker_index < 0 or json_start < 0 or script_end <= json_start:
        raise RuntimeError("快手匿名分享页没有内嵌作品数据")
    state = json.loads(html[json_start:script_end].strip().removesuffix(";"))
    photo = _find_kuaishou_photo(state)
    if not photo:
        raise RuntimeError("快手匿名分享页没有返回作品详情")

    specs: dict[str, dict[str, Any]] = {}
    options: list[dict[str, object]] = []
    width = _integer(photo.get("width"))
    height = _integer(photo.get("height"))
    video_streams: dict[tuple[int, int], tuple[str, str | None, str | None, int | None]] = {}
    manifest = photo.get("manifest") if isinstance(photo.get("manifest"), dict) else {}
    for aset in manifest.get("adaptationSet") or []:
        if not isinstance(aset, dict):
            continue
        for rep in aset.get("representation") or []:
            if not isinstance(rep, dict):
                continue
            rep_url = _text(rep.get("url"))
            if not rep_url or not rep_url.startswith(("http://", "https://")):
                continue
            rep_path = urllib.parse.urlparse(rep_url).path.lower()
            if rep_path.endswith(".m3u8") or "/video-hls/" in rep_path or "/hls-ts/" in rep_path:
                continue
            rw = _integer(rep.get("width")) or width or 0
            rh = _integer(rep.get("height")) or height or 0
            rsize = _integer(rep.get("fileSize"))
            fallback = _first_http_url(rep.get("backupUrl"))
            key = (rw, rh)
            prev = video_streams.get(key)
            if prev is None or (rsize or 0) > (prev[3] or 0):
                video_streams[key] = (rep_url, fallback, _text(rep.get("qualityLabel")), rsize)
    play_url = _first_kuaishou_url(photo.get("mainMvUrls"))
    if play_url:
        key = (width or 0, height or 0)
        if key not in video_streams:
            video_streams[key] = (play_url, None, None, None)
    for idx, ((sw, sh), (primary, fb, qlabel, fsize)) in enumerate(
        sorted(
            video_streams.items(),
            key=lambda kv: (min(kv[0][0], kv[0][1]), max(kv[0][0], kv[0][1]), kv[1][3] or 0),
            reverse=True,
        )
    ):
        option_id = "video:kuaishou-share" if idx == 0 else f"video:kuaishou-share:{idx + 1}"
        qtag = qlabel or (f"{min(sw, sh)}p" if sw and sh else None)
        specs[option_id] = {
            "kind": "video",
            "direct_url": primary,
            "fallback_url": fb,
            "extension": "mp4",
        }
        options.append(
            _option(
                option_id,
                "video",
                f"{qtag} · 快手无水印 MP4" if qtag else "快手公开视频 · 无水印 MP4",
                "mp4",
                resolution=f"{sw}×{sh}" if sw and sh else None,
                filesize=fsize,
            )
        )

    image_urls: list[str] = []
    post_image_urls: list[str] = []
    cover_url = _first_kuaishou_url(photo.get("coverUrls"))
    if cover_url:
        image_urls.append(cover_url)
    for key in ("imageUrls", "images"):
        values = photo.get(key)
        if not isinstance(values, list):
            continue
        for item in values:
            image_url = _first_kuaishou_url(
                item.get("urls") if isinstance(item, dict) else [item]
            )
            if not image_url and isinstance(item, dict):
                image_url = _first_kuaishou_url([item])
            if image_url:
                if image_url not in image_urls:
                    image_urls.append(image_url)
                if image_url not in post_image_urls:
                    post_image_urls.append(image_url)
            if len(image_urls) >= 40:
                break
    if post_image_urls:
        specs = {
            option_id: spec
            for option_id, spec in specs.items()
            if spec.get("kind") != "video"
        }
        options = [option for option in options if option.get("kind") != "video"]
        image_urls = post_image_urls
    for index, image_url in enumerate(image_urls, start=1):
        is_cover = not post_image_urls and image_url == cover_url
        option_id = "image:cover" if is_cover else f"image:{index}"
        extension = (
            Path(urllib.parse.urlparse(image_url).path).suffix.lstrip(".").lower()
        )
        if extension not in _IMAGE_EXTENSIONS:
            extension = "jpg"
        specs[option_id] = {
            "kind": "image",
            "direct_url": image_url,
            "extension": extension,
        }
        options.append(
            _option(
                option_id,
                "image",
                "最高质量封面" if is_cover else f"图片 {index}",
                extension,
                preview_url=image_url,
            )
        )
    if not options:
        raise RuntimeError("快手匿名分享页没有返回视频或图片地址")

    media_id = uuid.uuid4().hex
    photo_id = _text(photo.get("photoId"))
    title = _text(photo.get("caption")) or (
        f"快手作品 {photo_id}" if photo_id else "快手作品"
    )
    _CACHE[media_id] = {"source_url": url, "title": title, "specs": specs}
    if len(_CACHE) > 80:
        _CACHE.pop(next(iter(_CACHE)))
    ext_params = (
        photo.get("ext_params") if isinstance(photo.get("ext_params"), dict) else {}
    )
    duration_ms = _integer(photo.get("duration")) or _integer(ext_params.get("sound"))
    return {
        "media_id": media_id,
        "source_url": url,
        "title": title,
        "creator": _text(photo.get("userName")),
        "platform": "Kuaishou",
        "duration_seconds": duration_ms // 1000 if duration_ms else None,
        "thumbnail_url": cover_url,
        "options": options,
        "warnings": [
            "不读取或发送你的登录 Cookie；匿名分享页可能使用站点临时 Cookie。"
        ],
    }


def _douyin_video_id(value: str) -> str | None:
    match = re.search(r"/(?:video|note|slides)/(\d{10,})(?:/|$)", urllib.parse.urlsplit(value).path)
    if match:
        return match.group(1)
    query = urllib.parse.parse_qs(urllib.parse.urlparse(value).query)
    for key in ("modal_id", "aweme_id", "item_id"):
        candidate = _text((query.get(key) or [None])[0])
        if candidate and re.fullmatch(r"\d{10,}", candidate):
            return candidate
    return None


def _first_http_url(value: object) -> str | None:
    if not isinstance(value, list):
        return None
    return next(
        (str(item) for item in value if str(item).startswith(("http://", "https://"))),
        None,
    )


class _PublicPostUnavailable(RuntimeError):
    """An upstream denial is terminal, not a reason to try another extractor."""


class _PublicPageRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed):
        self.allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https" or not self.allowed(newurl):
            raise RuntimeError("公开分享页跳转到了未受支持的站点")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _StopRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _record_iesdouyin_ttwid(jar: http.cookiejar.CookieJar) -> str | None:
    global _IESDOUYIN_TTWID
    for cookie in jar:
        domain = (cookie.domain or "").lstrip(".").lower()
        if (
            cookie.name == "ttwid"
            and cookie.value
            and len(cookie.value) <= 512
            and not any(ch in cookie.value for ch in ("\r", "\n", ";"))
            and (domain == "iesdouyin.com" or domain.endswith(".iesdouyin.com"))
        ):
            _IESDOUYIN_TTWID = (cookie.value, time.monotonic())
            return cookie.value
    return None


def _get_iesdouyin_ttwid(user_agent: str) -> str | None:
    global _IESDOUYIN_TTWID
    cached = _IESDOUYIN_TTWID
    if cached and (time.monotonic() - cached[1]) < _IESDOUYIN_TTWID_TTL_SECONDS:
        return cached[0]
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        _StopRedirect(),
        urllib.request.HTTPSHandler(context=_SSL_CONTEXT),
    )
    request = urllib.request.Request(
        "https://www.iesdouyin.com/",
        headers={"User-Agent": user_agent},
        method="HEAD",
    )
    with contextlib.suppress(OSError, RuntimeError):
        with opener.open(request, timeout=10) as response:
            response.read(256)
    return _record_iesdouyin_ttwid(jar)


def _fetch_public_page(url: str, allowed, user_agent: str) -> tuple[str, str]:
    if urllib.parse.urlsplit(url).scheme != "https" or not allowed(url):
        raise RuntimeError("不是支持的 HTTPS 分享链接")
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        _PublicPageRedirect(allowed),
        urllib.request.HTTPSHandler(context=_SSL_CONTEXT),
    )
    with opener.open(urllib.request.Request(url, headers={"User-Agent": user_agent}), timeout=15) as response:
        final_url = response.geturl()
        body = _read_limited_html(response)
    _record_iesdouyin_ttwid(jar)
    return final_url, body


def _fetch_douyin_video_ssr(video_id: str) -> str:
    ttwid = _get_iesdouyin_ttwid(_USER_AGENT)
    headers = {"User-Agent": _USER_AGENT}
    if ttwid:
        headers["Cookie"] = f"ttwid={ttwid}"
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        _PublicPageRedirect(_is_douyin_url),
        urllib.request.HTTPSHandler(context=_SSL_CONTEXT),
    )
    target = f"https://www.iesdouyin.com/share/video/{video_id}/"
    with opener.open(urllib.request.Request(target, headers=headers), timeout=15) as response:
        body = _read_limited_html(response)
    _record_iesdouyin_ttwid(jar)
    return body


def _matching_douyin_item(rows, video_id: str):
    if isinstance(rows, list):
        return next((item for item in rows if isinstance(item, dict) and str(item.get("aweme_id")) == video_id), None)
    return None


def _extract_douyin_router_item(
    html: str, video_id: str
) -> tuple[dict[str, Any] | None, bool]:
    marker = re.search(r"(?:window\.)?_ROUTER_DATA\s*=\s*", html)
    if not marker:
        return None, False
    try:
        data, _ = json.JSONDecoder().raw_decode(html[marker.end():])
    except ValueError:
        return None, False
    loaders = data.get("loaderData") if isinstance(data, dict) else None
    filtered = False
    for page in (loaders.values() if isinstance(loaders, dict) else ()):
        if not isinstance(page, dict):
            continue
        for field in ("videoInfoRes", "noteInfoRes"):
            info = page.get(field)
            if not isinstance(info, dict):
                continue
            item = _matching_douyin_item(info.get("item_list"), video_id)
            if item:
                return item, False
            if _matching_douyin_item(info.get("filter_list"), video_id):
                filtered = True
    return None, filtered


def _is_douyin_captcha_html(html: str) -> bool:
    return bool(html) and "_ROUTER_DATA" not in html and (
        "验证码中间页" in html or "captcha" in html.lower()
    )


def _select_douyin_image_urls(image: dict[str, Any]) -> tuple[str | None, str | None]:
    raw_urls: list[str] = []
    for field in ("url_list", "download_url_list"):
        values = image.get(field)
        if not isinstance(values, list):
            continue
        for candidate in values:
            text = str(candidate).strip()
            if text.startswith(("http://", "https://")) and text not in raw_urls:
                raw_urls.append(text)
    if not raw_urls:
        return None, None
    clean = [u for u in raw_urls if "-water:" not in u and "watermark=1" not in u]
    pool = clean or raw_urls
    preferred = [
        u
        for u in pool
        if Path(urllib.parse.urlparse(u).path).suffix.lstrip(".").lower()
        in {"jpeg", "jpg", "png"}
    ]
    ordered = preferred + [u for u in pool if u not in preferred]
    primary = ordered[0]
    fallback = next((u for u in ordered[1:] if u != primary), None)
    return primary, fallback


def _extract_douyin_gallery_audio_url(
    music: dict[str, Any], video: dict[str, Any], gallery: bool
) -> str | None:
    music_url = _first_http_url((music.get("play_url") or {}).get("url_list"))
    if music_url or not gallery:
        return music_url
    play_addr = video.get("play_addr")
    if not isinstance(play_addr, dict):
        return None
    audio_suffixes = (".mp3", ".m4a", ".aac", ".ogg", ".wav")
    candidates: list[str] = []
    uri = _text(play_addr.get("uri"))
    if uri and uri.startswith(("http://", "https://")):
        candidates.append(uri)
    for raw in play_addr.get("url_list") or []:
        text = _text(raw)
        if not text or not text.startswith(("http://", "https://")):
            continue
        candidates.append(text)
        embedded = _text(
            (urllib.parse.parse_qs(urllib.parse.urlparse(text).query).get("video_id") or [None])[0]
        )
        if embedded and embedded.startswith(("http://", "https://")):
            candidates.append(embedded)
    for candidate in candidates:
        if urllib.parse.urlparse(candidate).path.lower().endswith(audio_suffixes):
            return candidate
    return None


def _resolve_douyin_share(
    url: str, cookie_header: str | None = None
) -> dict[str, Any]:
    global _IESDOUYIN_TTWID
    page_url = url
    video_id = _douyin_video_id(url)
    html = ""
    if not video_id:
        page_url, html = _fetch_public_page(url, _is_douyin_url, _USER_AGENT)
        video_id = _douyin_video_id(page_url)
    if not video_id:
        raise RuntimeError("无法从抖音链接识别作品 ID")
    path = urllib.parse.urlsplit(page_url).path
    route = "slides" if re.search(r"/(?:note|slides)/", path) else "video"
    if not html:
        _, html = _fetch_public_page(
            f"https://www.iesdouyin.com/share/{route}/{video_id}/", _is_douyin_url, _USER_AGENT
        )
    item, router_filtered = _extract_douyin_router_item(html, video_id)
    slidesinfo_filtered = False
    captcha_blocked = False
    if item is None and not router_filtered:
        # The public share page can be a client-rendered shell. Its public
        # JSON feed serves normal videos and multi-slide notes; when the
        # request_source=200 query returns filter_list reason=8 on single-image
        # graphic notes, retrying without request_source using Douyin's mobile
        # client parameters returns the full aweme_details payload directly.
        primary_params = {"aweme_ids": f"[{video_id}]"}
        if route == "slides":
            primary_params["request_source"] = "200"
        retry_params = {
            "aweme_ids": f"[{video_id}]",
            "aid": "1128",
            "version_name": "23.5.0",
            "device_platform": "android",
            "os_version": "2333",
        }
        for params in (primary_params, retry_params):
            query = urllib.parse.urlencode(params)
            try:
                _, body = _fetch_public_page(
                    f"https://www.iesdouyin.com/web/api/v2/aweme/slidesinfo/?{query}",
                    _is_douyin_url,
                    _USER_AGENT,
                )
                data = json.loads(body)
            except (RuntimeError, ValueError, OSError):
                data = None
            if isinstance(data, dict) and data.get("status_code") == 0:
                if _matching_douyin_item(data.get("filter_list"), video_id):
                    slidesinfo_filtered = True
                else:
                    item = _matching_douyin_item(data.get("aweme_details"), video_id)
                    if item:
                        slidesinfo_filtered = False
                        break
    if item is None and not router_filtered:
        # Single-image / graphic notes often receive filter_list reason=8 from
        # slidesinfo even while public; /share/video/<id>/ with an anonymous
        # iesdouyin ttwid cookie serves full SSR _ROUTER_DATA for both notes
        # and videos (and reports terminal filter_list for deleted posts).
        try:
            ssr_html = _fetch_douyin_video_ssr(video_id)
        except (RuntimeError, OSError):
            ssr_html = ""
        if ssr_html:
            item, ssr_filtered = _extract_douyin_router_item(ssr_html, video_id)
            if ssr_filtered:
                router_filtered = True
            elif item is None and _is_douyin_captcha_html(ssr_html):
                _IESDOUYIN_TTWID = None
                captcha_blocked = True
    if not item:
        if router_filtered:
            raise _PublicPostUnavailable("抖音未公开返回该作品。")
        if captcha_blocked:
            raise RuntimeError("抖音当前触发安全验证，请稍等片刻后重试")
        if slidesinfo_filtered:
            raise _PublicPostUnavailable("抖音未公开返回该作品。")
        raise RuntimeError("抖音公开分享页未提供该作品，可检查链接或在原站确认可见性")

    status = item.get("status") or {}
    if any(status.get(key) is True for key in ("is_private", "is_delete", "is_prohibited", "self_see")):
        raise _PublicPostUnavailable("抖音未公开返回该作品。")
    album = item.get("image_post_info")
    album = album if isinstance(album, dict) else {}
    images = [value for value in (item.get("images") or album.get("images") or album.get("image_list") or []) if isinstance(value, dict)]
    gallery = bool(images) or route == "slides" or item.get("aweme_type") in (2, 68, 150)
    canonical = f"https://www.douyin.com/{'note' if gallery else 'video'}/{video_id}"
    previews = []
    for image in images:
        for candidate in image.get("url_list") or []:
            if isinstance(candidate, str) and len(candidate) <= 4096 and re.fullmatch(
                r"https://(?:[a-z0-9-]+\.)*(?:douyinpic\.com|douyincdn\.com|byteimg\.com)/[^\s\\]+",
                candidate, re.ASCII | re.IGNORECASE,
            ):
                previews.append(candidate)
                break
    specs: dict[str, dict[str, Any]] = {}
    options: list[dict[str, object]] = []
    video = item.get("video") if isinstance(item.get("video"), dict) else {}
    default_width = _integer(video.get("width"))
    default_height = _integer(video.get("height"))

    def _clean_play_urls(addr: object) -> tuple[str | None, str | None]:
        if not isinstance(addr, dict):
            return None, None
        urls = [
            str(u)
            for u in (addr.get("url_list") or [])
            if str(u).startswith(("http://", "https://"))
        ]
        if not urls:
            return None, None
        clean = next(
            (u for u in urls if "/playwm/" not in u and "watermark=1" not in u),
            None,
        )
        if clean:
            fallback = next((u for u in urls if u != clean), None)
            return clean, fallback
        first = urls[0]
        normalized = normalize_douyin_play_url(first)
        return normalized, (first if normalized != first else None)

    if not gallery:
        raw_streams: list[dict[str, Any]] = []
        for br in video.get("bit_rate") or []:
            if not isinstance(br, dict):
                continue
            pa = br.get("play_addr")
            primary, fallback = _clean_play_urls(pa)
            if not primary:
                continue
            raw_streams.append(
                {
                    "url": primary,
                    "fallback": fallback,
                    "width": (_integer(pa.get("width")) if isinstance(pa, dict) else None) or default_width,
                    "height": (_integer(pa.get("height")) if isinstance(pa, dict) else None) or default_height,
                    "is_h265": bool(br.get("is_h265")),
                    "fps": _number(br.get("FPS") or br.get("fps")),
                    "bit_rate": _integer(br.get("bit_rate")),
                    "data_size": _integer(pa.get("data_size")) if isinstance(pa, dict) else None,
                }
            )
        for addr_key in ("play_addr", "play_addr_h264"):
            pa = video.get(addr_key)
            primary, fallback = _clean_play_urls(pa)
            if not primary:
                continue
            raw_streams.append(
                {
                    "url": primary,
                    "fallback": fallback,
                    "width": (_integer(pa.get("width")) if isinstance(pa, dict) else None) or default_width,
                    "height": (_integer(pa.get("height")) if isinstance(pa, dict) else None) or default_height,
                    "is_h265": False,
                    "fps": None,
                    "bit_rate": None,
                    "data_size": _integer(pa.get("data_size")) if isinstance(pa, dict) else None,
                }
            )
        if not raw_streams:
            dl_url, dl_fb = _clean_play_urls(video.get("download_addr"))
            if dl_url:
                raw_streams.append(
                    {
                        "url": dl_url,
                        "fallback": dl_fb,
                        "width": default_width,
                        "height": default_height,
                        "is_h265": False,
                        "fps": None,
                        "bit_rate": None,
                        "data_size": None,
                    }
                )
        deduped: dict[tuple[int | None, int | None, bool], dict[str, Any]] = {}
        for st in raw_streams:
            key = (st["width"], st["height"], st["is_h265"])
            prev = deduped.get(key)
            if prev is None or (st["data_size"] or 0) > (prev["data_size"] or 0):
                deduped[key] = st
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
        for idx, st in enumerate(sorted_streams[:8]):
            play_url = st["url"]
            if not should_expose_douyin_video(play_url, len(images)):
                continue
            sw, sh = st["width"], st["height"]
            ratio_param = urllib.parse.parse_qs(urllib.parse.urlparse(play_url).query).get("ratio", [None])[0]
            resolution = ratio_param or (f"{sw}×{sh}" if sw and sh else None)
            qtag = f"{min(sw, sh)}p" if sw and sh else ratio_param
            codec_tag = "H.265" if st["is_h265"] else "H.264"
            label = " · ".join(p for p in (qtag, "无水印 MP4", codec_tag) if p)
            option_id = "video:douyin-share" if idx == 0 else f"video:douyin-share:{idx + 1}"
            specs[option_id] = {
                "kind": "video",
                "direct_url": play_url,
                "fallback_url": st["fallback"] if st["fallback"] != play_url else None,
                "extension": "mp4",
            }
            options.append(
                _option(
                    option_id,
                    "video",
                    label,
                    "mp4",
                    resolution=resolution,
                    bitrate=(st["bit_rate"] // 1000 if st["bit_rate"] else None),
                    fps=st["fps"],
                    filesize=st["data_size"],
                )
            )

    music = item.get("music") if isinstance(item.get("music"), dict) else {}
    music_url = _extract_douyin_gallery_audio_url(music, video, gallery)
    if music_url:
        audio_ext = Path(urllib.parse.urlparse(music_url).path).suffix.lstrip(".").lower()
        if audio_ext not in _AUDIO_EXTENSIONS:
            audio_ext = "mp3"
        music_title = _text(music.get("title"))
        specs["audio:douyin-music"] = {
            "kind": "audio",
            "direct_url": music_url,
            "extension": audio_ext,
        }
        options.append(
            _option(
                "audio:douyin-music",
                "audio",
                f"原声音乐 · {music_title[:24]} ({audio_ext.upper()})" if music_title else f"原声音乐 · {audio_ext.upper()}",
                audio_ext,
            )
        )

    cover_url = _first_http_url((video.get("origin_cover") or {}).get("url_list")) or _first_http_url(
        (video.get("cover") or {}).get("url_list")
    )
    image_sources: list[tuple[str, str, str | None]] = []
    if cover_url and not gallery and specs:
        image_sources.append(("cover", cover_url, None))
    for index, image in enumerate(images, start=1):
        image_url, image_fallback = _select_douyin_image_urls(image)
        if image_url:
            cover_url = cover_url or image_url
            image_sources.append((str(index), image_url, image_fallback))
        img_video = image.get("video")
        if isinstance(img_video, dict):
            live_url, live_fb = _clean_play_urls(img_video.get("play_addr"))
            if live_url and not urllib.parse.urlparse(live_url).path.lower().endswith(".mp3"):
                live_id = f"video:live:{index}"
                specs[live_id] = {
                    "kind": "video",
                    "direct_url": live_url,
                    "fallback_url": live_fb,
                    "extension": "mp4",
                }
                options.append(
                    _option(live_id, "video", f"实况视频 {index} · 无水印 MP4", "mp4")
                )
    for label, image_url, image_fallback in image_sources:
        extension = (
            Path(urllib.parse.urlparse(image_url).path).suffix.lstrip(".").lower()
        )
        if extension not in _IMAGE_EXTENSIONS:
            extension = "jpg"
        option_id = f"image:{label}"
        specs[option_id] = {
            "kind": "image",
            "direct_url": image_url,
            "fallback_url": image_fallback,
            "extension": extension,
        }
        options.append(
            _option(
                option_id,
                "image",
                "最高质量封面" if label == "cover" else f"图片 {label}",
                extension,
                preview_url=image_url,
            )
        )
    if not options:
        raise RuntimeError("匿名分享页没有返回视频或图片地址")

    media_id = uuid.uuid4().hex
    title = _text(item.get("desc")) or f"抖音作品 {video_id}"
    author = item.get("author") if isinstance(item.get("author"), dict) else {}
    _CACHE[media_id] = {
        "source_url": canonical,
        "title": title,
        "specs": specs,
        "douyin_cookie": cookie_header,
    }
    if len(_CACHE) > 80:
        _CACHE.pop(next(iter(_CACHE)))
    duration_ms = _integer(video.get("duration"))
    return {
        "media_id": media_id,
        "source_url": canonical,
        "title": title,
        "creator": _text(author.get("nickname")),
        "platform": "Douyin",
        "preview_image_urls": previews,
        "duration_seconds": duration_ms // 1000 if duration_ms else None,
        "thumbnail_url": cover_url or (previews[0] if previews else None),
        "options": options,
        "warnings": ["已从抖音公开分享数据提取（无水印高清优先）。"],
    }


def _resolve_x_post(url: str, post_id: str) -> dict[str, Any] | None:
    canonical = x_public_media.page_url(url)
    _, html = _fetch_public_page(canonical, lambda value: x_public_media.status_id(value) == post_id, _YTDLP_USER_AGENT)
    post = x_public_media.parse_post(html, post_id)
    if post is None:
        return None
    assets = post["assets"]
    if not assets:
        raise ValueError("该 X 帖子未提供可保存的公开图片或视频")
    specs, options = {}, []
    for index, asset in enumerate(assets, start=1):
        kind, ext = asset["kind"], asset["extension"]
        option_id = f"{kind}:x:{index}"
        specs[option_id] = {"kind": kind, "extension": ext, "direct_url": asset["url"]}
        size = f"{asset['width']}×{asset['height']}" if asset["width"] and asset["height"] else None
        options.append(_option(option_id, kind, f"{'图片' if kind == 'image' else '视频'} {index} · {ext.upper()}",
                               ext, resolution=size, bitrate=asset["bitrate_kbps"], preview_url=asset["preview_url"]))
    media_id = uuid.uuid4().hex
    _CACHE[media_id] = {"title": post["title"], "source_url": canonical, "specs": specs}
    if len(_CACHE) > 80:
        _CACHE.pop(next(iter(_CACHE)))
    return {"media_id": media_id, "source_url": canonical, "title": post["title"], "creator": post["creator"],
            "platform": "X", "options": options, "thumbnail_url": assets[0]["preview_url"],
            "duration_seconds": assets[0].get("duration_seconds"), "warnings": []}


def resolve(argument: str) -> str:
    request = json.loads(argument)
    url = _extract_http_url(str(request.get("url") or ""))
    if not url:
        raise ValueError("未在粘贴内容中找到 http 或 https 链接")
    if _is_kuaishou_url(url):
        return json.dumps(_resolve_kuaishou_share(url), ensure_ascii=False)
    post_id = x_public_media.status_id(url)
    if post_id:
        try:
            post = _resolve_x_post(url, post_id)
        except (RuntimeError, OSError):
            post = None  # Ordinary extractor can still handle older X page layouts.
        if post:
            return json.dumps(post, ensure_ascii=False)
    douyin_cookie = _clean_douyin_cookie(request.get("douyin_cookie"), url)
    douyin_share_error: str | None = None
    if _is_douyin_url(url):
        try:
            return json.dumps(
                _resolve_douyin_share(url, douyin_cookie), ensure_ascii=False
            )
        except _PublicPostUnavailable:
            raise
        except (RuntimeError, ValueError, OSError) as error:
            douyin_share_error = str(error)

    url = _normalize_bilibili_url(url)
    bilibili_cookie = _clean_bilibili_cookie(request.get("bilibili_cookie"), url)
    netscape_cookies = _clean_netscape_cookies(request.get("cookies_txt"), url)
    cookie_context = (
        _temporary_douyin_cookie_file(douyin_cookie)
        if douyin_cookie
        else _temporary_bilibili_cookie_file(bilibili_cookie)
        if bilibili_cookie
        else _temporary_netscape_cookie_file(netscape_cookies)
    )
    try:
        with cookie_context as cookie_file:
            with yt_dlp.YoutubeDL(_base_options(cookie_file)) as ydl:
                raw = ydl.extract_info(url, download=False)
    except Exception as error:
        if douyin_share_error and "安全验证" in douyin_share_error:
            raise RuntimeError(douyin_share_error) from error
        raise RuntimeError(_friendly_ytdlp_error(error)) from error
    if not raw:
        raise RuntimeError("本地解析器没有返回媒体信息")

    root = raw
    entries = [item for item in (raw.get("entries") or []) if isinstance(item, dict)]
    if not raw.get("formats"):
        root = next((item for item in entries if item.get("formats")), raw)

    specs: dict[str, dict[str, Any]] = {}
    options: list[dict[str, object]] = []
    formats = [item for item in (root.get("formats") or []) if isinstance(item, dict)]

    video_items = []
    for item in formats:
        format_id = _text(item.get("format_id"))
        video_codec = _text(item.get("vcodec"))
        if not format_id or not video_codec or video_codec == "none":
            continue
        if not _ios_video_compatible(item):
            continue
        video_items.append(item)

    seen_video: set[tuple[object, ...]] = set()
    video_items.sort(
        key=lambda item: (
            _integer(item.get("height")) or 0,
            _number(item.get("fps")) or 0,
            _number(item.get("tbr")) or 0,
        ),
        reverse=True,
    )
    for item in video_items:
        format_id = str(item["format_id"])
        height = _integer(item.get("height"))
        width = _integer(item.get("width"))
        fps = _number(item.get("fps"))
        extension = str(item.get("ext") or "mp4").lower()
        audio_codec = _text(item.get("acodec"))
        has_audio = bool(audio_codec and audio_codec != "none")
        key = (width, height, round(fps or 0), extension)
        if key in seen_video or len(seen_video) >= 24:
            continue
        seen_video.add(key)
        option_id = f"video:{format_id}"
        label = " · ".join(
            value
            for value in (
                f"{height}p" if height else _text(item.get("format_note")) or "视频",
                f"{int(fps)}fps" if fps and fps > 30 else None,
                extension.upper(),
                "音画合一" if has_audio else "iOS 自动合并音频",
            )
            if value
        )
        filesize = _integer(item.get("filesize") or item.get("filesize_approx"))
        specs[option_id] = {
            "selector": format_id,
            "audio_selector": None
            if has_audio
            else "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]",
            "kind": "video",
            "extension": extension,
            "requires_merge": not has_audio,
        }
        options.append(
            _option(
                option_id,
                "video",
                label,
                extension,
                resolution=f"{width}×{height}" if width and height else None,
                fps=fps,
                filesize=filesize,
                requires_merge=not has_audio,
            )
        )

    audio_items = []
    for item in formats:
        format_id = _text(item.get("format_id"))
        audio_codec = _text(item.get("acodec"))
        video_codec = _text(item.get("vcodec"))
        if not format_id or not audio_codec or audio_codec == "none":
            continue
        if video_codec not in {None, "none"}:
            continue
        audio_items.append(item)
    audio_items.sort(key=lambda item: _number(item.get("abr")) or 0, reverse=True)
    seen_audio: set[tuple[str, int]] = set()
    for item in audio_items:
        format_id = str(item["format_id"])
        extension = str(item.get("ext") or "m4a").lower()
        bitrate = int(_number(item.get("abr")) or 0)
        key = (extension, round(bitrate / 32) * 32)
        if key in seen_audio or len(seen_audio) >= 8:
            continue
        seen_audio.add(key)
        option_id = f"audio:{format_id}"
        specs[option_id] = {
            "selector": format_id,
            "kind": "audio",
            "extension": extension,
        }
        options.append(
            _option(
                option_id,
                "audio",
                f"{extension.upper()} · {bitrate or '原始'} kbps",
                extension,
                bitrate=bitrate or None,
                filesize=_integer(item.get("filesize") or item.get("filesize_approx")),
            )
        )

    image_index = 0
    for item in entries:
        direct_url = _text(item.get("url"))
        extension = str(item.get("ext") or "").lower()
        if not direct_url or extension not in _IMAGE_EXTENSIONS:
            continue
        image_index += 1
        option_id = f"image:entry:{image_index}"
        specs[option_id] = {
            "kind": "image",
            "direct_url": direct_url,
            "extension": extension,
            "headers": _safe_http_headers(item.get("http_headers")),
        }
        options.append(
            _option(
                option_id,
                "image",
                f"图集图片 {image_index} · {extension.upper()}",
                extension,
                preview_url=direct_url,
            )
        )
        if image_index >= 40:
            break

    if image_index:
        specs = {
            option_id: spec
            for option_id, spec in specs.items()
            if spec.get("kind") == "image"
        }
        options = [option for option in options if option.get("kind") == "image"]

    thumbnail = _text(root.get("thumbnail") or raw.get("thumbnail"))
    if thumbnail and not image_index:
        extension = (
            Path(urllib.parse.urlparse(thumbnail).path).suffix.lstrip(".").lower()
        )
        if extension not in _IMAGE_EXTENSIONS:
            extension = "jpg"
        specs["image:cover"] = {
            "kind": "image",
            "direct_url": thumbnail,
            "extension": extension,
            "headers": _safe_http_headers(root.get("http_headers")),
        }
        options.append(
            _option(
                "image:cover",
                "image",
                f"最高质量封面 · {extension.upper()}",
                extension,
                preview_url=thumbnail,
            )
        )

    direct_url = _text(root.get("url"))
    direct_extension = str(root.get("ext") or "").lower()
    if not options and direct_url:
        kind = (
            "image"
            if direct_extension in _IMAGE_EXTENSIONS
            else "audio"
            if direct_extension in _AUDIO_EXTENSIONS
            else "video"
        )
        extension = direct_extension or "mp4"
        if kind != "video" or extension in _IOS_VIDEO_EXTENSIONS:
            option_id = f"{kind}:direct"
            specs[option_id] = {
                "kind": kind,
                "direct_url": direct_url,
                "extension": extension,
                "headers": _safe_http_headers(root.get("http_headers")),
            }
            options.append(
                _option(
                    option_id,
                    kind,
                    f"原始媒体 · {extension.upper()}",
                    extension,
                    preview_url=direct_url if kind == "image" else None,
                )
            )

    if not options:
        raise RuntimeError("该页面暂未发现 iOS 可直接保存的公开媒体格式")

    media_id = uuid.uuid4().hex
    source_url = str(root.get("webpage_url") or raw.get("webpage_url") or url)
    title = str(root.get("title") or raw.get("title") or "未命名媒体")
    _CACHE[media_id] = {
        "source_url": source_url,
        "title": title,
        "specs": specs,
        "bilibili_cookie": bilibili_cookie,
        "douyin_cookie": douyin_cookie,
        "netscape_cookies": netscape_cookies,
    }
    if len(_CACHE) > 80:
        _CACHE.pop(next(iter(_CACHE)))

    return json.dumps(
        {
            "media_id": media_id,
            "source_url": source_url,
            "title": title,
            "creator": root.get("uploader")
            or root.get("creator")
            or root.get("channel"),
            "platform": root.get("extractor_key")
            or root.get("extractor")
            or "iOS 本地解析",
            "duration_seconds": _integer(root.get("duration")),
            "thumbnail_url": thumbnail,
            "options": options,
            "warnings": [
                *(
                    ["已使用本机加密保存的B站登录会话请求最高画质。"]
                    if bilibili_cookie
                    else []
                ),
                *(
                    ["已使用本机加密保存的抖音登录会话。"]
                    if douyin_cookie
                    else []
                ),
                "由 iPhone 本机解析，分离的最高画质和音频会由 iOS 本机合并。",
            ],
        },
        ensure_ascii=False,
    )


def _download_direct_media(
    *,
    spec: dict[str, Any],
    media: dict[str, Any],
    output_dir: Path,
    progress_path: Path | None,
    cancel_path: Path | None,
) -> Path:
    direct_url = str(spec["direct_url"])
    candidates = [direct_url]
    fallback_url = _text(spec.get("fallback_url"))
    if fallback_url and fallback_url not in candidates:
        candidates.append(fallback_url)
    parsed_extension = Path(urllib.parse.urlparse(direct_url).path).suffix
    extension = _text(spec.get("extension"))
    suffix = f".{extension.lstrip('.')}" if extension else parsed_extension or ".bin"
    filename = _safe_filename(str(media["title"])) + suffix
    target = _unique_path(output_dir / filename)
    partial = target.with_suffix(target.suffix + ".part")
    last_error: Exception | None = None

    for index, candidate in enumerate(candidates):
        headers = {
            "User-Agent": _USER_AGENT,
            **_safe_http_headers(spec.get("headers")),
        }
        cookie_header = _text(media.get("bilibili_cookie"))
        if cookie_header and _may_send_bilibili_cookie(
            str(media.get("source_url") or ""), candidate
        ):
            headers["Cookie"] = cookie_header
        if index:
            _write_progress(
                progress_path,
                0.0,
                "无水印源不可用，正在使用原站兼容源",
            )
        try:
            opener = urllib.request.build_opener(
                _SensitiveHeaderRedirectHandler(str(media.get("source_url") or "")),
                urllib.request.HTTPSHandler(context=_SSL_CONTEXT),
            )
            with (
                opener.open(
                    urllib.request.Request(candidate, headers=headers),
                    timeout=45,
                ) as source,
                partial.open("wb") as destination,
            ):
                total = _integer(source.headers.get("Content-Length"))
                if total and total > _MAX_DOWNLOAD_BYTES:
                    raise RuntimeError("文件超过 8 GB 安全上限")
                downloaded = 0
                started_at = time.monotonic()
                last_at = started_at
                last_bytes = 0
                chunk = source.read(64 * 1024)
                if is_obvious_text_media_error(
                    source.headers.get("Content-Type"), chunk
                ):
                    raise RuntimeError("媒体源返回了文本错误页或播放清单")
                while chunk:
                    _check_cancelled(cancel_path)
                    destination.write(chunk)
                    downloaded += len(chunk)
                    if downloaded > _MAX_DOWNLOAD_BYTES:
                        raise RuntimeError("文件超过 8 GB 安全上限")
                    now = time.monotonic()
                    sample = now - last_at
                    elapsed = now - started_at
                    _write_progress(
                        progress_path,
                        downloaded * 100.0 / total if total else 0.0,
                        "正在下载",
                        downloaded_bytes=downloaded,
                        total_bytes=total,
                        speed_bytes_per_second=(
                            (downloaded - last_bytes) / sample if sample > 0 else None
                        ),
                        average_speed_bytes_per_second=(
                            downloaded / elapsed if elapsed > 0 else None
                        ),
                    )
                    last_at = now
                    last_bytes = downloaded
                    chunk = source.read(64 * 1024)
                if downloaded <= 0:
                    raise RuntimeError("媒体源返回空响应")
            partial.replace(target)
            return target
        except Exception as error:
            last_error = error
            with contextlib.suppress(OSError):
                partial.unlink()
            with contextlib.suppress(OSError):
                target.unlink()
            _check_cancelled(cancel_path)
    raise last_error or RuntimeError("媒体下载失败")


def download(argument: str) -> str:
    request = json.loads(argument)
    media_id = str(request.get("media_id") or "")
    option_id = str(request.get("option_id") or "")
    output_dir = Path(str(request.get("output_dir") or "")).expanduser()
    process_id = (
        re.sub(r"[^A-Za-z0-9_-]+", "", str(request.get("process_id") or ""))[:64]
        or uuid.uuid4().hex
    )
    progress_path = (
        Path(str(request["progress_path"])) if request.get("progress_path") else None
    )
    cancel_path = (
        Path(str(request["cancel_path"])) if request.get("cancel_path") else None
    )
    media = _CACHE.get(media_id)
    if not media:
        raise RuntimeError("解析结果已过期，请重新解析链接")
    spec = media["specs"].get(option_id)
    if not spec:
        raise RuntimeError("所选格式不存在，请重新解析")

    output_dir.mkdir(parents=True, exist_ok=True)
    before = {path.resolve() for path in output_dir.iterdir() if path.is_file()}
    bilibili_cookie = _text(media.get("bilibili_cookie"))
    douyin_cookie = _text(media.get("douyin_cookie"))
    netscape_cookies = _text(media.get("netscape_cookies"))
    direct_url = spec.get("direct_url")
    try:
        _check_cancelled(cancel_path)
        if direct_url:
            result_path = _download_direct_media(
                spec=spec,
                media=media,
                output_dir=output_dir,
                progress_path=progress_path,
                cancel_path=cancel_path,
            )
        else:
            cookie_context = (
                _temporary_douyin_cookie_file(douyin_cookie)
                if douyin_cookie
                else _temporary_bilibili_cookie_file(bilibili_cookie)
                if bilibili_cookie
                else _temporary_netscape_cookie_file(netscape_cookies)
            )
            with cookie_context as cookie_file:
                options = _base_options(cookie_file)
                options.update(
                    {
                        "skip_download": False,
                        "format": spec["selector"],
                        "outtmpl": str(
                            output_dir / f"%(title).150B [%(id)s]-{process_id}.%(ext)s"
                        ),
                        "continuedl": True,
                        "max_filesize": _MAX_DOWNLOAD_BYTES,
                        "overwrites": False,
                        "progress_hooks": [_progress_hook(progress_path, cancel_path)],
                    }
                )
                if spec.get("requires_merge"):
                    stem = _safe_filename(str(media["title"]))
                    options["outtmpl"] = str(
                        output_dir / f"{stem}-{process_id}-video.%(ext)s"
                    )
                    options["progress_hooks"] = [
                        _progress_hook(progress_path, cancel_path, scale=0.45)
                    ]
                    with yt_dlp.YoutubeDL(options) as ydl:
                        ydl.download([media["source_url"]])
                    video_files = _new_media_files(output_dir, before)
                    if not video_files:
                        raise RuntimeError("最高画质视频流下载失败")
                    video_path = max(video_files, key=lambda path: path.stat().st_mtime)
                    after_video = {
                        path.resolve()
                        for path in output_dir.iterdir()
                        if path.is_file()
                    }
                    _check_cancelled(cancel_path)
                    options["format"] = (
                        spec.get("audio_selector") or "bestaudio[ext=m4a]"
                    )
                    options["outtmpl"] = str(
                        output_dir / f"{stem}-{process_id}-audio.%(ext)s"
                    )
                    options["progress_hooks"] = [
                        _progress_hook(
                            progress_path,
                            cancel_path,
                            offset=45.0,
                            scale=0.45,
                        )
                    ]
                    with yt_dlp.YoutubeDL(options) as ydl:
                        ydl.download([media["source_url"]])
                    audio_files = _new_media_files(output_dir, after_video)
                    if not audio_files:
                        raise RuntimeError("最高音质音频流下载失败")
                    audio_path = max(audio_files, key=lambda path: path.stat().st_mtime)
                    target = _unique_path(output_dir / f"{stem}-{process_id}.mp4")
                    _write_progress(progress_path, 90.0, "正在合并音画")
                    return json.dumps(
                        {
                            "filename": target.name,
                            "path": str(target),
                            "merge_video_path": str(video_path),
                            "merge_audio_path": str(audio_path),
                            "message": f"已保存到“文件”App/langbai解析/{target.name}",
                        },
                        ensure_ascii=False,
                    )
                with yt_dlp.YoutubeDL(options) as ydl:
                    ydl.download([media["source_url"]])
            created = _new_media_files(output_dir, before)
            if not created:
                raise RuntimeError("下载完成但没有找到输出文件")
            result_path = max(created, key=lambda path: path.stat().st_mtime)
    except Exception:
        _cleanup_new_files(output_dir, before)
        raise

    _write_progress(progress_path, 100.0, "下载完成")
    return json.dumps(
        {
            "filename": result_path.name,
            "path": str(result_path),
            "message": f"已保存到“文件”App/langbai解析/{result_path.name}",
        },
        ensure_ascii=False,
    )


def version(_: str) -> str:
    return json.dumps({"version": yt_dlp.version.__version__})


def clear_session(_: str) -> str:
    global _IESDOUYIN_TTWID
    _CACHE.clear()
    _IESDOUYIN_TTWID = None
    for path in Path(tempfile.gettempdir()).glob("langbai-bilibili-*.txt"):
        with contextlib.suppress(OSError):
            path.unlink()
    return json.dumps({"cleared": True})


def _safe_filename(value: str) -> str:
    result = re.sub(r"[\\/:*?\"<>|\r\n]+", "_", value).strip()[:160]
    return result or "langbai-media"


def _new_media_files(output_dir: Path, before: set[Path]) -> list[Path]:
    return [
        path
        for path in output_dir.iterdir()
        if path.is_file()
        and path.resolve() not in before
        and path.suffix not in {".part", ".ytdl", ".temp"}
    ]


def _cleanup_new_files(output_dir: Path, before: set[Path]) -> None:
    for path in output_dir.iterdir():
        if path.is_file() and path.resolve() not in before:
            with contextlib.suppress(OSError):
                path.unlink()


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(2, 10_000):
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        if not candidate.exists():
            return candidate
    return path.with_name(f"{path.stem}-{uuid.uuid4().hex[:8]}{path.suffix}")

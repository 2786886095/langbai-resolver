"""Read a single public X post from the JSON already included in its HTML.

Bundled unchanged in the iOS Python runtime; no network or JS execution here.
"""
import json
import re
from urllib.parse import parse_qs, urlsplit

_HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com", "m.twitter.com"}
_STATUS = re.compile(r"/(?:(?:[a-zA-Z0-9_]{1,15}|i/web)/status(?:es)?|statuses)/([0-9]{1,20})(?:/(?:video|photo)/[1-9][0-9]*)?/?")
_VALUE = re.compile(r'(?:^|[,{])\s*value\s*:\s*(?="\{\\"data\\")')


def status_id(url):
    try:
        p = urlsplit(url)
        if p.scheme not in {"https", "http"} or p.netloc.lower() not in _HOSTS:
            return None
        match = _STATUS.fullmatch(p.path)
        return match.group(1) if match else None
    except ValueError:
        return None


def page_url(url):
    """Drop tracking parameters and photo viewer suffix, keep the real post handle."""
    if not status_id(url):
        raise ValueError("无效的 X 帖子链接")
    path = re.sub(r"/(?:photo|video)/[0-9]+/?$", "", urlsplit(url).path).rstrip("/")
    return "https://x.com" + path


def _object(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _positive(value):
    return value if type(value) is int and value > 0 else None


def _media_url(url, host, prefix="/"):
    if not isinstance(url, str) or len(url) > 4096:
        return None
    try:
        p = urlsplit(url)
        if p.scheme == "https" and p.netloc.lower() == host and p.path.startswith(prefix) and not any(c in url for c in "\r\n\\"):
            return url
    except ValueError:
        pass
    return None


def _card_items(card):
    for b in _list(_object(_object(card).get("legacy")).get("binding_values")):
        if _object(b).get("key") != "unified_card":
            continue
        try:
            obj = _object(json.loads(_object(b.get("value")).get("string_value")))
        except (TypeError, ValueError, RecursionError):
            continue
        # Cards also contain store icons and ads. Select displayed media components only.
        objects, entities = _object(obj.get("component_objects")), _object(obj.get("media_entities"))
        for key in _list(obj.get("components")):
            component = _object(objects.get(key)) if isinstance(key, str) else {}
            if component.get("type") == "media":
                entity_id = _object(component.get("data")).get("id")
                if isinstance(entity_id, str):
                    yield entities.get(entity_id)


def _asset(entity):
    e = _object(entity)
    if _object(e.get("ext_media_availability")).get("status") not in {None, "Available"}:
        return None
    kind = e.get("type")
    if kind == "photo":
        url = _media_url(e.get("media_url_https"), "pbs.twimg.com", "/media/")
        if not url:
            return None
        p = urlsplit(url)
        ext = parse_qs(p.query).get("format", [p.path.rpartition(".")[2]])[0].lower()
        if ext not in {"jpeg", "jpg", "png", "webp", "avif", "gif"}:
            return None
        dims = _object(e.get("original_info"))
        return dict(kind="image", url=url, extension=ext, preview_url=url,
                    width=_positive(dims.get("width")), height=_positive(dims.get("height")), bitrate_kbps=None)
    if kind not in ("video", "animated_gif"):
        return None
    variants = []
    for v in _list(_object(e.get("video_info")).get("variants")):
        if _object(v).get("content_type") != "video/mp4":
            continue
        url = _media_url(v.get("url"), "video.twimg.com")
        if url and urlsplit(url).path.endswith(".mp4"):
            variants.append((_positive(v.get("bitrate")) or 0, url))
    if not variants:
        return None
    renditions = []
    for bitrate, url in sorted(set(variants), reverse=True):
        size = re.search(r"/([0-9]{1,5})x([0-9]{1,5})/", urlsplit(url).path)
        renditions.append(dict(url=url, width=int(size[1]) if size else None,
                               height=int(size[2]) if size else None, bitrate_kbps=bitrate // 1000 or None))
    poster = _media_url(e.get("media_url_https"), "pbs.twimg.com")
    duration = _positive(_object(e.get("video_info")).get("duration_millis"))
    return dict(kind="video", extension="mp4", preview_url=poster, variants=renditions,
                animated=kind == "animated_gif", duration_seconds=duration // 1000 if duration else None,
                **renditions[0])


def parse_post(html, post_id):
    """Return the requested post only. Never traverse replies, quotes or related items."""
    decoder = json.JSONDecoder()
    for match in _VALUE.finditer(html):
        try:
            packed, _ = decoder.raw_decode(html, match.end())
            data = _object(json.loads(packed)).get("data")
        except (ValueError, TypeError, RecursionError):
            continue
        wrapper = _object(_object(data).get("tweet_result_by_rest_id"))
        if wrapper.get("rest_id") != post_id:
            continue
        tweet = _object(wrapper.get("result"))
        if tweet.get("__typename") != "Tweet" or tweet.get("rest_id") != post_id:
            continue
        user = _object(_object(_object(tweet.get("core")).get("user_results")).get("result"))
        if _object(user.get("privacy")).get("protected") is True:
            return {"title": "", "creator": None, "assets": []}
        assets, seen = [], set()
        items = _list(tweet.get("media_entities2"))
        if not items:
            legacy = _object(tweet.get("legacy"))
            items = _list(_object(legacy.get("extended_entities")).get("media"))
        items = [*items, *_card_items(tweet.get("card"))]
        for item in items:
            asset = _asset(item)
            if asset and asset["url"] not in seen:
                seen.add(asset["url"])
                assets.append(asset)
        title = _object(tweet.get("details")).get("full_text") or _object(tweet.get("legacy")).get("full_text")
        creator = _object(user.get("core")).get("name")
        return {"title": title if isinstance(title, str) else f"X 帖子 {post_id}",
                "creator": creator if isinstance(creator, str) else None, "assets": assets,
                "fallback_video": any(_object(i).get("type") in ("video", "animated_gif")
                                      and _object(_object(i).get("ext_media_availability")).get("status") in (None, "Available")
                                      for i in items)}
    return None

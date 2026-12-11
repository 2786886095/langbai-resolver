"""X may include video from replies in an otherwise photo-only post's HTML."""
import asyncio
from contextlib import contextmanager
import json
from pathlib import Path

import httpx
import pytest
import yt_dlp

from app.config import Settings
from app.services import x_public_media as public
from app.services.extractor import ResolverService


URL = "https://x.com/Interior/status/463440424141459456"
ID = public.status_id(URL)


def photo(name="one"):
    return {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/" + name + ".png"}


def clip():
    return {
        "type": "video",
        "media_url_https": "https://pbs.twimg.com/ext_tw_video_thumb/poster.jpg",
        "video_info": {"variants": [
            {"content_type": "application/x-mpegURL", "url": "https://video.twimg.com/post.m3u8"},
            {"content_type": "video/mp4", "bitrate": 256000, "url": "https://video.twimg.com/320x180/post.mp4"},
            {"content_type": "video/mp4", "bitrate": 1280000, "url": "https://video.twimg.com/1280x720/post.mp4?tag=1"},
        ]},
    }


def html(items, *, tweet_id=ID, **fields):
    tweet = dict(__typename="Tweet", rest_id=tweet_id, media_entities2=items, **fields)
    data = {"data": {"tweet_result_by_rest_id": {"rest_id": tweet_id, "result": tweet}}}
    return "<script>a={key:'payload',value:" + json.dumps(json.dumps(data)) + "};</script>"


def resolve_page(monkeypatch, body, *, status=200, url=URL):
    service = ResolverService(Settings.from_env())

    @contextmanager
    def stream(client, method, target, **kw):
        assert method == "GET" and target == URL
        assert "cookie" not in {k.lower() for k in kw["headers"]}
        yield httpx.Response(status, content=body, request=httpx.Request(method, target))

    monkeypatch.setattr("app.services.extractor.stream_public_response", stream)
    monkeypatch.setattr("app.services.extractor.validate_public_url", lambda value, _allow=False: value)
    try:
        media = asyncio.run(service.resolve(url))
        return service.get(media.media_id)
    finally:
        service.shutdown()


def test_post_scope_and_exact_photo_urls(monkeypatch):
    fragment = '<video src="https://video.twimg.com/reply.mp4"></video>'
    content = html([clip()], tweet_id="777") + fragment + html([photo("a"), photo("b"), photo("a")])
    result = resolve_page(monkeypatch, content, url=URL + "/photo/2?s=20")
    assert [o.kind.value for o in result.media.options] == ["image", "image"]
    assert [s.direct_url for s in result.specs.values()] == [photo("a")["media_url_https"], photo("b")["media_url_https"]]


def test_post_video_and_album_keep_separate_sources(monkeypatch):
    result = resolve_page(monkeypatch, html([photo(), clip()]))
    assert result.specs["video:2:1"].direct_url.endswith("1280x720/post.mp4?tag=1")
    assert result.specs["video:2:1"].option.resolution == "1280x720"
    assert result.specs["video:2:2"].direct_url.endswith("320x180/post.mp4")
    assert result.specs["audio:2:mp3:192"].extractor_source_url == result.specs["video:2:1"].direct_url
    assert result.specs["image:cover:2"].direct_url.endswith("poster.jpg")
    assert result.specs["image:1"].option.extension == "png"


def test_card_selects_displayed_media_only():
    card = {"components": ["media_1", "button"],
            "component_objects": {"media_1": {"type": "media", "data": {"id": "v"}}},
            "media_entities": {"unrelated": photo(), "v": clip()}}
    binding = {"key": "unified_card", "value": {"string_value": json.dumps(card)}}
    result = public.parse_post(html([], card={"legacy": {"binding_values": [binding]}}), ID)
    assert [a["kind"] for a in result["assets"]] == ["video"]


def test_unsupported_status_hosts_and_tracking():
    assert not public.status_id("https://example.org/person/status/124")
    assert not public.status_id("https://x.com/settings/profile")
    assert not public.status_id("https://user@x.com/i/status/124")
    assert public.page_url("https://mobile.twitter.com/i/web/status/124?ref=x") == "https://x.com/i/web/status/124"


@pytest.mark.parametrize("candidate", [
    {"type": "photo", "media_url_https": "https://pbs.twimg.com.evil.example/media/x.png"},
    {"type": "photo", "media_url_https": "https://pbs.twimg.com/profile_images/avatar.png"},
    {**photo(), "ext_media_availability": {"status": "Unavailable"}},
    {"type": "video", "video_info": {"variants": [
        {"content_type": "video/mp4", "url": "https://localhost/movie.mp4"}
    ]}},
])
def test_unsupported_or_unavailable_media_filtered(candidate):
    assert public.parse_post(html([candidate]), ID)["assets"] == []


def test_text_post_with_reply_media_does_not_fall_through(monkeypatch):
    with pytest.raises(yt_dlp.utils.DownloadError, match="没有可公开下载"):
        resolve_page(monkeypatch, html([]) + html([clip()], tweet_id="999"))


def test_refused_page_reports_status_without_fallback(monkeypatch):
    with pytest.raises(yt_dlp.utils.DownloadError, match="HTTP 403"):
        resolve_page(monkeypatch, "", status=403)


def test_unknown_markup_does_not_sniff_avatars_or_reply_videos(monkeypatch):
    def unsupported(*args, **kwargs):
        raise yt_dlp.utils.DownloadError("unsupported")

    monkeypatch.setattr(ResolverService, "_resolve_with_ytdlp", unsupported)
    with pytest.raises(yt_dlp.utils.DownloadError, match="未能获取该 X 帖子"):
        resolve_page(monkeypatch, '<video src="https://video.twimg.com/reply.mp4"></video>')


def test_ios_bundles_the_same_standalone_parser():
    root = Path(__file__).resolve().parents[2]
    assert (root / "client/ios/Runner/app/x_public_media.py").read_text("utf-8") == Path(public.__file__).read_text("utf-8")

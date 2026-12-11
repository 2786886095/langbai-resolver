import asyncio
import json
import socket
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import yt_dlp

from app.config import settings
from app.services import extractor
from app.services.extractor import ResolverService, _may_send_douyin_cookie


POST = "7718009486174625201"
SHORT = "https://v.douyin.com/a-share/"
VIDEO = f"https://www.douyin.com/video/{POST}"
NOTE = f"https://www.douyin.com/note/{POST}"
SHARE = f"https://www.iesdouyin.com/share/video/{POST}/"
SHELL = '<html><script>window._ROUTER_DATA={"loaderData":{}};</script></html>'


@pytest.fixture
def service():
    resolver = ResolverService(settings)
    yield resolver
    resolver.shutdown()


def install(monkeypatch, service, *, source, html=SHELL, response=None):
    calls = []
    def fetch(url, cookie=None):
        calls.append((url, cookie))
        if len(calls) == 1:
            if source == SHORT:
                assert url == SHORT
                return SHARE, html
            assert "/share/" in url
            return url, html
        assert len(calls) == 2
        assert urlsplit(url).hostname == "www.iesdouyin.com"
        assert urlsplit(url).path == "/web/api/v2/aweme/slidesinfo/"
        assert parse_qs(urlsplit(url).query)["aweme_ids"] == [f"[{POST}]"]
        assert cookie is None
        return url, json.dumps(response)

    monkeypatch.setattr(service, "_fetch_douyin_page", fetch)
    monkeypatch.setattr(extractor, "validate_public_url", lambda url, _fake: url)
    return calls


def test_current_public_json_reuses_redirect_and_prefers_original_download(monkeypatch, service):
    video = {
        "download_addr": {"url_list": ["https://cdn.example/authorized.mp4"]},
        "play_addr": {"url_list": ["https://cdn.example/play.mp4"]},
        "cover": {"url_list": ["https://cdn.example/cover.jpg"]},
    }
    entry = {"aweme_id": POST, "desc": "原作品", "video": video,
             "video_control": {"allow_download": True}}
    calls = install(monkeypatch, service, source=SHORT, response={
        "status_code": 0, "aweme_details": [{"aweme_id": "not-the-post"}, entry]
    })
    result = service._resolve_douyin_share(SHORT, "any_user_cookie")
    assert [pair[0] for pair in calls[:1]] == [SHORT]
    assert len(calls) == 2
    assert result.media.source_url == VIDEO
    assert result.media.title == "原作品"
    spec = result.specs["video:douyin-share"]
    assert spec.direct_url == "https://cdn.example/authorized.mp4"
    assert spec.fallback_urls == ("https://cdn.example/play.mp4",)


def test_layout_data_may_have_notes_in_second_route(monkeypatch, service):
    image_urls = [f"https://cdn.example/{n}.webp" for n in range(25)]
    gallery = {"aweme_id": POST, "images": [{"url_list": [u]} for u in image_urls],
               "video": {"play_addr": {"url_list": ["https://cdn.example/slideshow.mp4"]}}}
    data = {"loaderData": {
        "video": {"videoInfoRes": {"item_list": [{"aweme_id": "wrong"}]}},
        "note": {"noteInfoRes": {"item_list": [gallery]}}
    }}
    html = "<script>\nwindow._ROUTER_DATA=" + json.dumps(data) + "; void 0;</script>"
    calls = install(monkeypatch, service, source=NOTE, html=html)
    result = service._resolve_douyin_share(NOTE)
    assert len(calls) == 1
    assert [x.preview_url for x in result.media.options] == image_urls
    assert all(x.kind.value == "image" for x in result.media.options)
    assert result.media.thumbnail_url == image_urls[0]


@pytest.mark.parametrize("flags", [
    {"video_control": {"allow_download": False}, "prevent_download": False},
    {"prevent_download": True}
])
def test_explicit_save_restriction_returns_metadata_but_no_job(monkeypatch, service, flags):
    entry = {"aweme_id": POST, "desc": "作品", "author": {"nickname": "作者"}, **flags,
             "images": [{"url_list": ["https://cdn.example/photo.webp"]}],
             "video": {"play_addr": {"url_list": ["https://cdn.example/play.mp4"]}}}
    install(monkeypatch, service, source=SHORT, response={"status_code": 0, "aweme_details": [entry]})
    monkeypatch.setattr(service, "_resolve_with_ytdlp", lambda *_: pytest.fail("unexpected fallback"))
    result = asyncio.run(service.resolve(SHORT))
    assert result.creator == "作者" and result.title == "作品"
    assert not result.options and not service._cache[result.media_id].specs
    assert "保存" in result.warnings[0]


def test_filtered_id_stops_without_fallback_or_recommendation(monkeypatch, service):
    install(monkeypatch, service, source=NOTE, response={
        "status_code": 0, "filter_list": [{"aweme_id": POST, "reason": 8}],
        "aweme_details": [{"aweme_id": "wrong", "images": [{"url_list": ["https://cdn.example/x"]}]}]
    })
    monkeypatch.setattr(service, "_resolve_with_ytdlp", lambda *_: pytest.fail("unexpected fallback"))
    with pytest.raises(yt_dlp.utils.DownloadError, match="未公开返回"):
        asyncio.run(service.resolve(NOTE))


def test_cookie_only_on_standard_https_douyin_web_origins():
    assert _may_send_douyin_cookie("https://v.douyin.com/s/")
    for url in ("http://v.douyin.com/s/", "https://www.douyin.com:8080/",
                "https://www.iesdouyin.com/share/video/", "https://douyin.com.example/"):
        assert not _may_send_douyin_cookie(url)


def test_readonly_gallery_uses_slides_context_and_keeps_display_only_urls(monkeypatch, service):
    urls = [f"https://p96-sign.douyinpic.com/post/{n}.webp" for n in (1, 2, 3)]
    row = {"aweme_id": POST, "aweme_type": 0, "prevent_download": True,
           "images": [{"url_list": ["https://not-douyin.test/x", u], "download_url_list": ["https://cdn.example/download"]} for u in urls]}
    calls = install(monkeypatch, service, source=NOTE, response={"status_code": 0, "aweme_details": [row]})
    entry = service._resolve_douyin_share(NOTE)
    assert calls[0][0] == f"https://www.iesdouyin.com/share/slides/{POST}/"
    assert parse_qs(urlsplit(calls[1][0]).query)["request_source"] == ["200"]
    assert len(calls) == 2 and entry.media.source_url == NOTE
    assert entry.media.preview_image_urls == urls and not entry.specs and not entry.media.options


def test_share_redirect_rebuilds_request_without_resending_session(monkeypatch, service):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
    ])
    requests = []
    def respond(request):
        requests.append((str(request.url), request.headers.get("cookie")))
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": SHARE})
        return httpx.Response(200, text=SHELL)
    client = httpx.Client
    monkeypatch.setattr(extractor.httpx, "Client",
                        lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    assert service._fetch_douyin_page(SHORT, "test_session=fixture") == (SHARE, SHELL)
    assert requests == [(SHORT, "test_session=fixture"), (SHARE, None)]

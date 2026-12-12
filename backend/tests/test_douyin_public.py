import asyncio
import json
import socket
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import yt_dlp

from app.config import settings
from app.services import extractor
from app.services.extractor import (
    ResolverService,
    _clean_netscape_cookies,
    _may_send_douyin_cookie,
)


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


def install(
    monkeypatch,
    service,
    *,
    source,
    html=SHELL,
    response=None,
    retry_response=None,
    ssr_html=SHELL,
):
    calls = []

    def fetch(url, cookie=None):
        calls.append((url, cookie))
        if len(calls) == 1:
            if source == SHORT:
                assert url == SHORT
                return SHARE, html
            assert "/share/" in url
            return url, html
        assert len(calls) in (2, 3)
        assert urlsplit(url).hostname == "www.iesdouyin.com"
        assert urlsplit(url).path == "/web/api/v2/aweme/slidesinfo/"
        assert parse_qs(urlsplit(url).query)["aweme_ids"] == [f"[{POST}]"]
        assert cookie is None
        payload = response if len(calls) == 2 else (
            response if retry_response is None else retry_response
        )
        return url, json.dumps(payload)

    monkeypatch.setattr(service, "_fetch_douyin_page", fetch)
    monkeypatch.setattr(service, "_fetch_douyin_video_ssr", lambda _vid: ssr_html)
    monkeypatch.setattr(extractor, "validate_public_url", lambda url, _fake: url)
    return calls


def test_current_public_json_prefers_watermark_free_play_addr_over_watermarked_download_addr(
    monkeypatch, service
):
    video = {
        "width": 720,
        "height": 1280,
        "download_addr": {
            "url_list": ["https://api-play.amemv.com/aweme/v1/play/?video_id=abc&watermark=1"]
        },
        "play_addr": {
            "width": 720,
            "height": 1280,
            "data_size": 4000000,
            "url_list": ["https://cdn.example/clean-720p.mp4"],
        },
        "origin_cover": {"url_list": ["https://cdn.example/origin-cover.jpg"]},
        "cover": {"url_list": ["https://cdn.example/small-cover.jpg"]},
    }
    entry = {
        "aweme_id": POST,
        "desc": "原作品",
        "video": video,
        "video_control": {"allow_download": True},
    }
    calls = install(
        monkeypatch,
        service,
        source=SHORT,
        response={"status_code": 0, "aweme_details": [{"aweme_id": "not-the-post"}, entry]},
    )
    result = service._resolve_douyin_share(SHORT, "any_user_cookie")
    assert [pair[0] for pair in calls[:1]] == [SHORT]
    assert len(calls) == 2
    assert result.media.source_url == VIDEO
    assert result.media.title == "原作品"
    assert result.media.thumbnail_url == "https://cdn.example/origin-cover.jpg"
    spec = result.specs["video:douyin-share"]
    assert spec.direct_url == "https://cdn.example/clean-720p.mp4"
    assert spec.headers and "User-Agent" in spec.headers


def test_douyin_multi_bitrate_sorts_highest_quality_and_h264_first(monkeypatch, service):
    video = {
        "width": 720,
        "height": 1280,
        "play_addr": {
            "width": 1600,
            "height": 720,
            "data_size": 10879140,
            "url_list": ["https://cdn.example/h264-720p.mp4"],
        },
        "bit_rate": [
            {
                "gear_name": "adapt_lowest_720_1",
                "is_h265": 1,
                "FPS": 30,
                "bit_rate": 600000,
                "play_addr": {
                    "width": 1600,
                    "height": 720,
                    "data_size": 4088992,
                    "url_list": ["https://cdn.example/h265-720p.mp4"],
                },
            },
            {
                "gear_name": "adapt_1080",
                "is_h265": 0,
                "FPS": 60,
                "bit_rate": 2400000,
                "play_addr": {
                    "width": 1920,
                    "height": 1080,
                    "data_size": 18000000,
                    "url_list": ["https://cdn.example/h264-1080p.mp4"],
                },
            },
        ],
    }
    entry = {
        "aweme_id": POST,
        "desc": "多码率测试",
        "video": video,
        "music": {"title": "测试配乐", "play_url": {"url_list": ["https://cdn.example/bgm.mp3"]}},
    }
    install(monkeypatch, service, source=SHORT, response={"status_code": 0, "aweme_details": [entry]})
    result = service._resolve_douyin_share(SHORT)
    video_options = [o for o in result.media.options if o.kind.value == "video"]
    audio_options = [o for o in result.media.options if o.kind.value == "audio"]
    assert len(video_options) == 3
    assert video_options[0].id == "video:douyin-share"
    assert "1080p" in video_options[0].label
    assert "H.264" in video_options[0].label
    assert "H.264" in video_options[1].label
    assert "H.265" in video_options[2].label
    assert len(audio_options) == 1
    assert audio_options[0].id == "audio:douyin-music"


def test_layout_data_may_have_notes_in_second_route(monkeypatch, service):
    image_urls = [f"https://cdn.example/{n}.webp" for n in range(25)]
    gallery = {
        "aweme_id": POST,
        "images": [{"url_list": [u]} for u in image_urls],
        "video": {"play_addr": {"url_list": ["https://cdn.example/slideshow.mp4"]}},
    }
    data = {
        "loaderData": {
            "video": {"videoInfoRes": {"item_list": [{"aweme_id": "wrong"}]}},
            "note": {"noteInfoRes": {"item_list": [gallery]}},
        }
    }
    html = "<script>\nwindow._ROUTER_DATA=" + json.dumps(data) + "; void 0;</script>"
    calls = install(monkeypatch, service, source=NOTE, html=html)
    result = service._resolve_douyin_share(NOTE)
    assert len(calls) == 1
    assert [x.preview_url for x in result.media.options] == image_urls
    assert all(x.kind.value == "image" for x in result.media.options)
    assert result.media.thumbnail_url == image_urls[0]


@pytest.mark.parametrize(
    "flags",
    [
        {
            "video_control": {
                "allow_download": False,
                "download_info": {
                    "fail_info": {
                        "code": 290002,
                        "msg": "视频暂时无法保存，链接已复制",
                        "reason": "isolation_content",
                    }
                },
            },
            "prevent_download": False,
        },
        {"prevent_download": True},
    ],
)
def test_public_video_with_share_isolation_flag_still_resolves_watermark_free_play_addr(
    monkeypatch, service, flags
):
    entry = {
        "aweme_id": POST,
        "desc": "公开作品",
        "author": {"nickname": "作者"},
        **flags,
        "video": {
            "width": 1600,
            "height": 720,
            "play_addr": {
                "width": 1600,
                "height": 720,
                "data_size": 10879140,
                "url_list": ["https://cdn.example/public-clean.mp4"],
            },
        },
    }
    install(monkeypatch, service, source=SHORT, response={"status_code": 0, "aweme_details": [entry]})
    monkeypatch.setattr(service, "_resolve_with_ytdlp", lambda *_: pytest.fail("unexpected fallback"))
    result = asyncio.run(service.resolve(SHORT))
    assert result.creator == "作者" and result.title == "公开作品"
    assert any(o.kind.value == "video" for o in result.options)
    spec = service._cache[result.media_id].specs["video:douyin-share"]
    assert spec.direct_url == "https://cdn.example/public-clean.mp4"


def test_filtered_id_stops_without_fallback_or_recommendation(monkeypatch, service):
    install(
        monkeypatch,
        service,
        source=NOTE,
        response={
            "status_code": 0,
            "filter_list": [{"aweme_id": POST, "reason": 8}],
            "aweme_details": [
                {"aweme_id": "wrong", "images": [{"url_list": ["https://cdn.example/x"]}]}
            ],
        },
    )
    monkeypatch.setattr(service, "_resolve_with_ytdlp", lambda *_: pytest.fail("unexpected fallback"))
    with pytest.raises(yt_dlp.utils.DownloadError, match="未公开返回"):
        asyncio.run(service.resolve(NOTE))


def test_cookie_only_on_standard_https_douyin_web_origins():
    assert _may_send_douyin_cookie("https://v.douyin.com/s/")
    for url in (
        "http://v.douyin.com/s/",
        "https://www.douyin.com:8080/",
        "https://www.iesdouyin.com/share/video/",
        "https://douyin.com.example/",
    ):
        assert not _may_send_douyin_cookie(url)


def test_public_gallery_with_isolation_flag_exposes_downloadable_images(monkeypatch, service):
    urls = [f"https://p96-sign.douyinpic.com/post/{n}.webp" for n in (1, 2, 3)]
    row = {
        "aweme_id": POST,
        "aweme_type": 0,
        "prevent_download": False,
        "video_control": {"allow_download": False},
        "images": [{"url_list": [u]} for u in urls],
        "video": {"play_addr": {"url_list": ["https://cdn.example/bgm.mp3"]}},
    }
    calls = install(monkeypatch, service, source=NOTE, response={"status_code": 0, "aweme_details": [row]})
    entry = service._resolve_douyin_share(NOTE)
    assert calls[0][0] == f"https://www.iesdouyin.com/share/slides/{POST}/"
    assert parse_qs(urlsplit(calls[1][0]).query)["request_source"] == ["200"]
    assert len(calls) == 2 and entry.media.source_url == NOTE
    assert entry.media.preview_image_urls == urls
    image_options = [o for o in entry.media.options if o.kind.value == "image"]
    audio_options = [o for o in entry.media.options if o.kind.value == "audio"]
    assert [o.preview_url for o in image_options] == urls
    assert len(audio_options) == 1


def test_share_redirect_rebuilds_request_without_resending_session(monkeypatch, service):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    requests = []

    def respond(request):
        requests.append((str(request.url), request.headers.get("cookie")))
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": SHARE})
        return httpx.Response(200, text=SHELL)

    client = httpx.Client
    monkeypatch.setattr(
        extractor.httpx,
        "Client",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    assert service._fetch_douyin_page(SHORT, "test_session=fixture") == (SHARE, SHELL)
    assert requests == [(SHORT, "test_session=fixture"), (SHARE, None)]


def test_xiaohongshu_parses_video_and_images_and_rejects_404(monkeypatch, service):
    state = {
        "note": {
            "noteDetailMap": {
                "abc123": {
                    "note": {
                        "noteId": "abc123",
                        "title": "小红书测试视频",
                        "user": {"nickname": "测试博主"},
                        "video": {
                            "capa": {"duration": 22},
                            "media": {
                                "stream": {
                                    "h264": [
                                        {
                                            "masterUrl": "http://sns-video-bd.xhscdn.com/test.mp4",
                                            "width": 1080,
                                            "height": 1920,
                                            "size": 5200000,
                                        }
                                    ]
                                }
                            },
                        },
                        "imageList": [{"urlDefault": "http://sns-webpic-qc.xhscdn.com/cover.webp"}],
                    }
                }
            }
        }
    }
    html = (
        "<html><script>window.__INITIAL_STATE__="
        + json.dumps(state, ensure_ascii=False).replace('"测试博主"', '"测试博主","empty":undefined')
        + ";</script></html>"
    )
    monkeypatch.setattr(
        service,
        "_fetch_xiaohongshu_page",
        lambda _u, _c=None: ("https://www.xiaohongshu.com/explore/abc123", html),
    )
    entry = service._resolve_xiaohongshu_share("https://www.xiaohongshu.com/explore/abc123")
    assert entry.media.platform == "Xiaohongshu"
    assert entry.media.title == "小红书测试视频"
    assert entry.media.creator == "测试博主"
    assert entry.specs["video:xhs"].direct_url == "https://sns-video-bd.xhscdn.com/test.mp4"

    monkeypatch.setattr(
        service,
        "_fetch_xiaohongshu_page",
        lambda _u, _c=None: (
            "https://www.xiaohongshu.com/404?error_code=300031",
            "<html>你访问的页面不见了</html>",
        ),
    )
    with pytest.raises(yt_dlp.utils.DownloadError, match="xsec_token"):
        service._resolve_xiaohongshu_share("https://www.xiaohongshu.com/explore/abc123")


def test_netscape_cookies_are_strictly_scoped_to_target_domain():
    raw = "\n".join(
        [
            "# Netscape HTTP Cookie File",
            ".youtube.com\tTRUE\t/\tTRUE\t1900000000\tSAPISID\tyt-secret",
            ".douyin.com\tTRUE\t/\tTRUE\t1900000000\tsessionid\tdy-secret",
            ".evil.example\tTRUE\t/\tTRUE\t1900000000\tstolen\tbad",
        ]
    )
    yt_only = _clean_netscape_cookies(raw, "https://www.youtube.com/watch?v=YE7VzlLtp-4")
    assert yt_only is not None
    assert "SAPISID\tyt-secret" in yt_only
    assert "dy-secret" not in yt_only
    assert "evil.example" not in yt_only


def test_douyin_note_recovers_via_slidesinfo_mobile_params_when_reason_8(
    monkeypatch, service
):
    webp_url = "https://p26-sign.douyinpic.com/tos/img~tplv-dy-lqen-new:1440:1920:q80.webp"
    jpeg_url = "https://p26-sign.douyinpic.com/tos/img~tplv-dy-lqen-new:1440:1920:q80.jpeg"
    water_url = "https://p26-sign.douyinpic.com/tos/img~tplv-dy-lqen-new-water:1440:1920:q80.jpeg"
    bgm_url = "https://sf11-cdn-tos.douyinstatic.com/obj/ies-music/7381756789089372965.mp3"
    calls = install(
        monkeypatch,
        service,
        source=NOTE,
        response={
            "status_code": 0,
            "aweme_details": None,
            "filter_list": [{"aweme_id": POST, "reason": 8}],
        },
        retry_response={
            "status_code": 0,
            "filter_list": [],
            "aweme_details": [
                {
                    "aweme_id": POST,
                    "aweme_type": 68,
                    "desc": "单图图文作品",
                    "author": {"nickname": "说 猎哪了"},
                    "images": [
                        {
                            "url_list": [webp_url, jpeg_url],
                            "download_url_list": [water_url],
                        }
                    ],
                    "music": {"title": "原声歌曲", "play_url": {"url_list": [bgm_url]}},
                }
            ],
        },
    )
    monkeypatch.setattr(
        service, "_fetch_douyin_video_ssr", lambda _vid: pytest.fail("should not need SSR")
    )
    entry = service._resolve_douyin_share(NOTE)
    assert len(calls) == 3
    retry_qs = parse_qs(urlsplit(calls[2][0]).query)
    assert retry_qs["aid"] == ["1128"]
    assert "request_source" not in retry_qs
    assert entry.media.source_url == NOTE
    assert entry.media.title == "单图图文作品"
    assert entry.specs["image:1"].direct_url == jpeg_url
    assert entry.specs["audio:douyin-music"].direct_url == bgm_url


def test_douyin_note_recovers_via_video_ssr_when_slidesinfo_returns_filter_reason_8(
    monkeypatch, service
):
    webp_url = "https://p26-sign.douyinpic.com/tos/img~tplv-dy-lqen-new:1440:1920:q80.webp"
    jpeg_url = "https://p26-sign.douyinpic.com/tos/img~tplv-dy-lqen-new:1440:1920:q80.jpeg"
    water_url = "https://p26-sign.douyinpic.com/tos/img~tplv-dy-lqen-new-water:1440:1920:q80.jpeg"
    bgm_url = "https://sf11-cdn-tos.douyinstatic.com/obj/ies-music/7381756789089372965.mp3"
    ssr_router = {
        "loaderData": {
            "video_(id)/page": {
                "videoInfoRes": {
                    "item_list": [
                        {
                            "aweme_id": POST,
                            "aweme_type": 2,
                            "desc": "单图图文作品",
                            "author": {"nickname": "测试作者"},
                            "images": [
                                {
                                    "url_list": [webp_url, jpeg_url],
                                    "download_url_list": [water_url],
                                }
                            ],
                            "music": {"title": "原声歌曲"},
                            "video": {
                                "play_addr": {
                                    "uri": bgm_url,
                                    "url_list": [
                                        f"https://aweme.snssdk.com/aweme/v1/playwm/?video_id={bgm_url}&ratio=720p"
                                    ],
                                }
                            },
                        }
                    ],
                    "filter_list": [],
                }
            }
        }
    }
    ssr_html = f"<html><script>window._ROUTER_DATA={json.dumps(ssr_router)};</script></html>"
    install(
        monkeypatch,
        service,
        source=NOTE,
        response={
            "status_code": 0,
            "aweme_details": None,
            "filter_list": [{"aweme_id": POST, "reason": 8}],
        },
        ssr_html=ssr_html,
    )
    entry = service._resolve_douyin_share(NOTE)
    assert entry.media.source_url == NOTE
    assert entry.media.title == "单图图文作品"
    assert entry.media.creator == "测试作者"
    assert entry.specs["image:1"].direct_url == jpeg_url
    assert webp_url in entry.specs["image:1"].fallback_urls
    assert water_url not in entry.specs["image:1"].fallback_urls
    assert entry.specs["audio:douyin-music"].direct_url == bgm_url
    assert all(o.kind.value != "video" for o in entry.media.options)


def test_douyin_ssr_terminal_filter_list_raises_unavailable_without_ytdlp(
    monkeypatch, service
):
    ssr_router = {
        "loaderData": {
            "video_(id)/page": {
                "videoInfoRes": {
                    "item_list": [],
                    "filter_list": [
                        {"aweme_id": POST, "filter_reason": "SYSTEM_ITEM_NOT_EXIST"}
                    ],
                }
            }
        }
    }
    ssr_html = f"<html><script>window._ROUTER_DATA={json.dumps(ssr_router)};</script></html>"
    install(
        monkeypatch,
        service,
        source=NOTE,
        response={"status_code": 0, "filter_list": [{"aweme_id": POST, "reason": 8}]},
        ssr_html=ssr_html,
    )
    monkeypatch.setattr(
        service, "_resolve_with_ytdlp", lambda *_: pytest.fail("unexpected fallback")
    )
    with pytest.raises(yt_dlp.utils.DownloadError, match="未公开返回"):
        asyncio.run(service.resolve(NOTE))

"""Source-level iOS bridge tests; run with the repository's Python/yt-dlp dependencies."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / "Runner" / "app"
sys.path.insert(0, str(APP))
import resolver_bridge as bridge


class PublicBridgeTests(unittest.TestCase):
    uid = "7123456789012345678"
    source = "https://www.douyin.com/note/" + uid
    video_source = "https://www.douyin.com/video/" + uid

    def tearDown(self):
        bridge._CACHE.clear()

    def test_douyin_note_router_preserves_gallery_and_identity(self):
        rows = [
            {"aweme_id": "1000000000000000000", "desc": "other"},
            {
                "aweme_id": self.uid,
                "desc": "album",
                "image_post_info": {
                    "images": [
                        {"url_list": ["https://example.org/1.jpg"]},
                        {"url_list": ["https://example.org/2.jpg"]},
                    ]
                },
                "video": {"play_addr": {"url_list": ["https://example.org/placeholder.mp4"]}},
            },
        ]
        router = {"loaderData": {"note": {"videoInfoRes": {"item_list": rows}}}}
        html = "<script>window._ROUTER_DATA=" + json.dumps(router) + ";next()</script>"
        with patch.object(bridge, "_fetch_public_page", return_value=(self.source, html)) as fetch:
            result = json.loads(bridge.resolve(json.dumps({"url": self.source})))
        self.assertIn("/share/slides/", fetch.call_args.args[0])
        self.assertEqual(result["title"], "album")
        self.assertEqual([o["kind"] for o in result["options"]], ["image", "image"])

    def test_shell_feed_exact_id_resolves_watermark_free_even_with_isolation_flag(self):
        rows = [
            {
                "aweme_id": self.uid,
                "desc": "named post",
                "author": {"nickname": "author"},
                "video_control": {
                    "allow_download": False,
                    "download_info": {
                        "fail_info": {"code": 290002, "reason": "isolation_content", "msg": "视频暂时无法保存，链接已复制"}
                    },
                },
                "video": {
                    "width": 1600,
                    "height": 720,
                    "download_addr": {"url_list": ["https://api-play.amemv.com/aweme/v1/play/?watermark=1"]},
                    "play_addr": {"url_list": ["https://example.org/clean-720p.mp4"]},
                },
            }
        ]
        calls = [(self.video_source, "<html></html>"), ("feed", json.dumps({"status_code": 0, "aweme_details": rows}))]
        with patch.object(bridge, "_fetch_public_page", side_effect=calls) as fetch, patch.object(
            bridge.yt_dlp, "YoutubeDL", side_effect=AssertionError
        ):
            result = json.loads(bridge.resolve(json.dumps({"url": self.video_source})))
        self.assertIn("/slidesinfo/", fetch.call_args.args[0])
        self.assertEqual((result["title"], result["creator"]), ("named post", "author"))
        self.assertEqual(result["options"][0]["id"], "video:douyin-share")
        self.assertEqual(
            bridge._CACHE[result["media_id"]]["specs"]["video:douyin-share"]["direct_url"],
            "https://example.org/clean-720p.mp4",
        )

    def test_short_video_and_slides_links_yield_canonical_urls_and_downloadable_media(self):
        image = "https://p96-sign.douyinpic.com/test.webp"
        short = "https://v.douyin.com/fixture/"
        for route, expected in [("slides", "note"), ("video", "video")]:
            row = {
                "aweme_id": self.uid,
                "prevent_download": True,
                "images": [{"url_list": [image]}] if route == "slides" else [],
                "video": {} if route == "slides" else {"play_addr": {"url_list": ["https://example.org/clean.mp4"]}},
            }
            page = f"https://www.iesdouyin.com/share/{route}/{self.uid}/"
            with patch.object(
                bridge, "_fetch_public_page", side_effect=[(page, "<html/>"), ("feed", json.dumps({"status_code": 0, "aweme_details": [row]}))]
            ) as fetch:
                result = bridge._resolve_douyin_share(short)
            self.assertEqual(result["source_url"], f"https://www.douyin.com/{expected}/{self.uid}")
            self.assertEqual(result["preview_image_urls"], [image] if route == "slides" else [])
            self.assertTrue(len(result["options"]) >= 1)
            self.assertEqual("request_source=200" in fetch.call_args.args[0], route == "slides")

    def test_api_cannot_supply_related_post(self):
        payload = {"status_code": 0, "aweme_details": [{"aweme_id": "wrong"}]}
        with patch.object(
            bridge,
            "_fetch_public_page",
            side_effect=[(self.source, ""), ("api1", json.dumps(payload)), ("api2", json.dumps(payload))],
        ), patch.object(bridge, "_fetch_douyin_video_ssr", return_value="<html></html>"):
            with self.assertRaisesRegex(RuntimeError, "未提供该作品"):
                bridge._resolve_douyin_share(self.source)

    def test_douyin_note_recovers_via_slidesinfo_mobile_params_when_reason_8(self):
        webp_url = "https://p26-sign.douyinpic.com/tos/img~tplv-dy-lqen-new:1440:1920:q80.webp"
        jpeg_url = "https://p26-sign.douyinpic.com/tos/img~tplv-dy-lqen-new:1440:1920:q80.jpeg"
        water_url = "https://p26-sign.douyinpic.com/tos/img~tplv-dy-lqen-new-water:1440:1920:q80.jpeg"
        bgm_url = "https://sf11-cdn-tos.douyinstatic.com/obj/ies-music/7381756789089372965.mp3"
        short = "https://v.douyin.com/Z2cjHgzgR34/"
        note_page = f"https://www.iesdouyin.com/share/note/{self.uid}/?from_ssr=1"
        filtered_payload = {
            "status_code": 0,
            "aweme_details": None,
            "filter_list": [{"aweme_id": self.uid, "reason": 8}],
        }
        ok_payload = {
            "status_code": 0,
            "filter_list": [],
            "aweme_details": [
                {
                    "aweme_id": self.uid,
                    "aweme_type": 68,
                    "desc": "单图图文作品",
                    "author": {"nickname": "说 猎哪了"},
                    "images": [
                        {
                            "url_list": [webp_url, jpeg_url],
                            "download_url_list": [water_url],
                        }
                    ],
                    "music": {"title": "原声音乐", "play_url": {"url_list": [bgm_url]}},
                }
            ],
        }
        with patch.object(
            bridge,
            "_fetch_public_page",
            side_effect=[
                (note_page, "<html></html>"),
                ("feed1", json.dumps(filtered_payload)),
                ("feed2", json.dumps(ok_payload)),
            ],
        ) as fetch, patch.object(
            bridge, "_fetch_douyin_video_ssr", side_effect=AssertionError("should not need SSR")
        ):
            result = json.loads(bridge.resolve(json.dumps({"url": short})))
        self.assertIn("aid=1128", fetch.call_args.args[0])
        self.assertNotIn("request_source=200", fetch.call_args.args[0])
        self.assertEqual(result["title"], "单图图文作品")
        self.assertEqual(result["creator"], "说 猎哪了")
        specs = bridge._CACHE[result["media_id"]]["specs"]
        self.assertEqual(specs["image:1"]["direct_url"], jpeg_url)
        self.assertEqual(specs["image:1"]["fallback_url"], webp_url)
        self.assertEqual(specs["audio:douyin-music"]["direct_url"], bgm_url)

    def test_douyin_note_falls_back_to_video_ssr_when_slidesinfo_returns_reason_8(self):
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
                                "aweme_id": self.uid,
                                "aweme_type": 2,
                                "desc": "单图图文作品",
                                "author": {"nickname": "测试作者"},
                                "images": [
                                    {
                                        "url_list": [webp_url, jpeg_url],
                                        "download_url_list": [water_url],
                                    }
                                ],
                                "music": {"title": "原声音乐"},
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
        ssr_html = "<script>window._ROUTER_DATA=" + json.dumps(ssr_router) + "</script>"
        short = "https://v.douyin.com/Z2cjHgzgR34/"
        note_page = f"https://www.iesdouyin.com/share/note/{self.uid}/?from_ssr=1"
        slidesinfo_payload = {
            "status_code": 0,
            "aweme_details": None,
            "filter_list": [{"aweme_id": self.uid, "reason": 8}],
        }
        with patch.object(
            bridge,
            "_fetch_public_page",
            side_effect=[
                (note_page, "<html></html>"),
                ("feed1", json.dumps(slidesinfo_payload)),
                ("feed2", json.dumps(slidesinfo_payload)),
            ],
        ), patch.object(bridge, "_fetch_douyin_video_ssr", return_value=ssr_html) as ssr_fetch:
            result = json.loads(bridge.resolve(json.dumps({"url": short})))
        ssr_fetch.assert_called_once_with(self.uid)
        self.assertEqual(result["title"], "单图图文作品")
        self.assertEqual(result["creator"], "测试作者")
        self.assertEqual(result["source_url"], self.source)
        specs = bridge._CACHE[result["media_id"]]["specs"]
        self.assertEqual(specs["image:1"]["direct_url"], jpeg_url)
        self.assertEqual(specs["image:1"]["fallback_url"], webp_url)
        self.assertEqual(specs["audio:douyin-music"]["direct_url"], bgm_url)
        self.assertEqual(sorted(o["kind"] for o in result["options"]), ["audio", "image"])

    def test_douyin_ssr_filter_list_terminates_without_ytdlp(self):
        ssr_router = {
            "loaderData": {
                "video_(id)/page": {
                    "videoInfoRes": {
                        "item_list": [],
                        "filter_list": [{"aweme_id": self.uid, "filter_reason": "SYSTEM_ITEM_NOT_EXIST"}],
                    }
                }
            }
        }
        ssr_html = "<script>window._ROUTER_DATA=" + json.dumps(ssr_router) + "</script>"
        slidesinfo_payload = {
            "status_code": 0,
            "aweme_details": None,
            "filter_list": [{"aweme_id": self.uid, "reason": 8}],
        }
        with patch.object(
            bridge,
            "_fetch_public_page",
            side_effect=[
                (self.source, "<html></html>"),
                ("feed1", json.dumps(slidesinfo_payload)),
                ("feed2", json.dumps(slidesinfo_payload)),
            ],
        ), patch.object(bridge, "_fetch_douyin_video_ssr", return_value=ssr_html), patch.object(
            bridge.yt_dlp, "YoutubeDL", side_effect=AssertionError
        ):
            with self.assertRaisesRegex(RuntimeError, "未公开返回"):
                bridge.resolve(json.dumps({"url": self.source}))

    def test_x_photo_becomes_download_spec_not_just_a_thumbnail(self):
        tweet = {
            "rest_id": "123",
            "__typename": "Tweet",
            "media_entities2": [{"type": "photo", "media_url_https": "https://pbs.twimg.com/media/image.jpg"}],
        }
        data = {"data": {"tweet_result_by_rest_id": {"rest_id": "123", "result": tweet}}}
        page = "<script>({value:" + json.dumps(json.dumps(data)) + "})</script>"
        src = "https://twitter.com/example/status/123/photo/1?s=20"
        with patch.object(bridge, "_fetch_public_page", return_value=(src, page)) as fetch:
            result = json.loads(bridge.resolve(json.dumps({"url": src})))
        self.assertEqual(fetch.call_args.args[0], "https://x.com/example/status/123")
        (option,) = result["options"]
        self.assertEqual(option["kind"], "image")
        self.assertEqual(bridge._CACHE[result["media_id"]]["specs"][option["id"]]["direct_url"], option["preview_url"])


if __name__ == "__main__":
    unittest.main()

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
        with patch.object(bridge, "_fetch_public_page", side_effect=[(self.source, ""), ("api", json.dumps(payload))]):
            with self.assertRaisesRegex(RuntimeError, "未提供该作品"):
                bridge._resolve_douyin_share(self.source)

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

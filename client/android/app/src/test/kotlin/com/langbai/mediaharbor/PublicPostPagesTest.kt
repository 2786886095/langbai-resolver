package com.langbai.mediaharbor

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class PublicPostPagesTest {
    @Test fun normalizesOnlyStatusUrls() {
        assertEquals("https://x.com/A/status/123", PublicPostPages.xUrl("https://twitter.com/A/status/123/photo/1?s=20")?.page)
        assertNull(PublicPostPages.xUrl("https://not-x.test/A/status/123"))
        assertNull(PublicPostPages.xUrl("https://x.com/A/profile"))
    }

    private fun page(protected: Boolean): String {
        val packed = """{"data":{"tweet_result_by_rest_id":{"rest_id":"123","result":{"rest_id":"123","__typename":"Tweet","core":{"user_results":{"result":{"privacy":{"protected":$protected}}}},"media_entities2":[{"type":"photo","media_url_https":"https://pbs.twimg.com/media/test.jpg"},{"type":"video","video_info":{"variants":[{"url":"https://video.twimg.com/a.mp4","content_type":"video/mp4","bitrate":1000},{"url":"https://video.twimg.com/b.mp4","content_type":"video/mp4","bitrate":2000}]}},{"type":"photo","media_url_https":"https://other.test/media/x.jpg"}]}}}}"""
        return "<script>({value:${JSONObject.quote(packed)}})</script>"
    }

    @Test fun targetsPostAndPreservesMixedAttachments() {
        val html = page(false)
        assertNull(PublicPostPages.xPost(html, "444"))
        val assets = PublicPostPages.xPost(html, "123")!!.assets
        assertEquals(listOf("image", "video"), assets.map { it.kind })
        assertEquals("https://video.twimg.com/b.mp4", assets[1].url)
        assertTrue(PublicPostPages.xPost(page(true), "123")!!.assets.isEmpty())
    }

    @Test fun matchesExactDouyinIdInCompactedRouter() {
        val html = """<script>window._ROUTER_DATA={"loaderData":{"note":{"videoInfoRes":{"item_list":[{"aweme_id":"111"},{"aweme_id":"222","desc":"yes"}]}}}};extra();</script>"""
        assertEquals("yes", PublicPostPages.douyinDetail(html, "222")?.getString("desc"))
        assertNull(PublicPostPages.douyinDetail(html, "999"))
    }

    @Test fun canonicalDouyinTypeAndDisplayOnlyImages() {
        val image = "https://p96-sign.douyinpic.com/1.webp"
        val row = JSONObject("""{"aweme_type":0,"video_control":{"allow_download":false},"images":[{"url_list":["https://unknown.test/x","$image"],"download_url_list":["https://example.org/other"]}]}""")
        assertEquals("https://www.douyin.com/note/123", PublicPostPages.douyinCanonical(row, "123", "video"))
        assertEquals(listOf(image), PublicPostPages.douyinPreviews(PublicPostPages.douyinImages(row)))
        assertEquals("https://www.douyin.com/video/123", PublicPostPages.douyinCanonical(JSONObject(), "123", "video"))
    }
}

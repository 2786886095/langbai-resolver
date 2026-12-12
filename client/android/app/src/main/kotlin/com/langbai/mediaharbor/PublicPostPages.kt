package com.langbai.mediaharbor

import org.json.JSONArray
import org.json.JSONObject
import org.json.JSONTokener
import java.net.URI

/** Read only attachments belonging to the requested public post. Never execute page scripts. */
internal object PublicPostPages {
    private val xHosts = setOf("x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com", "m.twitter.com")
    private val statusPath = Regex("/(?:(?:[A-Za-z0-9_]{1,15}|i/web)/status(?:es)?|statuses)/([0-9]{1,20})(?:/(?:photo|video)/[1-9][0-9]*)?/?")
    private val payload = Regex("""(?:^|[,{])\s*value\s*:\s*(?="\{\\"data\\")""")
    private val router = Regex("""(?:window\.)?_ROUTER_DATA\s*=\s*""")

    data class Asset(val kind: String, val url: String, val ext: String, val preview: String?)
    data class Post(val title: String, val creator: String?, val assets: List<Asset>)
    data class XUrl(val id: String, val page: String)

    fun xUrl(source: String): XUrl? {
        val uri = runCatching { URI(source) }.getOrNull() ?: return null
        if (uri.scheme !in setOf("http", "https") || uri.rawAuthority?.lowercase() !in xHosts) return null
        val path = uri.rawPath ?: return null
        val id = statusPath.matchEntire(path)?.groupValues?.get(1) ?: return null
        return XUrl(id, "https://x.com" + path.trimEnd('/').replace(Regex("/(?:photo|video)/[0-9]+$"), ""))
    }

    private fun objects(rows: JSONArray?) = sequence {
        if (rows != null) for (i in 0 until rows.length()) rows.optJSONObject(i)?.let { yield(it) }
    }

    fun douyinRouterResult(html: String, id: String): Pair<JSONObject?, Boolean> {
        val match = router.find(html) ?: return null to false
        val data = runCatching { JSONTokener(html.substring(match.range.last + 1)).nextValue() as? JSONObject }.getOrNull()
        val loaders = data?.optJSONObject("loaderData") ?: return null to false
        var filtered = false
        for (key in loaders.keys().asSequence().filterIsInstance<String>()) {
            for (field in listOf("videoInfoRes", "noteInfoRes")) {
                val info = loaders.optJSONObject(key)?.optJSONObject(field) ?: continue
                matchingItem(info.optJSONArray("item_list"), id)?.let { return it to false }
                if (matchingItem(info.optJSONArray("filter_list"), id) != null) {
                    filtered = true
                }
            }
        }
        return null to filtered
    }

    fun douyinDetail(html: String, id: String): JSONObject? = douyinRouterResult(html, id).first

    fun isDouyinCaptchaHtml(html: String): Boolean =
        html.isNotEmpty() && !html.contains("_ROUTER_DATA") &&
            (html.contains("验证码中间页") || html.lowercase().contains("captcha"))

    fun selectDouyinImageUrls(image: JSONObject): Pair<String?, String?> {
        val rawUrls = linkedSetOf<String>()
        for (field in listOf("url_list", "download_url_list")) {
            val arr = image.optJSONArray(field) ?: continue
            for (i in 0 until arr.length()) {
                val candidate = (arr.opt(i) as? String)?.trim().orEmpty()
                if (candidate.startsWith("http://") || candidate.startsWith("https://")) {
                    rawUrls += candidate
                }
            }
        }
        if (rawUrls.isEmpty()) return null to null
        val clean = rawUrls.filter { !it.contains("-water:") && !it.contains("watermark=1") }
        val pool = clean.ifEmpty { rawUrls.toList() }
        val preferred = pool.filter { candidate ->
            val path = runCatching { URI(candidate).path.orEmpty() }.getOrDefault("")
            val ext = path.substringAfterLast('.', "").lowercase()
            ext in setOf("jpeg", "jpg", "png")
        }
        val ordered = preferred + pool.filterNot { it in preferred }
        val primary = ordered.first()
        val fallback = ordered.drop(1).firstOrNull { it != primary }
        return primary to fallback
    }

    fun extractDouyinGalleryAudioUrl(music: JSONObject?, video: JSONObject?, gallery: Boolean): String? {
        val musicList = music?.optJSONObject("play_url")?.optJSONArray("url_list")
        if (musicList != null) {
            for (i in 0 until musicList.length()) {
                val u = (musicList.opt(i) as? String)?.trim().orEmpty()
                if (u.startsWith("http://") || u.startsWith("https://")) return u
            }
        }
        if (!gallery) return null
        val playAddr = video?.optJSONObject("play_addr") ?: return null
        val audioExts = setOf("mp3", "m4a", "aac", "ogg", "wav")
        val candidates = mutableListOf<String>()
        val uri = playAddr.optString("uri").trim()
        if (uri.startsWith("http://") || uri.startsWith("https://")) {
            candidates += uri
        }
        val list = playAddr.optJSONArray("url_list")
        if (list != null) {
            for (i in 0 until list.length()) {
                val u = (list.opt(i) as? String)?.trim().orEmpty()
                if (!u.startsWith("http://") && !u.startsWith("https://")) continue
                candidates += u
                val query = runCatching { URI(u).rawQuery.orEmpty() }.getOrDefault("")
                val embedded = query.split('&')
                    .firstOrNull { it.startsWith("video_id=") }
                    ?.substringAfter("video_id=")
                    ?.let { runCatching { java.net.URLDecoder.decode(it, "UTF-8") }.getOrDefault(it) }
                    .orEmpty()
                    .trim()
                if (embedded.startsWith("http://") || embedded.startsWith("https://")) {
                    candidates += embedded
                }
            }
        }
        return candidates.firstOrNull { candidate ->
            val path = runCatching { URI(candidate).path.orEmpty() }.getOrDefault("")
            path.substringAfterLast('.', "").lowercase() in audioExts
        }
    }

    fun matchingItem(rows: JSONArray?, id: String) = objects(rows).firstOrNull { it.optString("aweme_id") == id }

    fun douyinImages(item: JSONObject): JSONArray? {
        val album = item.optJSONObject("image_post_info")
        return item.optJSONArray("images")?.takeIf { it.length() > 0 }
            ?: album?.optJSONArray("images") ?: album?.optJSONArray("image_list")
    }

    fun douyinCanonical(item: JSONObject, id: String, route: String): String {
        val note = route == "slides" || (douyinImages(item)?.length() ?: 0) > 0 || item.optInt("aweme_type") in setOf(2,68,150)
        return "https://www.douyin.com/${if (note) "note" else "video"}/$id"
    }

    fun douyinPreviews(images: JSONArray?): List<String> {
        val approved = Regex("""https://(?:[a-z0-9-]+\.)*(?:douyinpic\.com|douyincdn\.com|byteimg\.com)/[^\s\\]+""", RegexOption.IGNORE_CASE)
        return objects(images).mapNotNull { image ->
            val urls = image.optJSONArray("url_list") ?: return@mapNotNull null
            (0 until urls.length()).mapNotNull { urls.opt(it) as? String }.firstOrNull { it.length <= 4096 && approved.matches(it) }
        }.toList()
    }

    private fun mediaUrl(obj: JSONObject, key: String, host: String, prefix: String = "/"): String? {
        val url = obj.optString(key)
        val uri = if (url.length <= 4096) runCatching { URI(url) }.getOrNull() else null
        return url.takeIf { uri != null && uri.scheme == "https" && uri.rawAuthority?.lowercase() == host && uri.rawPath.startsWith(prefix) }
    }

    private fun asset(item: JSONObject): Asset? {
        val status = item.optJSONObject("ext_media_availability")?.optString("status").orEmpty()
        if (status.isNotEmpty() && status != "Available") return null
        return when (item.optString("type")) {
            "photo" -> {
                val url = mediaUrl(item, "media_url_https", "pbs.twimg.com", "/media/") ?: return null
                val uri = URI(url)
                val ext = (uri.query.orEmpty().split('&').firstOrNull { it.startsWith("format=") }?.substringAfter('=')
                    ?: uri.path.substringAfterLast('.', "")).lowercase()
                if (ext !in setOf("jpeg","jpg","png","webp","avif","gif")) return null
                Asset("image", url, ext, url)
            }
            "video", "animated_gif" -> {
                val variants = objects(item.optJSONObject("video_info")?.optJSONArray("variants"))
                val best = variants.filter { it.optString("content_type") == "video/mp4" }
                    .mapNotNull { v -> mediaUrl(v, "url", "video.twimg.com")?.takeIf { URI(it).path.endsWith(".mp4") }?.let { v.optInt("bitrate") to it } }
                    .maxByOrNull { it.first } ?: return null
                Asset("video", best.second, "mp4", mediaUrl(item, "media_url_https", "pbs.twimg.com"))
            }
            else -> null
        }
    }

    private fun cardAssets(card: JSONObject?): Sequence<JSONObject> = sequence {
        for (binding in objects(card?.optJSONObject("legacy")?.optJSONArray("binding_values"))) {
            if (binding.optString("key") != "unified_card") continue
            val packed = binding.optJSONObject("value")?.optString("string_value") ?: continue
            val obj = runCatching { JSONObject(packed) }.getOrNull() ?: continue
            val keys = obj.optJSONArray("components") ?: continue
            val components = obj.optJSONObject("component_objects") ?: continue
            val entities = obj.optJSONObject("media_entities") ?: continue
            for (i in 0 until keys.length()) {
                val part = components.optJSONObject(keys.optString(i)) ?: continue
                if (part.optString("type") != "media") continue
                val id = part.optJSONObject("data")?.optString("id") ?: continue
                entities.optJSONObject(id)?.let { yield(it) }
            }
        }
    }

    fun xPost(html: String, id: String): Post? {
        for (match in payload.findAll(html)) {
            val data = runCatching {
                JSONObject(JSONTokener(html.substring(match.range.last + 1)).nextValue() as String).optJSONObject("data")
            }.getOrNull() ?: continue
            val wrapper = data.optJSONObject("tweet_result_by_rest_id") ?: continue
            val tweet = wrapper.optJSONObject("result") ?: continue
            if (wrapper.optString("rest_id") != id || tweet.optString("rest_id") != id || tweet.optString("__typename") != "Tweet") continue
            val user = tweet.optJSONObject("core")?.optJSONObject("user_results")?.optJSONObject("result")
            if (user?.optJSONObject("privacy")?.optBoolean("protected") == true) return Post("", null, emptyList())
            val legacy = tweet.optJSONObject("legacy")
            val entities = tweet.optJSONArray("media_entities2")?.takeIf { it.length() > 0 }
                ?: legacy?.optJSONObject("extended_entities")?.optJSONArray("media")
            val attachments = (objects(entities) + cardAssets(tweet.optJSONObject("card")))
                .mapNotNull(::asset).distinctBy { it.url }.take(40).toList()
            val title = tweet.optJSONObject("details")?.optString("full_text")?.takeIf(String::isNotBlank)
                ?: legacy?.optString("full_text")?.takeIf(String::isNotBlank) ?: "X 帖子 $id"
            return Post(title, user?.optJSONObject("core")?.optString("name"), attachments)
        }
        return null
    }
}

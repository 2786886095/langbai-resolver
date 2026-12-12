package com.langbai.mediaharbor

import android.Manifest
import android.app.Activity
import android.content.ContentValues
import android.content.Intent
import android.content.pm.PackageManager
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.MediaStore
import android.provider.Settings
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.documentfile.provider.DocumentFile
import com.yausername.ffmpeg.FFmpeg
import com.yausername.youtubedl_android.YoutubeDL
import com.yausername.youtubedl_android.YoutubeDLRequest
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.net.CookieManager
import java.net.CookiePolicy
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL
import java.util.UUID
import java.util.Locale
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.locks.ReentrantReadWriteLock
import kotlin.concurrent.read
import kotlin.concurrent.write

class MainActivity : FlutterActivity() {
    private val worker = Executors.newFixedThreadPool(3)
    private val mainHandler = Handler(Looper.getMainLooper())
    private val resolved = ConcurrentHashMap<String, LocalMedia>()
    private val resolvedBySource = ConcurrentHashMap<String, CachedResolution>()
    private val activeConnections = ConcurrentHashMap<String, HttpURLConnection>()
    private val cancelledProcesses = ConcurrentHashMap.newKeySet<String>()
    private val progressState = ConcurrentHashMap<String, ProgressState>()
    private val activeConversionTasks = ConcurrentHashMap.newKeySet<String>()
    private val cancelledConversionTasks = ConcurrentHashMap.newKeySet<String>()
    private val pendingStoragePermissions = mutableListOf<PendingStoragePermission>()
    private val engineLock = ReentrantReadWriteLock()
    private val formatConverter by lazy { NativeFormatConverter(applicationContext) }
    private val updateDownloader by lazy { AppUpdateDownloader(applicationContext) }
    private lateinit var channel: MethodChannel
    private var pendingDirectoryPicker: MethodChannel.Result? = null
    private var pendingInstallApk: File? = null
    private var pendingInstallProcessId: String? = null

    @Volatile
    private var engineReady = false

    @Volatile
    private var iesdouyinTtwid: Pair<String, Long>? = null

    private val engineRepairAttempted = AtomicBoolean(false)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        pendingInstallApk = savedInstanceState?.getString(STATE_PENDING_APK)?.let(::File)
        pendingInstallProcessId = savedInstanceState?.getString(STATE_PENDING_INSTALL_PROCESS)
    }

    override fun onSaveInstanceState(outState: Bundle) {
        pendingInstallApk?.absolutePath?.let { outState.putString(STATE_PENDING_APK, it) }
        pendingInstallProcessId?.let { outState.putString(STATE_PENDING_INSTALL_PROCESS, it) }
        super.onSaveInstanceState(outState)
    }

    override fun onResume() {
        super.onResume()
        val apk = pendingInstallApk
        if (apk != null && apk.isFile && canInstallPackages()) {
            pendingInstallApk = null
            pendingInstallProcessId = null
            runCatching { launchPackageInstaller(apk) }
        }
    }

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        channel = MethodChannel(
            flutterEngine.dartExecutor.binaryMessenger,
            "com.langbai.resolver/local_media",
        )
        channel.setMethodCallHandler(::handleMethodCall)
        worker.execute {
            runCatching {
                Thread.sleep(700)
                refreshEngineIfDue()
            }
        }
    }

    override fun onDestroy() {
        activeConnections.values.forEach { it.disconnect() }
        activeConnections.clear()
        if (::channel.isInitialized) {
            formatConverter.cancelAll()
            updateDownloader.cancelAll()
        }
        pendingDirectoryPicker?.error("ACTIVITY_CLOSED", "目录选择已取消", null)
        pendingDirectoryPicker = null
        worker.shutdownNow()
        super.onDestroy()
    }

    private fun handleMethodCall(call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "isAvailable" -> result.success(true)
            "getCapabilities" -> result.success(capabilities())
            "resolve" -> runAsync(result) {
                val input = call.argument<String>("url")?.trim().orEmpty()
                val rawUrl = extractHttpUrl(input)
                    ?: error("未在粘贴内容中找到 http 或 https 链接")
                val url = normalizeBilibiliUrl(rawUrl)
                val bilibiliCookie = cleanBilibiliCookie(
                    call.argument<String>("bilibili_cookie"),
                    url,
                )
                val douyinCookie = cleanDouyinCookie(
                    call.argument<String>("douyin_cookie"),
                    url,
                )
                val netscapeCookies = cleanNetscapeCookies(
                    call.argument<String>("cookies_txt"),
                    url,
                )
                resolveLocally(url, bilibiliCookie, douyinCookie, netscapeCookies)
            }
            "download" -> withLegacyStoragePermission(result) {
                runAsync(result) {
                    val mediaId = call.argument<String>("media_id").orEmpty()
                    val optionId = call.argument<String>("option_id").orEmpty()
                    val processId = call.argument<String>("process_id") ?: UUID.randomUUID().toString()
                    val destination = call.argument<String>("save_destination") ?: "files"
                    val customDestinationUri = call.argument<String>("custom_destination_uri")
                    downloadLocally(
                        mediaId,
                        optionId,
                        processId,
                        destination,
                        customDestinationUri,
                    )
                }
            }
            "saveMobileFile" -> withLegacyStoragePermission(result) {
                runAsync(result) {
                    val path = call.argument<String>("path").orEmpty()
                    val source = File(path)
                    require(source.isFile) { "待保存文件不存在" }
                    val destination = call.argument<String>("save_destination") ?: "files"
                    val mediaType = call.argument<String>("media_type") ?: "file"
                    val customDestinationUri = call.argument<String>("custom_destination_uri")
                    val published = publishFile(source, destination, mediaType, customDestinationUri)
                    mapOf(
                        "filename" to published.name,
                        "path" to published.location,
                        "message" to publishedMessage(destination, published.name),
                    )
                }
            }
            "pickSaveDirectory" -> pickSaveDirectory(result)
            "convertMedia" -> runAsync(result) {
                val processId = call.argument<String>("process_id")
                    ?.takeIf { it.isNotBlank() } ?: UUID.randomUUID().toString()
                convertMedia(
                    processId = processId,
                    inputPath = call.argument<String>("input_path"),
                    inputUri = call.argument<String>("input_uri"),
                    outputFormat = call.argument<String>("output_format").orEmpty(),
                    quality = call.argument<String>("quality") ?: "high",
                    destination = call.argument<String>("save_destination") ?: "files",
                    customDestinationUri = call.argument<String>("custom_destination_uri"),
                )
            }
            "probeMedia" -> runAsync(result) {
                val taskDirectory = File(cacheDir, "langbai-probe/${UUID.randomUUID()}")
                taskDirectory.mkdirs()
                try {
                    val input = materializeConversionInput(
                        call.argument<String>("input_path"),
                        call.argument<String>("input_uri"),
                        taskDirectory,
                    )
                    formatConverter.probeMedia(input)
                } finally {
                    taskDirectory.deleteRecursively()
                }
            }
            "cancelConversion" -> {
                val processId = call.argument<String>("process_id").orEmpty()
                val pending = processId in activeConversionTasks
                if (pending) cancelledConversionTasks.add(processId)
                val stopped = formatConverter.cancel(processId)
                result.success(mapOf("cancelled" to (pending || stopped)))
            }
            "installAppUpdate" -> runAsync(result) {
                val processId = call.argument<String>("process_id")
                    ?.takeIf { it.isNotBlank() } ?: "app-update"
                installAppUpdate(
                    processId = processId,
                    url = call.argument<String>("url").orEmpty(),
                    sha256 = call.argument<String>("sha256").orEmpty(),
                    sizeBytes = call.argument<Number>("size_bytes")?.toLong(),
                )
            }
            "cancelDownload" -> {
                val processId = call.argument<String>("process_id").orEmpty()
                result.success(mapOf("cancelled" to cancelDownload(processId)))
            }
            "clearSession" -> {
                clearSession()
                result.success(mapOf("cleared" to true))
            }
            "updateEngine" -> runAsync(result) {
                engineLock.write {
                    ensureEngine()
                    YoutubeDL.getInstance().updateYoutubeDL(
                        applicationContext,
                        YoutubeDL.UpdateChannel.STABLE,
                    )
                    mapOf(
                        "version" to (YoutubeDL.getInstance().versionName(applicationContext) ?: "最新版本"),
                    )
                }
            }
            else -> result.notImplemented()
        }
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != STORAGE_PERMISSION_REQUEST) return
        val granted = grantResults.isNotEmpty() && grantResults.all { it == PackageManager.PERMISSION_GRANTED }
        val pending = synchronized(pendingStoragePermissions) {
            pendingStoragePermissions.toList().also { pendingStoragePermissions.clear() }
        }
        pending.forEach { item ->
            if (granted) {
                item.action()
            } else {
                item.result.error(
                    "STORAGE_PERMISSION_DENIED",
                    "需要存储权限才能保存到公共 Download 或系统相册",
                    null,
                )
            }
        }
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        when (requestCode) {
            DIRECTORY_PICKER_REQUEST -> {
                val pending = pendingDirectoryPicker ?: return
                pendingDirectoryPicker = null
                val uri = data?.data
                if (resultCode != Activity.RESULT_OK || uri == null) {
                    pending.error("DIRECTORY_PICK_CANCELLED", "未选择保存目录", null)
                    return
                }
                try {
                    val requiredFlags = Intent.FLAG_GRANT_READ_URI_PERMISSION or
                        Intent.FLAG_GRANT_WRITE_URI_PERMISSION
                    require(((data?.flags ?: 0) and requiredFlags) == requiredFlags) {
                        "系统目录选择器没有授予完整读写权限"
                    }
                    contentResolver.takePersistableUriPermission(
                        uri,
                        Intent.FLAG_GRANT_READ_URI_PERMISSION or
                            Intent.FLAG_GRANT_WRITE_URI_PERMISSION,
                    )
                    val name = DocumentFile.fromTreeUri(this, uri)?.name ?: "自选目录"
                    pending.success(mapOf("uri" to uri.toString(), "name" to name))
                } catch (error: Throwable) {
                    pending.error("DIRECTORY_PERMISSION", "无法保留该目录的写入权限", null)
                }
            }
            INSTALL_PERMISSION_REQUEST -> {
                val apk = pendingInstallApk
                val processId = pendingInstallProcessId ?: "app-update"
                pendingInstallApk = null
                pendingInstallProcessId = null
                if (apk == null) return
                if (apk.isFile && canInstallPackages()) {
                    launchPackageInstaller(apk)
                } else {
                    emitUpdateProgress(
                        processId = processId,
                        progress = 100.0,
                        status = "未获得安装权限",
                    )
                }
            }
        }
    }

    private fun withLegacyStoragePermission(
        result: MethodChannel.Result,
        action: () -> Unit,
    ) {
        if (
            Build.VERSION.SDK_INT > Build.VERSION_CODES.P ||
            ContextCompat.checkSelfPermission(this, Manifest.permission.WRITE_EXTERNAL_STORAGE) ==
            PackageManager.PERMISSION_GRANTED
        ) {
            action()
            return
        }
        val shouldRequest = synchronized(pendingStoragePermissions) {
            pendingStoragePermissions += PendingStoragePermission(result, action)
            pendingStoragePermissions.size == 1
        }
        if (shouldRequest) {
            ActivityCompat.requestPermissions(
                this,
                arrayOf(Manifest.permission.WRITE_EXTERNAL_STORAGE),
                STORAGE_PERMISSION_REQUEST,
            )
        }
    }

    private fun runAsync(
        result: MethodChannel.Result,
        action: () -> Any?,
    ) {
        worker.execute {
            try {
                val value = action()
                mainHandler.post { result.success(value) }
            } catch (error: Throwable) {
                val message = friendlyMessage(error)
                mainHandler.post { result.error("LOCAL_MEDIA_ERROR", message, null) }
            }
        }
    }

    private fun capabilities(): Map<String, Any?> = mapOf(
        "platform" to "android",
        "current_abi" to normalizedAbi(Build.SUPPORTED_ABIS.firstOrNull()),
        "supported_abis" to Build.SUPPORTED_ABIS.mapNotNull(::normalizedAbi).distinct(),
        "local_resolver" to true,
        "engine_update" to true,
        "download_progress" to true,
        "download_cancellation" to true,
        // The embedded parser cannot safely continue after the app process is killed.
        "background_download" to false,
        "save_to_files" to true,
        "save_to_gallery" to true,
        "custom_save_directory" to true,
        "format_conversion" to true,
        "media_probe" to true,
        "conversion_progress" to true,
        "conversion_cancellation" to true,
        "app_update_install" to true,
        "conversion" to formatConverter.capabilities().let {
            mapOf(
                "input_extensions" to it.inputExtensions,
                "output_formats" to it.outputFormats,
                "quality_values" to it.qualityValues,
            )
        },
        "tools" to mapOf(
            "resolve" to true,
            "audio_extract" to true,
            "compress" to true,
            "format_conversion" to true,
            "web_sniff" to false,
            "direct_download" to false,
            "magnet" to false,
            "torrent" to false,
            "metadata" to true,
            "music_search" to true,
        ),
        "unsupported_tools" to mapOf(
            "magnet" to "Android 安装包未内置 P2P 引擎；请在 Windows 端使用磁力下载。",
            "torrent" to "Android 安装包未内置种子/P2P 引擎；请在 Windows 端使用。",
        ),
    )

    private fun normalizedAbi(value: String?): String? = when (value) {
        "arm64-v8a" -> "arm64"
        "armeabi-v7a" -> "armv7"
        "x86_64" -> "x86_64"
        else -> null
    }

    private fun cancelDownload(processId: String): Boolean {
        if (processId.isBlank()) return false
        val requested = cancelledProcesses.add(processId)
        val disconnected = activeConnections.remove(processId)?.let {
            it.disconnect()
            true
        } ?: false
        val stopped = runCatching { YoutubeDL.getInstance().destroyProcessById(processId) }
            .getOrDefault(false)
        val updateStopped = updateDownloader.cancel(processId)
        return requested || disconnected || stopped || updateStopped || progressState.containsKey(processId)
    }

    private fun pickSaveDirectory(result: MethodChannel.Result) {
        if (pendingDirectoryPicker != null) {
            result.error("DIRECTORY_PICK_ACTIVE", "目录选择窗口已打开", null)
            return
        }
        pendingDirectoryPicker = result
        val intent = Intent(Intent.ACTION_OPEN_DOCUMENT_TREE).apply {
            addFlags(
                Intent.FLAG_GRANT_READ_URI_PERMISSION or
                    Intent.FLAG_GRANT_WRITE_URI_PERMISSION or
                    Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION or
                    Intent.FLAG_GRANT_PREFIX_URI_PERMISSION,
            )
        }
        try {
            startActivityForResult(intent, DIRECTORY_PICKER_REQUEST)
        } catch (error: Throwable) {
            pendingDirectoryPicker = null
            result.error("DIRECTORY_PICK_UNAVAILABLE", "系统目录选择器不可用", null)
        }
    }

    private fun convertMedia(
        processId: String,
        inputPath: String?,
        inputUri: String?,
        outputFormat: String,
        quality: String,
        destination: String,
        customDestinationUri: String?,
    ): Map<String, Any?> {
        check(activeConversionTasks.add(processId)) { "同一转换任务已在运行" }
        val safeId = processId.replace(Regex("[^A-Za-z0-9_-]"), "_").take(64)
        val taskDirectory = File(cacheDir, "langbai-convert/$safeId")
        try {
            taskDirectory.deleteRecursively()
            require(taskDirectory.mkdirs() || taskDirectory.isDirectory) { "无法创建转换目录" }
            val input = materializeConversionInput(inputPath, inputUri, taskDirectory)
            check(processId !in cancelledConversionTasks) { "转换已取消" }
            val output = formatConverter.convert(
                processId = processId,
                input = input,
                outputDirectory = taskDirectory,
                outputFormat = outputFormat,
                quality = quality,
                isCancelled = { processId in cancelledConversionTasks },
            ) { progress ->
                mainHandler.post {
                    channel.invokeMethod(
                        "conversionProgress",
                        mapOf(
                            "process_id" to processId,
                            "progress" to progress.percent,
                            "status" to progress.status,
                            "speed_bytes_per_second" to progress.speedBytesPerSecond,
                            "average_speed_bytes_per_second" to progress.averageSpeedBytesPerSecond,
                        ),
                    )
                }
            }
            val format = output.extension.lowercase(Locale.ROOT)
            val mediaType = when (format) {
                in IMAGE_EXTENSIONS, "bmp", "heic", "heif" -> "image"
                in AUDIO_EXTENSIONS, "aac" -> "audio"
                else -> "video"
            }
            val published = publishFile(output, destination, mediaType, customDestinationUri)
            return mapOf(
                "process_id" to processId,
                "filename" to published.name,
                "path" to published.location,
                "format" to format,
                "message" to publishedMessage(destination, published.name),
            )
        } finally {
            taskDirectory.deleteRecursively()
            activeConversionTasks.remove(processId)
            cancelledConversionTasks.remove(processId)
        }
    }

    private fun materializeConversionInput(
        inputPath: String?,
        inputUri: String?,
        taskDirectory: File,
    ): File {
        inputPath?.takeIf { it.isNotBlank() }?.let { path ->
            val source = File(path)
            require(source.isFile) { "待转换文件不存在" }
            require(source.length() <= MAX_DOWNLOAD_BYTES) { "待转换文件超过 8 GB 安全上限" }
            return source
        }
        val uri = inputUri?.takeIf { it.isNotBlank() }?.let(Uri::parse)
            ?: error("请选择待转换文件")
        require(uri.scheme == "content") { "待转换文件地址不受支持" }
        val displayName = DocumentFile.fromSingleUri(this, uri)?.name ?: "input.bin"
        val destination = File(taskDirectory, FilenameSanitizer.filename(displayName))
        contentResolver.openInputStream(uri)?.use { input ->
            FileOutputStream(destination).use { output ->
                val buffer = ByteArray(128 * 1024)
                var total = 0L
                while (true) {
                    val count = input.read(buffer)
                    if (count < 0) break
                    total += count
                    require(total <= MAX_DOWNLOAD_BYTES) { "待转换文件超过 8 GB 安全上限" }
                    output.write(buffer, 0, count)
                }
            }
        } ?: error("无法读取待转换文件")
        require(destination.length() > 0) { "待转换文件为空" }
        return destination
    }

    private fun installAppUpdate(
        processId: String,
        url: String,
        sha256: String,
        sizeBytes: Long?,
    ): Map<String, Any?> {
        try {
            val apk = updateDownloader.downloadAndVerify(processId, url, sha256, sizeBytes) { value ->
                val progress = if (value.totalBytes != null && value.totalBytes > 0) {
                    value.downloadedBytes * 100.0 / value.totalBytes
                } else {
                    0.0
                }
                emitUpdateProgress(
                    processId = processId,
                    progress = progress,
                    status = "正在下载更新",
                    downloadedBytes = value.downloadedBytes,
                    totalBytes = value.totalBytes,
                    speedBytesPerSecond = value.speedBytesPerSecond,
                    averageSpeedBytesPerSecond = value.averageSpeedBytesPerSecond,
                )
            }
            val archiveInfo = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                packageManager.getPackageArchiveInfo(
                    apk.absolutePath,
                    PackageManager.PackageInfoFlags.of(0),
                )
            } else {
                @Suppress("DEPRECATION")
                packageManager.getPackageArchiveInfo(apk.absolutePath, 0)
            }
            require(archiveInfo?.packageName == packageName) { "更新包应用标识不匹配" }
            emitUpdateProgress(processId, 100.0, "校验通过，准备安装", apk.length(), apk.length())
            val permissionRequired = !canInstallPackages()
            mainHandler.post {
                runCatching { requestPackageInstall(processId, apk) }
                    .onFailure { emitUpdateProgress(processId, 100.0, "无法打开系统安装器") }
            }
            return mapOf(
                "process_id" to processId,
                "verified" to true,
                "installer_started" to !permissionRequired,
                "awaiting_install_permission" to permissionRequired,
                "message" to if (permissionRequired) "请允许安装未知应用" else "系统安装器已打开",
            )
        } finally {
            cancelledProcesses.remove(processId)
        }
    }

    private fun requestPackageInstall(processId: String, apk: File) {
        if (!canInstallPackages()) {
            pendingInstallApk = apk
            pendingInstallProcessId = processId
            emitUpdateProgress(processId, 100.0, "请允许安装未知应用")
            val settings = Intent(
                Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                Uri.parse("package:$packageName"),
            )
            startActivityForResult(settings, INSTALL_PERMISSION_REQUEST)
            return
        }
        launchPackageInstaller(apk)
    }

    private fun canInstallPackages(): Boolean =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.O || packageManager.canRequestPackageInstalls()

    private fun launchPackageInstaller(apk: File) {
        val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", apk)
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        startActivity(intent)
    }

    private fun emitUpdateProgress(
        processId: String,
        progress: Double,
        status: String,
        downloadedBytes: Long? = null,
        totalBytes: Long? = null,
        speedBytesPerSecond: Double? = null,
        averageSpeedBytesPerSecond: Double? = null,
    ) {
        mainHandler.post {
            channel.invokeMethod(
                "updateProgress",
                mapOf(
                    "process_id" to processId,
                    "progress" to progress.coerceIn(0.0, 100.0),
                    "status" to status,
                    "downloaded_bytes" to downloadedBytes,
                    "total_bytes" to totalBytes,
                    "speed_bytes_per_second" to speedBytesPerSecond,
                    "average_speed_bytes_per_second" to averageSpeedBytesPerSecond,
                ),
            )
        }
    }

    private fun clearSession() {
        resolved.clear()
        resolvedBySource.clear()
        (activeConnections.keys + progressState.keys).toSet().forEach(::cancelDownload)
        formatConverter.cancelAll()
        activeConversionTasks.forEach(cancelledConversionTasks::add)
        updateDownloader.cancelAll()
        cacheDir.listFiles()
            ?.filter { it.name.startsWith("langbai-bilibili-") }
            ?.forEach(File::delete)
    }

    @Synchronized
    private fun ensureEngine() {
        if (engineReady) return
        YoutubeDL.getInstance().init(applicationContext)
        FFmpeg.getInstance().init(applicationContext)
        engineReady = true
    }

    private fun resolveLocally(
        url: String,
        bilibiliCookie: String?,
        douyinCookie: String?,
        netscapeCookies: String? = null,
    ): Map<String, Any?> {
        val sourceCacheKey =
            "$url\u0000${bilibiliCookie.orEmpty()}\u0000${douyinCookie.orEmpty()}\u0000${netscapeCookies.orEmpty()}"
        val now = System.currentTimeMillis()
        resolvedBySource[sourceCacheKey]
            ?.takeIf {
                now - it.createdAt < RESOLVE_CACHE_TTL_MS && resolved.containsKey(it.mediaId)
            }
            ?.let { return it.payload }
        if (isKuaishouUrl(url)) {
            return cacheResolvedResponse(sourceCacheKey, resolveKuaishouShare(url))
        }
        if (isXiaohongshuUrl(url)) {
            runCatching { resolveXiaohongshuShare(url, netscapeCookies) }
                .onFailure { if (it is PublicPostUnavailable) throw it }
                .getOrNull()
                ?.let { return cacheResolvedResponse(sourceCacheKey, it) }
        }
        PublicPostPages.xUrl(url)?.let { source ->
            val post = runCatching {
                val (_, html) = fetchPublicPage(source.page, PUBLIC_DESKTOP_UA) { PublicPostPages.xUrl(it)?.id == source.id }
                PublicPostPages.xPost(html, source.id)
            }.getOrNull()
            if (post != null) {
                require(post.assets.isNotEmpty()) { "该 X 帖子未提供可保存的公开图片或视频" }
                val mediaId = UUID.randomUUID().toString()
                val specs = linkedMapOf<String, LocalOption>()
                val options = post.assets.mapIndexed { index, asset ->
                    val id = "${asset.kind}:x:${index + 1}"
                    specs[id] = LocalOption(asset.kind, asset.ext, directUrl = asset.url)
                    optionMap(id, asset.kind, "${kindLabel(asset.kind)} ${index + 1} · ${asset.ext.uppercase()}", asset.ext, previewUrl = asset.preview)
                }
                resolved[mediaId] = LocalMedia(source.page, post.title, specs)
                if (resolved.size > 80) resolved.keys.firstOrNull()?.let(resolved::remove)
                return cacheResolvedResponse(sourceCacheKey, mapOf(
                    "media_id" to mediaId, "source_url" to source.page, "title" to post.title,
                    "platform" to "X", "creator" to post.creator, "options" to options,
                    "thumbnail_url" to post.assets.first().preview, "warnings" to emptyList<String>(),
                ))
            }
        }
        if (isDouyinUrl(url)) {
            runCatching { resolveDouyinShare(url) }
                .onFailure { if (it is PublicPostUnavailable) throw it }
                .getOrNull()
                ?.let { return cacheResolvedResponse(sourceCacheKey, it) }
        }
        val response = try {
            executeResolverRequest(url, bilibiliCookie, douyinCookie, netscapeCookies)
        } catch (error: Throwable) {
            if (
                !AndroidErrorFormatter.isOpaqueEngineFailure(error) ||
                !engineRepairAttempted.compareAndSet(false, true)
            ) {
                throw error
            }
            runCatching { forceRefreshEngine() }
            executeResolverRequest(url, bilibiliCookie, douyinCookie, netscapeCookies)
        }
        val root = JSONObject(response.out.trim())
        val effective = effectiveEntry(root)
        val mediaId = UUID.randomUUID().toString()
        val specs = linkedMapOf<String, LocalOption>()
        val options = mutableListOf<Map<String, Any?>>()

        addVideoOptions(effective.optJSONArray("formats"), specs, options)
        addAudioOptions(effective.optJSONArray("formats"), specs, options)
        val entryImageCount = addEntryImages(root.optJSONArray("entries"), specs, options)
        if (entryImageCount > 0) {
            options.removeAll { it["kind"] != "image" }
            specs.entries.removeAll { it.value.kind != "image" }
        }

        val thumbnail = text(effective, "thumbnail") ?: text(root, "thumbnail")
        if (!thumbnail.isNullOrBlank() && entryImageCount == 0) {
            val extension = extensionFromUrl(thumbnail, "jpg")
            val id = "image:cover"
            specs[id] = LocalOption(
                kind = "image",
                extension = extension,
                directUrl = thumbnail,
                headers = safeHttpHeaders(effective.optJSONObject("http_headers")),
            )
            options += optionMap(
                id = id,
                kind = "image",
                label = "最高质量封面 · ${extension.uppercase()}",
                extension = extension,
                previewUrl = thumbnail,
            )
        }

        if (options.isEmpty()) {
            addDirectMediaOption(url, effective, specs, options)
        }
        require(options.isNotEmpty()) { "该页面暂未发现可下载的公开媒体" }

        val sourceUrl = text(effective, "webpage_url")
            ?: text(root, "webpage_url")
            ?: url
        val title = text(effective, "title") ?: text(root, "title") ?: "未命名媒体"
        resolved[mediaId] = LocalMedia(
            sourceUrl,
            title,
            specs,
            bilibiliCookie,
            douyinCookie,
            netscapeCookies,
        )
        if (resolved.size > 80) resolved.keys.firstOrNull()?.let(resolved::remove)

        return cacheResolvedResponse(sourceCacheKey, mapOf(
            "media_id" to mediaId,
            "source_url" to sourceUrl,
            "title" to title,
            "creator" to (
                text(effective, "uploader")
                    ?: text(effective, "creator")
                    ?: text(effective, "channel")
                ),
            "platform" to (
                text(effective, "extractor_key")
                    ?: text(effective, "extractor")
                    ?: "本地通用解析"
                ),
            "duration_seconds" to positiveInt(effective, "duration"),
            "thumbnail_url" to thumbnail,
            "options" to options,
            "warnings" to listOfNotNull(
                bilibiliCookie?.let { "已使用本机加密保存的B站登录会话请求最高画质。" },
                douyinCookie?.let { "已使用本机加密保存的抖音登录会话。" },
                netscapeCookies?.let { "已使用本机导入的站点 Cookie 进行解析。" },
                "由 Android 本机解析，媒体链接不会发送到 langbai 服务器。",
            ),
        ))
    }

    private fun executeResolverRequest(
        url: String,
        bilibiliCookie: String?,
        douyinCookie: String?,
        netscapeCookies: String? = null,
    ) = engineLock.read {
        ensureEngine()
        withResolverCookieFile(bilibiliCookie, douyinCookie, netscapeCookies) { cookieFile ->
            val request = YoutubeDLRequest(url)
                .addOption("--dump-single-json")
                .addOption("--no-playlist")
                .addOption("--skip-download")
                .addOption("--socket-timeout", "25")
                .addOption("--retries", "1")
                .addOption("--extractor-retries", "1")
            cookieFile?.let { request.addOption("--cookies", it.absolutePath) }
            YoutubeDL.getInstance().execute(request)
        }
    }

    private fun refreshEngineIfDue() {
        val preferences = getSharedPreferences(ENGINE_PREFERENCES, MODE_PRIVATE)
        val now = System.currentTimeMillis()
        val lastAttempt = preferences.getLong(ENGINE_LAST_REFRESH_ATTEMPT, 0L)
        if (now - lastAttempt < ENGINE_REFRESH_INTERVAL_MS) {
            ensureEngine()
            return
        }
        preferences.edit().putLong(ENGINE_LAST_REFRESH_ATTEMPT, now).apply()
        runCatching { forceRefreshEngine() }
            .onFailure { ensureEngine() }
    }

    private fun forceRefreshEngine() = engineLock.write {
        ensureEngine()
        YoutubeDL.getInstance().updateYoutubeDL(
            applicationContext,
            YoutubeDL.UpdateChannel.STABLE,
        )
    }

    private fun cacheResolvedResponse(
        sourceCacheKey: String,
        payload: Map<String, Any?>,
    ): Map<String, Any?> {
        val mediaId = payload["media_id"] as? String ?: return payload
        resolvedBySource[sourceCacheKey] = CachedResolution(
            mediaId = mediaId,
            createdAt = System.currentTimeMillis(),
            payload = payload,
        )
        if (resolvedBySource.size > 32) {
            resolvedBySource.entries.minByOrNull { it.value.createdAt }
                ?.let { resolvedBySource.remove(it.key, it.value) }
        }
        return payload
    }

    private fun extractHttpUrl(value: String): String? =
        Regex("https?://[^\\s<>\\\"']+", RegexOption.IGNORE_CASE)
            .find(value)
            ?.value
            ?.trimEnd(')', ']', '}', '>', '，', '。', '！', '？', '；', '：', '、')

    private fun cleanBilibiliCookie(value: String?, url: String): String? {
        if (value.isNullOrBlank() || !isBilibiliUrl(url) || '\r' in value || '\n' in value) return null
        val pairs = value.split(';').mapNotNull { item ->
            val name = item.substringBefore('=', "").trim()
            val content = item.substringAfter('=', "").trim()
            if (name in BILIBILI_COOKIE_NAMES && content.isNotEmpty()) "$name=$content" else null
        }
        return pairs.joinToString("; ").takeIf { pairs.any { it.startsWith("SESSDATA=") } }
    }

    private fun cleanDouyinCookie(value: String?, url: String): String? {
        if (value.isNullOrBlank() || !isDouyinUrl(url) || '\r' in value || '\n' in value) {
            return null
        }
        var total = 0
        var authenticated = false
        val pairs = value.split(';').mapNotNull { item ->
            val name = item.substringBefore('=', "").trim()
            val content = item.substringAfter('=', "").trim()
            if (
                !name.matches(Regex("[A-Za-z0-9_.-]{1,128}")) ||
                content.isEmpty() ||
                content.length > 4096 ||
                '\r' in content ||
                '\n' in content
            ) {
                return@mapNotNull null
            }
            val pair = "$name=$content"
            val next = total + if (total == 0) pair.length else pair.length + 2
            if (next > 8192) return@mapNotNull null
            total = next
            authenticated = authenticated || name in DOUYIN_AUTH_COOKIE_NAMES
            pair
        }
        return pairs.joinToString("; ").takeIf { authenticated }
    }

    private fun isBilibiliUrl(value: String): Boolean {
        val host = runCatching { Uri.parse(value).host.orEmpty().lowercase() }.getOrDefault("")
        return host == "b23.tv" || host == "bilibili.com" || host.endsWith(".bilibili.com")
    }

    private fun normalizeBilibiliUrl(value: String): String {
        val uri = runCatching { Uri.parse(value) }.getOrNull() ?: return value
        val host = uri.host.orEmpty().lowercase()
        return if (host == "m.bilibili.com" || host == "bilibili.com") {
            uri.buildUpon().authority("www.bilibili.com").build().toString()
        } else value
    }

    private fun isXiaohongshuUrl(value: String): Boolean {
        val host = runCatching { Uri.parse(value).host.orEmpty().lowercase() }.getOrDefault("")
        return host == "xiaohongshu.com" || host.endsWith(".xiaohongshu.com") ||
            host == "xhslink.com" || host.endsWith(".xhslink.com")
    }

    private fun cleanNetscapeCookies(raw: String?, url: String): String? {
        if (raw.isNullOrBlank()) return null
        val host = runCatching { Uri.parse(url).host.orEmpty().lowercase() }.getOrDefault("")
        if (host.isEmpty()) return null
        val allowedDomains = NETSCAPE_COMPANION_GROUPS.firstOrNull { group ->
            group.any { host == it || host.endsWith(".$it") }
        } ?: run {
            val parts = host.split('.')
            if (parts.size >= 2) setOf(host, parts.takeLast(2).joinToString(".")) else setOf(host)
        }
        val kept = mutableListOf("# Netscape HTTP Cookie File")
        var total = kept[0].length
        for (rawLine in raw.lineSequence()) {
            var line = rawLine.trim()
            if (line.isEmpty()) continue
            var httpOnly = false
            if (line.startsWith("#HttpOnly_")) {
                httpOnly = true
                line = line.removePrefix("#HttpOnly_")
            } else if (line.startsWith("#")) {
                continue
            }
            val fields = line.split('\t')
            if (fields.size != 7) continue
            val cleanDomain = fields[0].trim().lowercase()
            val name = fields[5].trim()
            val content = fields[6].trim()
            if (
                cleanDomain.isEmpty() ||
                !name.matches(Regex("[A-Za-z0-9_.-]{1,128}")) ||
                content.isEmpty() ||
                content.length > 4096 ||
                '\r' in content ||
                '\n' in content
            ) continue
            val bareDomain = cleanDomain.trimStart('.')
            if (allowedDomains.none { bareDomain == it || bareDomain.endsWith(".$it") }) continue
            val flag = if (fields[1].trim().equals("TRUE", true)) "TRUE" else "FALSE"
            val path = fields[2].trim().takeIf { it.startsWith("/") } ?: "/"
            val secure = if (fields[3].trim().equals("TRUE", true)) "TRUE" else "FALSE"
            val expires = fields[4].trim().takeIf { it.all(Char::isDigit) && it.isNotEmpty() } ?: "0"
            val prefix = if (httpOnly) "#HttpOnly_" else ""
            val formatted = "$prefix$cleanDomain\t$flag\t$path\t$secure\t$expires\t$name\t$content"
            if (total + formatted.length + 1 > 200_000) break
            kept += formatted
            total += formatted.length + 1
        }
        return kept.joinToString("\n", postfix = "\n").takeIf { kept.size > 1 }
    }

    private fun <T> withNetscapeCookieFile(cookieText: String?, action: (File?) -> T): T {
        if (cookieText.isNullOrBlank()) return action(null)
        val file = File.createTempFile("langbai-cookies-", ".txt", cacheDir)
        return try {
            file.writeText(cookieText, Charsets.UTF_8)
            action(file)
        } finally {
            file.delete()
        }
    }

    private fun <T> withBilibiliCookieFile(cookie: String?, action: (File?) -> T): T {
        if (cookie.isNullOrBlank()) return action(null)
        val file = File.createTempFile("langbai-bilibili-", ".txt", cacheDir)
        return try {
            val expires = System.currentTimeMillis() / 1000 + 30L * 24 * 60 * 60
            val lines = mutableListOf("# Netscape HTTP Cookie File")
            cookie.split(';').forEach { item ->
                val name = item.substringBefore('=', "").trim()
                val value = item.substringAfter('=', "").trim()
                if (name in BILIBILI_COOKIE_NAMES && value.isNotEmpty()) {
                    lines += ".bilibili.com\tTRUE\t/\tTRUE\t$expires\t$name\t$value"
                }
            }
            file.writeText(lines.joinToString("\n", postfix = "\n"), Charsets.UTF_8)
            action(file)
        } finally {
            file.delete()
        }
    }

    private fun <T> withDouyinCookieFile(cookie: String?, action: (File?) -> T): T {
        if (cookie.isNullOrBlank()) return action(null)
        val file = File.createTempFile("langbai-douyin-", ".txt", cacheDir)
        return try {
            val expires = System.currentTimeMillis() / 1000 + 30L * 24 * 60 * 60
            val lines = mutableListOf("# Netscape HTTP Cookie File")
            cookie.split(';').forEach { item ->
                val name = item.substringBefore('=', "").trim()
                val value = item.substringAfter('=', "").trim()
                if (name.matches(Regex("[A-Za-z0-9_.-]{1,128}")) && value.isNotEmpty()) {
                    lines += ".douyin.com\tTRUE\t/\tTRUE\t$expires\t$name\t$value"
                }
            }
            file.writeText(lines.joinToString("\n", postfix = "\n"), Charsets.UTF_8)
            action(file)
        } finally {
            file.delete()
        }
    }

    private fun <T> withResolverCookieFile(
        bilibiliCookie: String?,
        douyinCookie: String?,
        netscapeCookies: String? = null,
        action: (File?) -> T,
    ): T = when {
        !douyinCookie.isNullOrBlank() -> withDouyinCookieFile(douyinCookie, action)
        !bilibiliCookie.isNullOrBlank() -> withBilibiliCookieFile(bilibiliCookie, action)
        !netscapeCookies.isNullOrBlank() -> withNetscapeCookieFile(netscapeCookies, action)
        else -> action(null)
    }

    private fun isDouyinUrl(value: String): Boolean {
        val host = runCatching { Uri.parse(value).host.orEmpty().lowercase() }.getOrDefault("")
        return host == "douyin.com" || host.endsWith(".douyin.com") ||
            host == "iesdouyin.com" || host.endsWith(".iesdouyin.com")
    }

    private fun maySendDouyinCookie(value: String): Boolean {
        val host = runCatching { Uri.parse(value).host.orEmpty().lowercase() }.getOrDefault("")
        return host == "douyin.com" || host.endsWith(".douyin.com")
    }

    private fun isKuaishouUrl(value: String): Boolean {
        val host = runCatching { Uri.parse(value).host.orEmpty().lowercase() }.getOrDefault("")
        return KUAISHOU_HOSTS.any { host == it || host.endsWith(".$it") }
    }

    private fun fetchKuaishouPage(sourceUrl: String): Pair<String, String> {
        val cookieManager = CookieManager(null, CookiePolicy.ACCEPT_ALL)
        var current = sourceUrl
        repeat(8) {
            require(isKuaishouUrl(current)) { "快手短链接跳转到了未知站点" }
            val uri = URI(current)
            val connection = URL(current).openConnection() as HttpURLConnection
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 15_000
            connection.readTimeout = 25_000
            connection.setRequestProperty("User-Agent", KUAISHOU_MOBILE_USER_AGENT)
            connection.setRequestProperty(
                "Accept",
                "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            )
            connection.setRequestProperty("Accept-Language", "zh-CN,zh;q=0.9")
            connection.setRequestProperty("Referer", "https://v.kuaishou.com/")
            cookieManager.get(uri, emptyMap())["Cookie"]
                ?.takeIf { it.isNotEmpty() }
                ?.let { connection.setRequestProperty("Cookie", it.joinToString("; ")) }
            connection.connect()
            val responseCode = connection.responseCode
            val responseHeaders = connection.headerFields
                .filterKeys { it != null }
                .mapKeys { it.key!! }
            cookieManager.put(uri, responseHeaders)
            val location = connection.getHeaderField("Location")
            if (responseCode in 300..399 && !location.isNullOrBlank()) {
                current = URL(URL(current), location).toString()
                connection.disconnect()
                return@repeat
            }
            require(responseCode in 200..299) { "快手匿名分享页返回 $responseCode" }
            val html = connection.inputStream.use(::readLimitedHtml)
            val finalUrl = connection.url.toString()
            connection.disconnect()
            require(isKuaishouUrl(finalUrl)) { "快手短链接跳转到了未知站点" }
            return finalUrl to html
        }
        error("快手短链接跳转次数过多")
    }

    private fun findKuaishouPhoto(value: Any?, depth: Int = 0): JSONObject? {
        if (depth > 6) return null
        when (value) {
            is JSONObject -> {
                value.optJSONObject("photo")?.let { return it }
                val keys = value.keys()
                while (keys.hasNext()) {
                    findKuaishouPhoto(value.opt(keys.next()), depth + 1)?.let { return it }
                }
            }
            is JSONArray -> {
                for (index in 0 until value.length()) {
                    findKuaishouPhoto(value.opt(index), depth + 1)?.let { return it }
                }
            }
        }
        return null
    }

    private fun firstKuaishouUrl(values: JSONArray?): String? {
        if (values == null) return null
        for (index in 0 until values.length()) {
            val item = values.opt(index)
            val candidate = when (item) {
                is JSONObject -> text(item, "url")
                else -> item?.toString()?.trim()
            }
            if (candidate?.startsWith("http://") == true || candidate?.startsWith("https://") == true) {
                return candidate
            }
        }
        return null
    }

    private fun resolveKuaishouShare(sourceUrl: String): Map<String, Any?> {
        val (finalUrl, html) = fetchKuaishouPage(sourceUrl)
        fun extractPhoto(rawHtml: String): JSONObject? {
            val marker = "window.INIT_STATE ="
            val markerIndex = rawHtml.indexOf(marker)
            val jsonStart = rawHtml.indexOf('{', markerIndex + marker.length)
            val scriptEnd = rawHtml.indexOf("</script>", jsonStart)
            if (markerIndex < 0 || jsonStart < 0 || scriptEnd <= jsonStart) return null
            val state = runCatching {
                JSONObject(rawHtml.substring(jsonStart, scriptEnd).trim().removeSuffix(";"))
            }.getOrNull() ?: return null
            return findKuaishouPhoto(state)
        }
        val photo = extractPhoto(html) ?: run {
            val path = Uri.parse(finalUrl).path ?: Uri.parse(sourceUrl).path.orEmpty()
            val photoId = Regex("/(?:short-video|fw/photo|fw/long-video)/([A-Za-z0-9_-]{6,64})")
                .find(path)?.groupValues?.get(1)
            if (photoId != null) {
                extractPhoto(fetchKuaishouPage("https://v.m.chenzhongtech.com/fw/photo/$photoId").second)
            } else null
        } ?: error("快手匿名分享页没有返回作品详情")

        val specs = linkedMapOf<String, LocalOption>()
        val options = mutableListOf<Map<String, Any?>>()
        val kuaishouHeaders = mapOf(
            "User-Agent" to KUAISHOU_MOBILE_USER_AGENT,
            "Referer" to "https://v.kuaishou.com/",
        )
        val postImageUrls = linkedSetOf<String>()
        val extParams = photo.optJSONObject("ext_params")
        val atlas = extParams?.optJSONObject("atlas")
        val atlasCdn = atlas?.optJSONArray("cdn")?.optString(0)?.takeIf { it.isNotBlank() } ?: "p2.a.yximgs.com"
        val atlasList = atlas?.optJSONArray("list")
        if (atlasList != null) {
            for (index in 0 until atlasList.length()) {
                val raw = atlasList.optString(index).trim()
                if (raw.isEmpty()) continue
                val url = if (raw.startsWith("http://") || raw.startsWith("https://")) raw
                    else "https://$atlasCdn${if (raw.startsWith("/")) raw else "/$raw"}"
                postImageUrls += url
                if (postImageUrls.size >= 40) break
            }
        }
        for (key in listOf("imageUrls", "images")) {
            val values = photo.optJSONArray(key) ?: continue
            for (index in 0 until values.length()) {
                val item = values.opt(index)
                val imageUrl = when (item) {
                    is JSONObject -> text(item, "url") ?: firstKuaishouUrl(item.optJSONArray("urls"))
                    else -> item?.toString()?.trim()
                }
                if (imageUrl?.startsWith("http://") == true || imageUrl?.startsWith("https://") == true) {
                    postImageUrls += imageUrl
                }
                if (postImageUrls.size >= 40) break
            }
        }

        val width = positiveInt(photo, "width")
        val height = positiveInt(photo, "height")
        if (postImageUrls.isEmpty()) {
            data class KsStream(
                val w: Int,
                val h: Int,
                val url: String,
                val fallback: String?,
                val qualityLabel: String?,
                val fileSize: Long?,
            )
            val byRes = linkedMapOf<Pair<Int, Int>, KsStream>()
            val sets = photo.optJSONObject("manifest")?.optJSONArray("adaptationSet")
            if (sets != null) {
                for (i in 0 until sets.length()) {
                    val reps = sets.optJSONObject(i)?.optJSONArray("representation") ?: continue
                    for (j in 0 until reps.length()) {
                        val rep = reps.optJSONObject(j) ?: continue
                        val repUrl = text(rep, "url") ?: continue
                        if (!repUrl.startsWith("http://") && !repUrl.startsWith("https://")) continue
                        val repPath = Uri.parse(repUrl).path.orEmpty().lowercase()
                        if (repPath.endsWith(".m3u8") || repPath.contains("/video-hls/") || repPath.contains("/hls-ts/")) continue
                        val rw = positiveInt(rep, "width") ?: width ?: 0
                        val rh = positiveInt(rep, "height") ?: height ?: 0
                        val fsize = rep.optLong("fileSize", 0L).takeIf { it > 0L }
                        val fallback = firstHttpUrl(rep.optJSONArray("backupUrl"))
                        val key = rw to rh
                        val prev = byRes[key]
                        if (prev == null || (fsize ?: 0L) > (prev.fileSize ?: 0L)) {
                            byRes[key] = KsStream(rw, rh, repUrl, fallback, text(rep, "qualityLabel"), fsize)
                        }
                    }
                }
            }
            val mainUrl = firstKuaishouUrl(photo.optJSONArray("mainMvUrls"))
            if (mainUrl != null) {
                val key = (width ?: 0) to (height ?: 0)
                if (!byRes.containsKey(key)) {
                    byRes[key] = KsStream(key.first, key.second, mainUrl, null, null, null)
                }
            }
            val sorted = byRes.values.sortedWith(
                compareByDescending<KsStream> { minOf(it.w, it.h) }
                    .thenByDescending { maxOf(it.w, it.h) }
                    .thenByDescending { it.fileSize ?: 0L }
            )
            sorted.forEachIndexed { idx, stream ->
                val id = if (idx == 0) "video:kuaishou-share" else "video:kuaishou-share:${idx + 1}"
                val resText = if (stream.w > 0 && stream.h > 0) "${stream.w}x${stream.h}" else null
                val qTag = stream.qualityLabel ?: if (stream.w > 0 && stream.h > 0) "${minOf(stream.w, stream.h)}p" else null
                specs[id] = LocalOption(
                    "video",
                    "mp4",
                    directUrl = stream.url,
                    fallbackUrl = stream.fallback,
                    headers = kuaishouHeaders,
                )
                options += optionMap(
                    id = id,
                    kind = "video",
                    label = if (qTag != null) "$qTag · 快手无水印 MP4" else "快手公开视频 · 无水印 MP4",
                    extension = "mp4",
                    resolution = resText,
                    filesize = stream.fileSize,
                )
            }
        }

        val coverUrl = firstKuaishouUrl(photo.optJSONArray("coverUrls")) ?: postImageUrls.firstOrNull()
        val imageUrls = if (postImageUrls.isNotEmpty()) postImageUrls.toList() else listOfNotNull(coverUrl)
        imageUrls.forEachIndexed { index, imageUrl ->
            val isCover = postImageUrls.isEmpty() && imageUrl == coverUrl
            val id = if (isCover) "image:cover" else "image:${index + 1}"
            val extension = extensionFromUrl(imageUrl, "jpg")
            specs[id] = LocalOption(
                "image",
                extension,
                directUrl = imageUrl,
                headers = kuaishouHeaders,
            )
            options += optionMap(
                id = id,
                kind = "image",
                label = if (isCover) "最高质量封面" else "图片 ${index + 1}",
                extension = extension,
                previewUrl = imageUrl,
            )
        }
        require(options.isNotEmpty()) { "快手匿名分享页没有返回视频或图片地址" }

        val mediaId = UUID.randomUUID().toString()
        val photoId = text(photo, "photoId")
        val title = text(photo, "caption") ?: photoId?.let { "快手作品 $it" } ?: "快手作品"
        resolved[mediaId] = LocalMedia(sourceUrl, title, specs)
        val durationMs = positiveInt(photo, "duration")
            ?: extParams?.let { positiveInt(it, "sound") }
        return mapOf(
            "media_id" to mediaId,
            "source_url" to sourceUrl,
            "title" to title,
            "creator" to text(photo, "userName"),
            "platform" to "Kuaishou",
            "duration_seconds" to durationMs?.div(1000),
            "thumbnail_url" to coverUrl,
            "options" to options,
            "warnings" to listOf("不读取或发送你的登录 Cookie；匿名分享页可能使用站点临时 Cookie。"),
        )
    }

    private fun resolveXiaohongshuShare(
        sourceUrl: String,
        netscapeCookies: String? = null,
    ): Map<String, Any?> {
        val (finalUrl, html) = fetchPublicPage(sourceUrl, PUBLIC_DESKTOP_UA, ::isXiaohongshuUrl)
        val parsed = Uri.parse(finalUrl)
        if (
            parsed.path.orEmpty().contains("/404") ||
            parsed.query.orEmpty().contains("error_code=300031") ||
            html.contains("你访问的页面不见了") ||
            html.contains("当前笔记暂时无法浏览")
        ) {
            throw PublicPostUnavailable("小红书未公开返回该笔记；请复制 App 最新分享链接（含 xsec_token），或在设置中导入小红书 Cookie 后重试。")
        }
        val marker = Regex("window\\.__INITIAL_STATE__\\s*=\\s*").find(html)
            ?: error("小红书页面未包含笔记数据")
        val tail = html.substring(marker.range.last + 1)
        val scriptEnd = tail.indexOf("</script>")
        val rawState = (if (scriptEnd >= 0) tail.substring(0, scriptEnd) else tail).trim().removeSuffix(";")
        val sanitized = rawState.replace(Regex("(?<=[:,\\[\\s])undefined(?=[,\\]\\}\\s])"), "null")
        val state = JSONObject(sanitized)
        var note: JSONObject? = null
        val detailMap = state.optJSONObject("note")?.optJSONObject("noteDetailMap")
        if (detailMap != null) {
            val keys = detailMap.keys()
            while (keys.hasNext()) {
                val candidate = detailMap.optJSONObject(keys.next())?.optJSONObject("note")
                if (candidate != null && (candidate.has("video") || candidate.has("imageList") || candidate.has("noteId"))) {
                    note = candidate
                    break
                }
            }
        }
        if (note == null) {
            note = state.optJSONObject("noteData")?.optJSONObject("data")?.optJSONObject("noteData")
        }
        val resolvedNote = note ?: error("小红书页面未返回可用笔记详情")
        val xhsHeaders = mapOf(
            "User-Agent" to PUBLIC_DESKTOP_UA,
            "Referer" to "https://www.xiaohongshu.com/",
        )
        val specs = linkedMapOf<String, LocalOption>()
        val options = mutableListOf<Map<String, Any?>>()
        fun cleanUrl(raw: String?): String? {
            val trimmed = raw?.trim()?.replace("\\u002F", "/") ?: return null
            val https = when {
                trimmed.startsWith("//") -> "https:$trimmed"
                trimmed.startsWith("http://") -> "https://${trimmed.removePrefix("http://")}"
                else -> trimmed
            }
            return https.takeIf { it.startsWith("https://") }
        }
        val video = resolvedNote.optJSONObject("video")
        val streams = video?.optJSONObject("media")?.optJSONObject("stream")
        var videoCount = 0
        val originKey = video?.optJSONObject("consumer")?.let { text(it, "originVideoKey") }?.trimStart('/')
        if (originKey != null) {
            val originUrl = "https://sns-video-bd.xhscdn.com/$originKey"
            specs["video:xhs"] = LocalOption("video", "mp4", directUrl = originUrl, headers = xhsHeaders)
            options += optionMap("video:xhs", "video", "原画 · 小红书无水印 MP4", "mp4")
            videoCount++
        }
        for (codec in listOf("h264", "h265", "av1")) {
            val arr = streams?.optJSONArray(codec) ?: continue
            for (i in 0 until arr.length()) {
                val st = arr.optJSONObject(i) ?: continue
                val master = cleanUrl(text(st, "masterUrl")) ?: continue
                val id = if (videoCount == 0) "video:xhs" else "video:xhs:${videoCount + 1}"
                val w = positiveInt(st, "width")
                val h = positiveInt(st, "height")
                val size = st.optLong("size", 0L).takeIf { it > 0L }
                val res = if (w != null && h != null) "${w}×$h" else null
                val qTag = if (w != null && h != null) "${minOf(w, h)}p" else "原画"
                specs[id] = LocalOption("video", "mp4", directUrl = master, headers = xhsHeaders)
                options += optionMap(id, "video", "$qTag · 小红书无水印 MP4 · ${codec.uppercase()}", "mp4", resolution = res, filesize = size)
                videoCount++
            }
        }
        val imageList = resolvedNote.optJSONArray("imageList")
        var coverUrl: String? = null
        if (imageList != null) {
            for (index in 0 until minOf(imageList.length(), 40)) {
                val img = imageList.optJSONObject(index) ?: continue
                val imgUrl = cleanUrl(text(img, "urlDefault"))
                    ?: cleanUrl(text(img, "urlPre"))
                    ?: cleanUrl(text(img, "url"))
                if (imgUrl != null) {
                    if (coverUrl == null) coverUrl = imgUrl
                    val isVideoCover = videoCount > 0 && imageList.length() == 1
                    val id = if (isVideoCover) "image:cover" else "image:${index + 1}"
                    val ext = extensionFromUrl(imgUrl, "jpg")
                    specs[id] = LocalOption("image", ext, directUrl = imgUrl, headers = xhsHeaders)
                    options += optionMap(id, "image", if (isVideoCover) "最高质量封面" else "图片 ${index + 1}", ext, previewUrl = imgUrl)
                }
            }
        }
        require(options.isNotEmpty()) { "小红书页面没有返回可下载的视频或图片" }
        val mediaId = UUID.randomUUID().toString()
        val title = text(resolvedNote, "title") ?: text(resolvedNote, "desc") ?: "小红书笔记"
        resolved[mediaId] = LocalMedia(finalUrl, title, specs, netscapeCookies = netscapeCookies)
        return mapOf(
            "media_id" to mediaId,
            "source_url" to finalUrl,
            "title" to title.take(200),
            "creator" to resolvedNote.optJSONObject("user")?.let { text(it, "nickname") },
            "platform" to "Xiaohongshu",
            "thumbnail_url" to coverUrl,
            "options" to options,
            "warnings" to listOf("媒体来自小红书公开笔记页（无水印优先）。"),
        )
    }

    private fun douyinVideoId(value: String): String? {
        Regex("/(?:video|note|slides)/(\\d{10,})(?:/|$)").find(Uri.parse(value).path.orEmpty())?.let { return it.groupValues[1] }
        val uri = runCatching { Uri.parse(value) }.getOrNull() ?: return null
        for (key in listOf("modal_id", "aweme_id", "item_id")) {
            uri.getQueryParameter(key)?.takeIf { it.matches(Regex("\\d{10,}")) }?.let { return it }
        }
        return null
    }

    private class PublicPostUnavailable(message: String = "抖音未公开返回该作品。") : RuntimeException(message)

    private fun recordIesdouyinTtwid(url: String, connection: HttpURLConnection): String? {
        val host = runCatching { URL(url).host.lowercase() }.getOrDefault("")
        if (host != "iesdouyin.com" && !host.endsWith(".iesdouyin.com")) return null
        val cookieHeaders = connection.headerFields.entries
            .filter { it.key.equals("Set-Cookie", ignoreCase = true) }
            .flatMap { it.value.orEmpty() }
        for (raw in cookieHeaders) {
            val pair = raw.substringBefore(';').trim()
            if (pair.startsWith("ttwid=")) {
                val value = pair.removePrefix("ttwid=").trim()
                if (value.isNotEmpty() && value.length <= 512 && !value.contains('\r') && !value.contains('\n')) {
                    iesdouyinTtwid = value to System.currentTimeMillis()
                    return value
                }
            }
        }
        return null
    }

    private fun getIesdouyinTtwid(ua: String): String? {
        val cached = iesdouyinTtwid
        if (cached != null && System.currentTimeMillis() - cached.second < 1_200_000L) {
            return cached.first
        }
        val connection = URL("https://www.iesdouyin.com/").openConnection() as HttpURLConnection
        return try {
            connection.requestMethod = "HEAD"
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 10_000
            connection.readTimeout = 10_000
            connection.setRequestProperty("User-Agent", ua)
            connection.responseCode
            recordIesdouyinTtwid("https://www.iesdouyin.com/", connection)
        } catch (_: Throwable) {
            null
        } finally {
            connection.disconnect()
        }
    }

    private fun fetchPublicPage(
        url: String,
        ua: String,
        allowed: (String) -> Boolean,
    ): Pair<String, String> = fetchPublicPage(url, ua, null, allowed)

    private fun fetchPublicPage(
        url: String,
        ua: String,
        extraCookie: String?,
        allowed: (String) -> Boolean,
    ): Pair<String, String> {
        var current = url
        var cookieForHost = extraCookie
        repeat(6) {
            val parsed = URL(current)
            require(parsed.protocol == "https" && allowed(current)) { "公开分享页跳转到了未受支持的站点" }
            val connection = parsed.openConnection() as HttpURLConnection
            try {
                connection.instanceFollowRedirects = false
                connection.connectTimeout = 15_000
                connection.readTimeout = 15_000
                connection.setRequestProperty("User-Agent", ua)
                if (!cookieForHost.isNullOrBlank()) {
                    val host = parsed.host.lowercase()
                    if (host == "iesdouyin.com" || host.endsWith(".iesdouyin.com")) {
                        connection.setRequestProperty("Cookie", cookieForHost)
                    }
                }
                val status = connection.responseCode
                recordIesdouyinTtwid(current, connection)
                if (status in setOf(301, 302, 303, 307, 308)) {
                    val next = connection.getHeaderField("Location") ?: error("分享链接跳转无目标")
                    val resolvedNext = URL(parsed, next)
                    if (!resolvedNext.host.equals(parsed.host, ignoreCase = true)) {
                        cookieForHost = null
                    }
                    current = resolvedNext.toString()
                } else {
                    require(status in 200..299) { "公开分享页返回 $status" }
                    return current to connection.inputStream.use(::readLimitedHtml)
                }
            } finally {
                connection.disconnect()
            }
        }
        error("分享链接跳转次数过多")
    }

    private fun fetchDouyinVideoSsr(videoId: String): String {
        val ttwid = getIesdouyinTtwid(DOUYIN_MOBILE_USER_AGENT)
        val cookie = ttwid?.let { "ttwid=$it" }
        return fetchPublicPage(
            "https://www.iesdouyin.com/share/video/$videoId/",
            DOUYIN_MOBILE_USER_AGENT,
            cookie,
            ::isDouyinUrl,
        ).second
    }

    private fun resolveDouyinShare(sourceUrl: String): Map<String, Any?> {
        val (pageUrl, shortHtml) = if (douyinVideoId(sourceUrl) == null) {
            fetchPublicPage(sourceUrl, DOUYIN_MOBILE_USER_AGENT, ::isDouyinUrl)
        } else sourceUrl to ""
        val videoId = douyinVideoId(pageUrl) ?: error("无法从抖音链接识别作品 ID")
        val route = if (Regex("/(?:note|slides)/").containsMatchIn(Uri.parse(pageUrl).path.orEmpty())) "slides" else "video"
        val html = shortHtml.ifEmpty {
            runCatching {
                fetchPublicPage("https://www.iesdouyin.com/share/$route/$videoId/", DOUYIN_MOBILE_USER_AGENT, ::isDouyinUrl).second
            }.getOrDefault("")
        }
        var (parsedDetail, routerFiltered) = PublicPostPages.douyinRouterResult(html, videoId)
        var slidesinfoFiltered = false
        var captchaBlocked = false
        if (parsedDetail == null && !routerFiltered) {
            val primaryApi = "https://www.iesdouyin.com/web/api/v2/aweme/slidesinfo/?aweme_ids=%5B$videoId%5D" +
                if (route == "slides") "&request_source=200" else ""
            val retryApi = "https://www.iesdouyin.com/web/api/v2/aweme/slidesinfo/?aweme_ids=%5B$videoId%5D" +
                "&aid=1128&version_name=23.5.0&device_platform=android&os_version=2333"
            for (api in listOf(primaryApi, retryApi)) {
                val data = runCatching {
                    JSONObject(fetchPublicPage(api, DOUYIN_MOBILE_USER_AGENT, ::isDouyinUrl).second)
                }.getOrNull()
                if (data != null && data.optInt("status_code", -1) == 0) {
                    if (PublicPostPages.matchingItem(data.optJSONArray("filter_list"), videoId) != null) {
                        slidesinfoFiltered = true
                    } else {
                        val candidate = PublicPostPages.matchingItem(data.optJSONArray("aweme_details"), videoId)
                        if (candidate != null) {
                            parsedDetail = candidate
                            slidesinfoFiltered = false
                            break
                        }
                    }
                }
            }
        }
        if (parsedDetail == null && !routerFiltered) {
            val ssrHtml = runCatching { fetchDouyinVideoSsr(videoId) }.getOrDefault("")
            if (ssrHtml.isNotEmpty()) {
                val (ssrItem, ssrFiltered) = PublicPostPages.douyinRouterResult(ssrHtml, videoId)
                if (ssrItem != null) {
                    parsedDetail = ssrItem
                } else if (ssrFiltered) {
                    routerFiltered = true
                } else if (PublicPostPages.isDouyinCaptchaHtml(ssrHtml)) {
                    iesdouyinTtwid = null
                    captchaBlocked = true
                }
            }
        }
        val detail = parsedDetail ?: when {
            routerFiltered -> throw PublicPostUnavailable()
            captchaBlocked -> error("抖音当前触发安全验证，请稍等片刻后重试")
            slidesinfoFiltered -> throw PublicPostUnavailable()
            else -> error("抖音公开分享页未提供该作品，可检查链接或在原站确认可见性")
        }
        val status = detail.optJSONObject("status")
        if (listOf("is_private", "is_delete", "is_prohibited", "self_see").any { status?.optBoolean(it) == true }) throw PublicPostUnavailable()
        val canonical = PublicPostPages.douyinCanonical(detail, videoId, route)
        val images = PublicPostPages.douyinImages(detail)
        val previews = PublicPostPages.douyinPreviews(images)
        val video = detail.optJSONObject("video") ?: JSONObject()
        val specs = linkedMapOf<String, LocalOption>()
        val options = mutableListOf<Map<String, Any?>>()
        val douyinHeaders = mapOf("User-Agent" to DOUYIN_MOBILE_USER_AGENT)
        val imageCount = images?.length() ?: 0
        val defaultWidth = positiveInt(video, "width")
        val defaultHeight = positiveInt(video, "height")

        fun cleanPlayUrl(addr: JSONObject?): Pair<String?, String?> {
            val list = addr?.optJSONArray("url_list") ?: return null to null
            val urls = (0 until list.length()).mapNotNull { i ->
                list.optString(i).trim().takeIf { it.startsWith("http://") || it.startsWith("https://") }
            }
            val clean = urls.firstOrNull { !it.contains("/playwm/") && !it.contains("watermark=1") }
            if (clean != null) return clean to urls.firstOrNull { it != clean }
            val first = urls.firstOrNull() ?: return null to null
            return MediaUrlNormalizer.normalizeDouyinPlayUrl(first) to first
        }

        if (!canonical.contains("/note/") && imageCount == 0) {
            data class DyStream(
                val w: Int?,
                val h: Int?,
                val isH265: Boolean,
                val fps: Double?,
                val bitRate: Int?,
                val dataSize: Long?,
                val url: String,
                val fallback: String?,
            )
            val byKey = linkedMapOf<Triple<Int?, Int?, Boolean>, DyStream>()
            fun addStream(stream: DyStream) {
                val key = Triple(stream.w, stream.h, stream.isH265)
                val prev = byKey[key]
                if (prev == null || (stream.dataSize ?: 0L) > (prev.dataSize ?: 0L)) {
                    byKey[key] = stream
                }
            }
            val bitRates = video.optJSONArray("bit_rate")
            if (bitRates != null) {
                for (i in 0 until bitRates.length()) {
                    val br = bitRates.optJSONObject(i) ?: continue
                    val pa = br.optJSONObject("play_addr") ?: continue
                    val (u, fb) = cleanPlayUrl(pa)
                    if (u != null) {
                        addStream(
                            DyStream(
                                w = positiveInt(pa, "width") ?: defaultWidth,
                                h = positiveInt(pa, "height") ?: defaultHeight,
                                isH265 = br.optInt("is_h265", 0) != 0,
                                fps = br.optDouble("FPS", 0.0).takeIf { it > 0.0 },
                                bitRate = positiveInt(br, "bit_rate"),
                                dataSize = pa.optLong("data_size", 0L).takeIf { it > 0L },
                                url = u,
                                fallback = fb,
                            ),
                        )
                    }
                }
            }
            for (addrKey in listOf("play_addr", "play_addr_h264")) {
                val pa = video.optJSONObject(addrKey) ?: continue
                val (u, fb) = cleanPlayUrl(pa)
                if (u != null) {
                    addStream(
                        DyStream(
                            w = positiveInt(pa, "width") ?: defaultWidth,
                            h = positiveInt(pa, "height") ?: defaultHeight,
                            isH265 = false,
                            fps = null,
                            bitRate = null,
                            dataSize = pa.optLong("data_size", 0L).takeIf { it > 0L },
                            url = u,
                            fallback = fb,
                        ),
                    )
                }
            }
            if (byKey.isEmpty()) {
                val (u, fb) = cleanPlayUrl(video.optJSONObject("download_addr"))
                if (u != null) {
                    addStream(DyStream(defaultWidth, defaultHeight, false, null, null, null, u, fb))
                }
            }
            val sorted = byKey.values.sortedWith(
                compareByDescending<DyStream> { if (it.w != null && it.h != null) minOf(it.w, it.h) else 0 }
                    .thenByDescending { if (it.w != null && it.h != null) maxOf(it.w, it.h) else 0 }
                    .thenByDescending { if (it.isH265) 0 else 1 }
                    .thenByDescending { it.dataSize ?: 0L }
                    .thenByDescending { it.bitRate ?: 0 }
            )
            sorted.take(8).forEachIndexed { idx, stream ->
                val id = if (idx == 0) "video:douyin-share" else "video:douyin-share:${idx + 1}"
                val ratioParam = Uri.parse(stream.url).getQueryParameter("ratio")
                val resolution = ratioParam ?: if (stream.w != null && stream.h != null) "${stream.w}×${stream.h}" else null
                val qualityTag = if (stream.w != null && stream.h != null) "${minOf(stream.w, stream.h)}p" else ratioParam
                val codecTag = if (stream.isH265) "H.265" else "H.264"
                val label = listOfNotNull(qualityTag, "无水印 MP4", codecTag).joinToString(" · ")
                specs[id] = LocalOption(
                    "video",
                    "mp4",
                    directUrl = stream.url,
                    fallbackUrl = stream.fallback?.takeIf { it != stream.url },
                    headers = douyinHeaders,
                )
                options += optionMap(
                    id = id,
                    kind = "video",
                    label = label,
                    extension = "mp4",
                    resolution = resolution,
                    bitrate = stream.bitRate?.div(1000),
                    fps = stream.fps,
                    filesize = stream.dataSize,
                )
            }
        }
        val music = detail.optJSONObject("music")
        val isGallery = canonical.contains("/note/") || imageCount > 0
        val musicUrl = PublicPostPages.extractDouyinGalleryAudioUrl(music, video, isGallery)
        if (musicUrl != null) {
            val audioExt = extensionFromUrl(musicUrl, "mp3").takeIf { it in AUDIO_EXTENSIONS } ?: "mp3"
            val musicTitle = music?.let { text(it, "title") }?.take(24)
            specs["audio:douyin-music"] = LocalOption("audio", audioExt, directUrl = musicUrl, headers = douyinHeaders)
            options += optionMap(
                id = "audio:douyin-music",
                kind = "audio",
                label = if (musicTitle != null) "原声音乐 · $musicTitle (${audioExt.uppercase()})" else "原声音乐 · ${audioExt.uppercase()}",
                extension = audioExt,
            )
        }
        val coverUrl = firstHttpUrl(video.optJSONObject("origin_cover")?.optJSONArray("url_list"))
            ?: firstHttpUrl(video.optJSONObject("cover")?.optJSONArray("url_list"))
        if (coverUrl != null && !canonical.contains("/note/") && specs.isNotEmpty() && imageCount == 0) {
            val extension = extensionFromUrl(coverUrl, "jpg")
            specs["image:cover"] = LocalOption(
                "image",
                extension,
                directUrl = coverUrl,
                headers = douyinHeaders,
            )
            options += optionMap(
                id = "image:cover",
                kind = "image",
                label = "最高质量封面",
                extension = extension,
                previewUrl = coverUrl,
            )
        }
        if (images != null) {
            for (index in 0 until images.length()) {
                val image = images.optJSONObject(index) ?: continue
                val (imageUrl, imageFallback) = PublicPostPages.selectDouyinImageUrls(image)
                if (imageUrl == null) continue
                val id = "image:${index + 1}"
                val extension = extensionFromUrl(imageUrl, "jpg")
                specs[id] = LocalOption(
                    "image",
                    extension,
                    directUrl = imageUrl,
                    fallbackUrl = imageFallback,
                    headers = douyinHeaders,
                )
                options += optionMap(
                    id,
                    "image",
                    "图片 ${index + 1}",
                    extension,
                    previewUrl = imageUrl,
                )
                val (liveUrl, liveFallback) = cleanPlayUrl(image.optJSONObject("video")?.optJSONObject("play_addr"))
                if (liveUrl != null && !Uri.parse(liveUrl).path.orEmpty().lowercase().endsWith(".mp3")) {
                    val liveId = "video:live:${index + 1}"
                    specs[liveId] = LocalOption("video", "mp4", directUrl = liveUrl, fallbackUrl = liveFallback, headers = douyinHeaders)
                    options += optionMap(liveId, "video", "实况视频 ${index + 1} · 无水印 MP4", "mp4")
                }
            }
        }
        require(options.isNotEmpty()) { "匿名分享页没有返回视频或图片地址" }
        val mediaId = UUID.randomUUID().toString()
        val title = text(detail, "desc") ?: "抖音作品 $videoId"
        val author = detail.optJSONObject("author")
        resolved[mediaId] = LocalMedia(
            canonical,
            title,
            specs,
        )
        return mapOf(
            "media_id" to mediaId,
            "source_url" to canonical,
            "title" to title,
            "creator" to author?.let { text(it, "nickname") },
            "platform" to "Douyin",
            "preview_image_urls" to previews,
            "duration_seconds" to positiveInt(video, "duration")?.div(1000),
            "thumbnail_url" to (coverUrl ?: previews.firstOrNull()),
            "options" to options,
            "warnings" to listOf("已从抖音公开分享数据提取（无水印高清优先）。"),
        )
    }

    private fun firstHttpUrl(values: JSONArray?): String? {
        if (values == null) return null
        for (index in 0 until values.length()) {
            val value = values.optString(index).trim()
            if (value.startsWith("http://") || value.startsWith("https://")) return value
        }
        return null
    }

    private fun effectiveEntry(root: JSONObject): JSONObject {
        if (root.optJSONArray("formats")?.length() ?: 0 > 0) return root
        val entries = root.optJSONArray("entries") ?: return root
        for (index in 0 until entries.length()) {
            val item = entries.optJSONObject(index) ?: continue
            if ((item.optJSONArray("formats")?.length() ?: 0) > 0) return item
        }
        return root
    }

    private fun addVideoOptions(
        formats: JSONArray?,
        specs: MutableMap<String, LocalOption>,
        options: MutableList<Map<String, Any?>>,
    ) {
        if (formats == null) return
        val candidates = mutableListOf<JSONObject>()
        for (index in 0 until formats.length()) {
            val item = formats.optJSONObject(index) ?: continue
            val formatId = text(item, "format_id") ?: continue
            val videoCodec = text(item, "vcodec")
            if (videoCodec.isNullOrBlank() || videoCodec == "none") continue
            if (formatId.isBlank()) continue
            candidates += item
        }
        val seen = mutableSetOf<String>()
        candidates.sortedWith(
            compareByDescending<JSONObject> { it.optInt("height", 0) }
                .thenByDescending { it.optDouble("fps", 0.0) }
                .thenByDescending { it.optDouble("tbr", 0.0) },
        ).take(60).forEach { item ->
            val formatId = text(item, "format_id") ?: return@forEach
            val height = item.optInt("height", 0).takeIf { it > 0 }
            val width = item.optInt("width", 0).takeIf { it > 0 }
            val fps = item.optDouble("fps", 0.0).takeIf { it > 0 }
            val extension = text(item, "ext")?.lowercase() ?: "mp4"
            val hasAudio = text(item, "acodec").let { !it.isNullOrBlank() && it != "none" }
            val key = "$width:$height:${fps?.toInt()}:$extension:$hasAudio"
            if (!seen.add(key) || options.count { it["kind"] == "video" } >= 30) return@forEach
            val id = "video:$formatId"
            val selector = if (hasAudio) {
                formatId
            } else if (extension in setOf("mp4", "m4v", "mov")) {
                "$formatId+bestaudio[ext=m4a]/$formatId+bestaudio/$formatId"
            } else {
                "$formatId+bestaudio/$formatId"
            }
            specs[id] = LocalOption(
                kind = "video",
                extension = extension,
                selector = selector,
                headers = safeHttpHeaders(item.optJSONObject("http_headers")),
            )
            val label = buildList {
                add(height?.let { "${it}p" } ?: text(item, "format_note") ?: "视频")
                if (fps != null && fps > 30) add("${fps.toInt()}fps")
                add(extension.uppercase())
                add(if (hasAudio) "音画合一" else "自动合并音频")
            }.joinToString(" · ")
            val size = positiveLong(item, "filesize") ?: positiveLong(item, "filesize_approx")
            options += optionMap(
                id = id,
                kind = "video",
                label = label,
                extension = extension,
                resolution = if (width != null && height != null) "${width}×${height}" else height?.let { "${it}p" },
                fps = fps,
                filesize = size,
                requiresMerge = !hasAudio,
            )
        }
    }

    private fun addAudioOptions(
        formats: JSONArray?,
        specs: MutableMap<String, LocalOption>,
        options: MutableList<Map<String, Any?>>,
    ) {
        if (formats == null) return
        var hasAudio = false
        for (index in 0 until formats.length()) {
            val codec = text(formats.optJSONObject(index) ?: continue, "acodec")
            if (!codec.isNullOrBlank() && codec != "none") {
                hasAudio = true
                break
            }
        }
        if (!hasAudio) return
        val presets = listOf(
            AudioPreset("audio:m4a:256", "M4A · 256 kbps", "m4a", "256K"),
            AudioPreset("audio:mp3:320", "MP3 · 320 kbps", "mp3", "320K"),
            AudioPreset("audio:mp3:192", "MP3 · 192 kbps", "mp3", "192K"),
        )
        presets.forEach { preset ->
            specs[preset.id] = LocalOption(
                kind = "audio",
                extension = preset.extension,
                selector = "bestaudio/best",
                audioQuality = preset.quality,
            )
            options += optionMap(
                id = preset.id,
                kind = "audio",
                label = preset.label,
                extension = preset.extension,
                bitrate = preset.quality.removeSuffix("K").toIntOrNull(),
            )
        }
    }

    private fun addEntryImages(
        entries: JSONArray?,
        specs: MutableMap<String, LocalOption>,
        options: MutableList<Map<String, Any?>>,
    ): Int {
        if (entries == null) return 0
        var imageIndex = 0
        for (index in 0 until entries.length()) {
            val item = entries.optJSONObject(index) ?: continue
            val direct = text(item, "url") ?: continue
            val extension = (text(item, "ext") ?: extensionFromUrl(direct, "")).lowercase()
            if (extension !in IMAGE_EXTENSIONS) continue
            imageIndex += 1
            val id = "image:entry:$imageIndex"
            specs[id] = LocalOption(
                "image",
                extension,
                directUrl = direct,
                headers = safeHttpHeaders(item.optJSONObject("http_headers")),
            )
            options += optionMap(
                id = id,
                kind = "image",
                label = "图集图片 $imageIndex · ${extension.uppercase()}",
                extension = extension,
                previewUrl = direct,
            )
            if (imageIndex >= 40) break
        }
        return imageIndex
    }

    private fun addDirectMediaOption(
        sourceUrl: String,
        info: JSONObject,
        specs: MutableMap<String, LocalOption>,
        options: MutableList<Map<String, Any?>>,
    ) {
        val direct = text(info, "url") ?: sourceUrl
        val extension = (text(info, "ext") ?: extensionFromUrl(direct, "mp4")).lowercase()
        val kind = when (extension) {
            in IMAGE_EXTENSIONS -> "image"
            in AUDIO_EXTENSIONS -> "audio"
            else -> "video"
        }
        val id = "$kind:direct"
        specs[id] = LocalOption(
            kind,
            extension,
            directUrl = direct,
            headers = safeHttpHeaders(info.optJSONObject("http_headers")),
        )
        options += optionMap(
            id = id,
            kind = kind,
            label = "原始${kindLabel(kind)} · ${extension.uppercase()}",
            extension = extension,
            previewUrl = direct.takeIf { kind == "image" },
        )
    }

    private fun downloadLocally(
        mediaId: String,
        optionId: String,
        processId: String,
        destination: String,
        customDestinationUri: String?,
    ): Map<String, Any?> {
        ensureEngine()
        val media = resolved[mediaId] ?: error("解析结果已过期，请重新解析链接")
        val option = media.options[optionId] ?: error("所选格式不存在，请重新解析")
        val taskDir = File(cacheDir, "local-media/$processId")
        taskDir.deleteRecursively()
        taskDir.mkdirs()
        progressState[processId] = ProgressState()
        try {
            checkNotCancelled(processId)
            val output = if (option.directUrl != null) {
                downloadDirect(option, media.title, taskDir, processId)
            } else {
                downloadWithYtDlp(media, option, taskDir, processId)
            }
            checkNotCancelled(processId)
            require(output.length() <= MAX_DOWNLOAD_BYTES) { "最终文件超过 8 GB 安全上限" }
            val published = publishFile(output, destination, option.kind, customDestinationUri)
            emitProgress(
                processId,
                100.0,
                0,
                "下载完成",
                force = true,
                downloadedBytes = output.length(),
                totalBytes = output.length(),
            )
            return mapOf(
                "filename" to published.name,
                "path" to published.location,
                "message" to publishedMessage(destination, published.name),
            )
        } catch (error: Throwable) {
            if (processId in cancelledProcesses) throw DownloadCancelledException()
            throw error
        } finally {
            activeConnections.remove(processId)?.disconnect()
            cancelledProcesses.remove(processId)
            progressState.remove(processId)
            taskDir.deleteRecursively()
        }
    }

    private fun downloadWithYtDlp(
        media: LocalMedia,
        option: LocalOption,
        taskDir: File,
        processId: String,
    ): File {
        val template = File(taskDir, "%(title).160B [%(id)s].%(ext)s").absolutePath
        val request = YoutubeDLRequest(media.sourceUrl)
            .addOption("--no-playlist")
            .addOption("--no-mtime")
            .addOption("--newline")
            .addOption("--concurrent-fragments", "4")
            .addOption("--retries", "4")
            .addOption("-o", template)
        option.selector?.let { request.addOption("-f", it) }
        option.headers.forEach { (name, value) ->
            request.addOption("--add-header", "$name:$value")
        }
        request.addOption("--max-filesize", MAX_DOWNLOAD_BYTES.toString())
        if (option.kind == "audio") {
            request
                .addOption("--extract-audio")
                .addOption("--audio-format", option.extension)
                .addOption("--audio-quality", option.audioQuality ?: "0")
        }
        engineLock.read {
            withResolverCookieFile(media.bilibiliCookie, media.douyinCookie, media.netscapeCookies) { cookieFile ->
                cookieFile?.let { request.addOption("--cookies", it.absolutePath) }
                YoutubeDL.getInstance().execute(request, processId) { progress, eta, line ->
                    val metrics = parseYtDlpProgress(line, progress.toDouble())
                    emitProgress(
                        processId,
                        progress.toDouble(),
                        eta,
                        line,
                        downloadedBytes = metrics?.downloadedBytes,
                        totalBytes = metrics?.totalBytes,
                        reportedSpeedBytesPerSecond = metrics?.speedBytesPerSecond,
                    )
                }
            }
        }
        return taskDir.walkTopDown()
            .filter { it.isFile && !it.name.endsWith(".part") && !it.name.endsWith(".ytdl") }
            .maxByOrNull { it.length() }
            ?: error("下载完成但没有找到输出文件")
    }

    private fun downloadDirect(
        option: LocalOption,
        title: String,
        taskDir: File,
        processId: String,
    ): File {
        val directUrl = option.directUrl ?: error("媒体直链不存在")
        val candidates = listOfNotNull(directUrl, option.fallbackUrl).distinct()
        var lastError: Throwable? = null
        candidates.forEachIndexed { index, candidate ->
            try {
                if (index > 0) {
                    emitProgress(processId, 0.0, null, "无水印源不可用，正在使用原站兼容源", force = true)
                }
                return downloadDirectAttempt(option, candidate, title, taskDir, processId)
            } catch (error: Throwable) {
                if (error is DownloadCancelledException || processId in cancelledProcesses) throw error
                lastError = error
            }
        }
        throw lastError ?: error("媒体下载失败")
    }

    private fun downloadDirectAttempt(
        option: LocalOption,
        directUrl: String,
        title: String,
        taskDir: File,
        processId: String,
    ): File {
        val extension = option.extension.ifBlank { extensionFromUrl(directUrl, "bin") }
        val target = File(taskDir, FilenameSanitizer.withExtension(title, extension))
        target.delete()
        val connection = URL(directUrl).openConnection() as HttpURLConnection
        activeConnections[processId] = connection
        connection.instanceFollowRedirects = true
        connection.connectTimeout = 20_000
        connection.readTimeout = 45_000
        val headers = option.headers.toMutableMap()
        headers.putIfAbsent(
            "User-Agent",
            "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/124 Mobile Safari/537.36",
        )
        headers.forEach(connection::setRequestProperty)
        try {
            checkNotCancelled(processId)
            connection.connect()
            require(connection.responseCode in 200..299) { "媒体服务器返回 ${connection.responseCode}" }
            val total = connection.contentLengthLong
            require(total <= 0 || total <= MAX_DOWNLOAD_BYTES) { "文件超过 8 GB 安全上限" }
            connection.inputStream.use { input ->
                FileOutputStream(target).use { output ->
                    val buffer = ByteArray(64 * 1024)
                    var downloaded = 0L
                    var count = input.read(buffer)
                    if (
                        count > 0 &&
                        MediaUrlNormalizer.isObviousTextMediaError(
                            connection.getHeaderField("Content-Type"),
                            buffer,
                            count,
                        )
                    ) {
                        error("媒体源返回了文本错误页或播放清单")
                    }
                    while (count >= 0) {
                        checkNotCancelled(processId)
                        if (count > 0) {
                            output.write(buffer, 0, count)
                            downloaded += count
                            require(downloaded <= MAX_DOWNLOAD_BYTES) { "文件超过 8 GB 安全上限" }
                            val progress = if (total > 0) downloaded * 100.0 / total else 0.0
                            emitProgress(
                                processId,
                                progress,
                                null,
                                "正在下载",
                                downloadedBytes = downloaded,
                                totalBytes = total.takeIf { it > 0 },
                            )
                        }
                        count = input.read(buffer)
                    }
                    require(downloaded > 0) { "媒体源返回空响应" }
                }
            }
            return target
        } catch (error: Throwable) {
            target.delete()
            throw error
        } finally {
            activeConnections.remove(processId, connection)
            connection.disconnect()
        }
    }

    private fun publishFile(
        source: File,
        destination: String,
        mediaType: String,
        customDestinationUri: String?,
    ): PublishedFile = when (destination) {
        "gallery" -> {
            require(mediaType == "image" || mediaType == "video") {
                "只有图片和视频可以保存到相册"
            }
            publishToGallery(source, mediaType)
        }
        "custom" -> publishToCustomDirectory(
            source,
            customDestinationUri ?: error("请先选择保存目录"),
        )
        "files", "downloads" -> publishToDownloads(source)
        else -> error("保存位置不受支持")
    }

    private fun publishedMessage(destination: String, name: String): String = when (destination) {
        "gallery" -> "已保存到系统相册"
        "custom" -> "已保存到自选目录/$name"
        else -> "已保存到 Download/langbai解析/$name"
    }

    private fun publishToCustomDirectory(source: File, treeUriValue: String): PublishedFile {
        val treeUri = runCatching { Uri.parse(treeUriValue) }.getOrNull()
            ?: error("自选目录地址无效")
        require(treeUri.scheme == "content") { "自选目录地址无效" }
        val persisted = contentResolver.persistedUriPermissions.any {
            it.uri == treeUri && it.isWritePermission
        }
        require(persisted) { "自选目录权限已失效，请重新选择" }
        val directory = DocumentFile.fromTreeUri(this, treeUri)
            ?.takeIf { it.isDirectory && it.canWrite() }
            ?: error("无法写入自选目录")
        val name = uniqueDocumentName(directory, FilenameSanitizer.filename(source.name))
        val target = directory.createFile(mimeType(name), name)
            ?: error("无法在自选目录中创建文件")
        try {
            contentResolver.openOutputStream(target.uri, "w")?.use { output ->
                source.inputStream().use { it.copyTo(output) }
            } ?: error("无法写入自选目录")
            return PublishedFile(target.name ?: name, target.uri.toString())
        } catch (error: Throwable) {
            target.delete()
            throw error
        }
    }

    private fun uniqueDocumentName(directory: DocumentFile, filename: String): String {
        if (directory.findFile(filename) == null) return filename
        for (index in 2 until 10_000) {
            val candidate = FilenameSanitizer.collisionName(filename, index)
            if (directory.findFile(candidate) == null) return candidate
        }
        return FilenameSanitizer.filename("${UUID.randomUUID()}-$filename")
    }

    private fun publishToDownloads(source: File): PublishedFile {
        val name = FilenameSanitizer.filename(source.name)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val values = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                put(MediaStore.MediaColumns.MIME_TYPE, mimeType(name))
                put(
                    MediaStore.MediaColumns.RELATIVE_PATH,
                    "${Environment.DIRECTORY_DOWNLOADS}/langbai解析",
                )
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            }
            val collection = MediaStore.Downloads.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
            val uri = contentResolver.insert(collection, values)
                ?: error("无法创建系统下载文件")
            try {
                contentResolver.openOutputStream(uri)?.use { output ->
                    source.inputStream().use { it.copyTo(output) }
                } ?: error("无法写入系统下载文件")
                values.clear()
                values.put(MediaStore.MediaColumns.IS_PENDING, 0)
                contentResolver.update(uri, values, null, null)
                return PublishedFile(name, uri.toString())
            } catch (error: Throwable) {
                contentResolver.delete(uri, null, null)
                throw error
            }
        }

        @Suppress("DEPRECATION")
        val base = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
        val directory = File(base, "langbai解析").apply { mkdirs() }
        val destination = uniqueFile(directory, name)
        source.copyTo(destination, overwrite = false)
        return PublishedFile(destination.name, destination.absolutePath)
    }

    private fun publishToGallery(source: File, mediaType: String): PublishedFile {
        val name = FilenameSanitizer.filename(source.name)
        val directoryName = if (mediaType == "image") {
            Environment.DIRECTORY_PICTURES
        } else {
            Environment.DIRECTORY_MOVIES
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val values = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                put(MediaStore.MediaColumns.MIME_TYPE, mimeType(name))
                put(MediaStore.MediaColumns.RELATIVE_PATH, "$directoryName/langbai解析")
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            }
            val collection = if (mediaType == "image") {
                MediaStore.Images.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
            } else {
                MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
            }
            val uri = contentResolver.insert(collection, values)
                ?: error("无法在系统相册中创建媒体文件")
            try {
                contentResolver.openOutputStream(uri)?.use { output ->
                    source.inputStream().use { it.copyTo(output) }
                } ?: error("无法写入系统相册")
                values.clear()
                values.put(MediaStore.MediaColumns.IS_PENDING, 0)
                contentResolver.update(uri, values, null, null)
                return PublishedFile(name, uri.toString())
            } catch (error: Throwable) {
                contentResolver.delete(uri, null, null)
                throw error
            }
        }

        @Suppress("DEPRECATION")
        val base = Environment.getExternalStoragePublicDirectory(directoryName)
        val directory = File(base, "langbai解析").apply { mkdirs() }
        val destination = uniqueFile(directory, name)
        source.copyTo(destination, overwrite = false)
        MediaScannerConnection.scanFile(
            applicationContext,
            arrayOf(destination.absolutePath),
            arrayOf(mimeType(destination.name)),
            null,
        )
        return PublishedFile(destination.name, destination.absolutePath)
    }

    private fun emitProgress(
        processId: String,
        progress: Double,
        etaSeconds: Long?,
        status: String?,
        force: Boolean = false,
        downloadedBytes: Long? = null,
        totalBytes: Long? = null,
        reportedSpeedBytesPerSecond: Double? = null,
    ) {
        val now = System.currentTimeMillis()
        val normalized = progress.coerceIn(0.0, 100.0)
        val state = progressState.computeIfAbsent(processId) { ProgressState() }
        var instantSpeed = reportedSpeedBytesPerSecond
        var averageSpeed: Double? = null
        synchronized(state) {
            if (downloadedBytes != null) {
                if (state.startedAt == 0L || downloadedBytes < state.lastBytes) {
                    state.startedAt = now
                    state.lastBytes = 0
                    state.lastBytesAt = now
                }
                val sampleMillis = now - state.lastBytesAt
                if (instantSpeed == null && sampleMillis > 0) {
                    instantSpeed = (downloadedBytes - state.lastBytes).coerceAtLeast(0) * 1000.0 / sampleMillis
                }
                val elapsedMillis = now - state.startedAt
                if (elapsedMillis > 0) {
                    averageSpeed = downloadedBytes * 1000.0 / elapsedMillis
                }
                state.lastBytes = downloadedBytes
                state.lastBytesAt = now
            }
            if (
                !force &&
                normalized < 100.0 &&
                normalized - state.progress < 1.0 &&
                now - state.timestamp < 500
            ) {
                return
            }
            state.progress = normalized
            state.timestamp = now
        }
        mainHandler.post {
            channel.invokeMethod(
                "downloadProgress",
                mapOf(
                    "process_id" to processId,
                    "progress" to normalized,
                    "eta_seconds" to etaSeconds,
                    "status" to status,
                    "downloaded_bytes" to downloadedBytes,
                    "total_bytes" to totalBytes,
                    "speed_bytes_per_second" to instantSpeed,
                    "average_speed_bytes_per_second" to averageSpeed,
                ),
            )
        }
    }

    private fun parseYtDlpProgress(line: String?, progress: Double): DownloadMetrics? {
        if (line.isNullOrBlank()) return null
        val totalMatch = Regex("\\bof\\s+~?\\s*([0-9.]+)\\s*([KMGTPE]?i?B)\\b", RegexOption.IGNORE_CASE)
            .find(line)
        val total = totalMatch?.let {
            parseByteQuantity(it.groupValues[1], it.groupValues[2])
        }
        val speedMatch = Regex("\\bat\\s+([0-9.]+)\\s*([KMGTPE]?i?B)/s\\b", RegexOption.IGNORE_CASE)
            .find(line)
        val speed = speedMatch?.let {
            parseByteQuantity(it.groupValues[1], it.groupValues[2])?.toDouble()
        }
        if (total == null && speed == null) return null
        return DownloadMetrics(
            downloadedBytes = total?.let { (it * progress.coerceIn(0.0, 100.0) / 100.0).toLong() },
            totalBytes = total,
            speedBytesPerSecond = speed,
        )
    }

    private fun parseByteQuantity(number: String, unit: String): Long? {
        val value = number.toDoubleOrNull() ?: return null
        val normalized = unit.uppercase(Locale.ROOT)
        val power = when (normalized.firstOrNull()) {
            'K' -> 1
            'M' -> 2
            'G' -> 3
            'T' -> 4
            'P' -> 5
            'E' -> 6
            else -> 0
        }
        val base = if ("IB" in normalized) 1024.0 else 1000.0
        return (value * Math.pow(base, power.toDouble())).toLong()
    }

    private fun checkNotCancelled(processId: String) {
        if (processId in cancelledProcesses || Thread.currentThread().isInterrupted) {
            throw DownloadCancelledException()
        }
    }

    private fun readLimitedHtml(input: InputStream): String {
        val output = ByteArrayOutputStream()
        val buffer = ByteArray(64 * 1024)
        var total = 0
        while (true) {
            val count = input.read(buffer)
            if (count < 0) break
            total += count
            require(total <= MAX_HTML_BYTES) { "页面响应体超过 8 MB 安全上限" }
            output.write(buffer, 0, count)
        }
        return output.toString(Charsets.UTF_8.name())
    }

    private fun safeHttpHeaders(value: JSONObject?): Map<String, String> {
        if (value == null) return emptyMap()
        val result = linkedMapOf<String, String>()
        val keys = value.keys()
        while (keys.hasNext()) {
            val rawName = keys.next()
            val name = SAFE_HEADER_NAMES.firstOrNull { it.equals(rawName, ignoreCase = true) }
                ?: continue
            val headerValue = value.optString(rawName).trim()
            if (headerValue.isNotEmpty() && '\r' !in headerValue && '\n' !in headerValue) {
                result[name] = headerValue.take(2048)
            }
        }
        return result
    }

    private fun optionMap(
        id: String,
        kind: String,
        label: String,
        extension: String,
        resolution: String? = null,
        bitrate: Int? = null,
        fps: Double? = null,
        filesize: Long? = null,
        requiresMerge: Boolean = false,
        previewUrl: String? = null,
    ): Map<String, Any?> = mapOf(
        "id" to id,
        "kind" to kind,
        "label" to label,
        "extension" to extension,
        "resolution" to resolution,
        "bitrate_kbps" to bitrate,
        "fps" to fps,
        "filesize" to filesize,
        "filesize_label" to filesize?.let(::humanBytes),
        "requires_merge" to requiresMerge,
        "preview_url" to previewUrl,
    )

    private fun text(objectValue: JSONObject, key: String): String? {
        val value = objectValue.opt(key)
        return if (value == null || value == JSONObject.NULL) null else value.toString().trim().ifEmpty { null }
    }

    private fun positiveInt(objectValue: JSONObject, key: String): Int? =
        objectValue.optInt(key, 0).takeIf { it > 0 }

    private fun positiveLong(objectValue: JSONObject, key: String): Long? =
        objectValue.optLong(key, 0).takeIf { it > 0 }

    private fun extensionFromUrl(value: String, fallback: String): String {
        return runCatching {
            val path = Uri.parse(value).lastPathSegment.orEmpty()
            path.substringAfterLast('.', "").lowercase().takeIf { it.length in 2..5 }
        }.getOrNull() ?: fallback
    }

    private fun uniqueFile(directory: File, name: String): File {
        val safeName = FilenameSanitizer.filename(name)
        val direct = File(directory, safeName)
        if (!direct.exists()) return direct
        var index = 2
        while (true) {
            val candidate = File(directory, FilenameSanitizer.collisionName(safeName, index))
            if (!candidate.exists()) return candidate
            index += 1
        }
    }

    private fun humanBytes(value: Long): String {
        var size = value.toDouble()
        val units = listOf("B", "KB", "MB", "GB", "TB")
        for (unit in units) {
            if (size < 1024 || unit == units.last()) {
                return if (unit == "B") "${size.toLong()} B" else String.format(Locale.ROOT, "%.1f %s", size, unit)
            }
            size /= 1024
        }
        return "$value B"
    }

    private fun mimeType(name: String): String = when (name.substringAfterLast('.', "").lowercase()) {
        "mp4", "m4v" -> "video/mp4"
        "webm" -> "video/webm"
        "mov" -> "video/quicktime"
        "mkv" -> "video/x-matroska"
        "mp3" -> "audio/mpeg"
        "m4a" -> "audio/mp4"
        "flac" -> "audio/flac"
        "wav" -> "audio/wav"
        "ogg", "opus" -> "audio/ogg"
        "png" -> "image/png"
        "jpg", "jpeg" -> "image/jpeg"
        "webp" -> "image/webp"
        "gif" -> "image/gif"
        "heic", "heif" -> "image/heic"
        "avif" -> "image/avif"
        else -> "application/octet-stream"
    }

    private fun kindLabel(kind: String): String = when (kind) {
        "audio" -> "音频"
        "image" -> "图片"
        else -> "视频"
    }

    private fun friendlyMessage(error: Throwable): String =
        AndroidErrorFormatter.format(error)

    @Suppress("unused")
    private fun legacyFriendlyMessage(error: Throwable): String {
        if (
            error is DownloadCancelledException ||
            generateSequence(error) { it.cause }.any {
                it.javaClass.simpleName.contains("CanceledException", ignoreCase = true)
            }
        ) {
            return "下载已取消"
        }
        val raw = generateSequence(error) { it.cause }
            .mapNotNull { it.message?.trim() }
            .firstOrNull { it.isNotEmpty() }
            ?: "本地解析失败"
        val useful = raw.lineSequence()
            .map { it.trim() }
            .filter { it.isNotEmpty() && !it.startsWith("WARNING:") }
            .toList()
            .takeLast(4)
            .joinToString(" ")
            .replace(Regex("ERROR:\\s*"), "")
        val lower = useful.lowercase()
        if (
            "fresh cookies" in lower ||
            "cookies (not necessarily logged in) are needed" in lower ||
            "cookies are needed" in lower ||
            "cookies are required" in lower ||
            "sign in to confirm you're not a bot" in lower ||
            "sign in to confirm you’re not a bot" in lower ||
            "use --cookies-from-browser or --cookies" in lower
        ) {
            return "该作品需要抖音登录，请在 langbai解析内登录后重试"
        }
        if ("ip address is blocked" in lower) {
            return "当前网络出口被该平台限制，请切换网络后重试"
        }
        if ("impersonate targets are available" in lower) {
            return "该平台需要浏览器模拟组件，当前手机本地解析器暂不支持"
        }
        if ("phantomjs not found" in lower) {
            return "斗鱼当前解析接口需要额外浏览器组件，手机本地解析暂不支持"
        }
        return useful.take(500).ifEmpty { "本地解析失败，请更新解析器后重试" }
    }

    private data class LocalMedia(
        val sourceUrl: String,
        val title: String,
        val options: Map<String, LocalOption>,
        val bilibiliCookie: String? = null,
        val douyinCookie: String? = null,
        val netscapeCookies: String? = null,
    )

    private data class CachedResolution(
        val mediaId: String,
        val createdAt: Long,
        val payload: Map<String, Any?>,
    )

    private data class LocalOption(
        val kind: String,
        val extension: String,
        val selector: String? = null,
        val audioQuality: String? = null,
        val directUrl: String? = null,
        val fallbackUrl: String? = null,
        val headers: Map<String, String> = emptyMap(),
    )

    private data class PendingStoragePermission(
        val result: MethodChannel.Result,
        val action: () -> Unit,
    )

    private data class ProgressState(
        var progress: Double = -1.0,
        var timestamp: Long = 0,
        var startedAt: Long = 0,
        var lastBytes: Long = 0,
        var lastBytesAt: Long = 0,
    )

    private data class DownloadMetrics(
        val downloadedBytes: Long?,
        val totalBytes: Long?,
        val speedBytesPerSecond: Double?,
    )

    private class DownloadCancelledException : RuntimeException("下载已取消")

    private data class AudioPreset(
        val id: String,
        val label: String,
        val extension: String,
        val quality: String,
    )

    private data class PublishedFile(val name: String, val location: String)

    companion object {
        private const val ENGINE_PREFERENCES = "langbai.parser.engine"
        private const val ENGINE_LAST_REFRESH_ATTEMPT = "last_refresh_attempt"
        private const val ENGINE_REFRESH_INTERVAL_MS = 24L * 60 * 60 * 1000
        private const val STORAGE_PERMISSION_REQUEST = 1708
        private const val DIRECTORY_PICKER_REQUEST = 1709
        private const val INSTALL_PERMISSION_REQUEST = 1710
        private const val STATE_PENDING_APK = "langbai.pending_install_apk"
        private const val STATE_PENDING_INSTALL_PROCESS = "langbai.pending_install_process"
        private const val MAX_HTML_BYTES = 8 * 1024 * 1024
        private const val MAX_DOWNLOAD_BYTES = 8L * 1024 * 1024 * 1024
        private const val RESOLVE_CACHE_TTL_MS = 5L * 60 * 1000
        private const val PUBLIC_DESKTOP_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
        private const val DOUYIN_MOBILE_USER_AGENT =
            "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36"
        private const val KUAISHOU_MOBILE_USER_AGENT =
            "Mozilla/5.0 (Linux; Android 13; Pixel 7 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
        private val KUAISHOU_HOSTS = setOf("kuaishou.com", "chenzhongtech.com", "gifshow.com")
        private val NETSCAPE_COMPANION_GROUPS = listOf(
            setOf("youtube.com", "youtu.be", "google.com"),
            setOf("bilibili.com", "b23.tv"),
            setOf("douyin.com", "iesdouyin.com"),
            setOf("xiaohongshu.com", "xhslink.com"),
            setOf("kuaishou.com", "chenzhongtech.com", "gifshow.com"),
            setOf("x.com", "twitter.com"),
            setOf("weibo.com", "weibo.cn"),
            setOf("tiktok.com"),
            setOf("instagram.com"),
            setOf("facebook.com", "fb.watch"),
            setOf("vimeo.com"),
            setOf("reddit.com", "redd.it"),
        )
        private val IMAGE_EXTENSIONS = setOf("jpg", "jpeg", "png", "webp", "avif", "gif")
        private val AUDIO_EXTENSIONS = setOf("mp3", "m4a", "aac", "ogg", "opus", "wav", "flac")
        private val BILIBILI_COOKIE_NAMES = setOf(
            "SESSDATA",
            "bili_jct",
            "DedeUserID",
            "DedeUserID__ckMd5",
            "sid",
            "bili_ticket",
            "bili_ticket_expires",
        )
        private val DOUYIN_AUTH_COOKIE_NAMES = setOf(
            "sessionid",
            "sessionid_ss",
            "sid_guard",
            "sid_tt",
            "uid_tt",
            "uid_tt_ss",
            "sid_ucp_v1",
            "ssid_ucp_v1",
        )
        private val SAFE_HEADER_NAMES = setOf(
            "User-Agent",
            "Referer",
            "Origin",
            "Accept",
            "Accept-Language",
            "Range",
        )
    }
}

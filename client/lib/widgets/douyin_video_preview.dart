import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';

import '../models/media_models.dart';
import 'douyin_player_native.dart'
    if (dart.library.js_interop) 'douyin_player_web.dart'
    as player;

/// Only a canonical video post identified by our resolver can be embedded.
/// Never load provider HTML, download URLs, tracking parameters or arbitrary
/// origins supplied by a remote resolver.
Uri? douyinPlayerFor(MediaInfo media) {
  if (media.platform.toLowerCase() != 'douyin' ||
      media.onlyImages ||
      media.previewImageUrls.isNotEmpty) {
    return null;
  }
  final match = RegExp(
    r'^https://www\.douyin\.com/video/([0-9]{10,20})/?$',
  ).firstMatch(media.sourceUrl);
  if (match == null || match.end != media.sourceUrl.length) return null;
  return Uri.https('open.douyin.com', '/player/video', {
    'vid': match[1]!,
    'autoplay': '0',
  });
}

class DouyinVideoPreview extends StatefulWidget {
  const DouyinVideoPreview({
    super.key,
    required this.url,
    required this.openOriginal,
  });

  final Uri url;
  final VoidCallback openOriginal;

  @override
  State<DouyinVideoPreview> createState() => _DouyinVideoPreviewState();
}

class _DouyinVideoPreviewState extends State<DouyinVideoPreview> {
  bool _visible = false;
  int _generation = 0;

  @override
  Widget build(BuildContext context) {
    final supported =
        kIsWeb ||
        const {
          TargetPlatform.android,
          TargetPlatform.iOS,
          TargetPlatform.windows,
        }.contains(defaultTargetPlatform);
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        if (_visible && supported) ...[
          AspectRatio(
            aspectRatio: 16 / 9,
            child: ColoredBox(
              color: Colors.black,
              child: player.DouyinPlayerFrame(
                key: ValueKey(_generation),
                url: widget.url,
              ),
            ),
          ),
          const SizedBox(height: 8),
          const Text('请点播放器内的播放键。如果原站限制播放或画面未载入，可以重试或打开原帖。'),
        ],
        Wrap(
          spacing: 8,
          runSpacing: 4,
          children: [
            if (supported)
              FilledButton.tonalIcon(
                onPressed: () => setState(() => _visible = !_visible),
                icon: Icon(_visible ? Icons.close : Icons.play_circle_outline),
                label: Text(_visible ? '关闭预览' : '页内预览'),
              ),
            if (_visible)
              TextButton(
                onPressed: () => setState(() => _generation++),
                child: const Text('重新加载播放器'),
              ),
            OutlinedButton.icon(
              onPressed: widget.openOriginal,
              icon: const Icon(Icons.open_in_new_rounded),
              label: const Text('打开原帖'),
            ),
          ],
        ),
      ],
    );
  }
}

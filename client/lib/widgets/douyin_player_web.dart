import 'package:flutter/widgets.dart';
import 'package:web/web.dart' as web;

class DouyinPlayerFrame extends StatelessWidget {
  const DouyinPlayerFrame({super.key, required this.url});
  final Uri url;

  @override
  Widget build(BuildContext context) => HtmlElementView.fromTagName(
    tagName: 'iframe',
    onElementCreated: (element) {
      final frame = element as web.HTMLIFrameElement;
      frame
        ..title = '抖音官方视频播放器'
        ..referrerPolicy = 'origin'
        ..allow = 'fullscreen; autoplay'
        ..allowFullscreen = true
        ..setAttribute('credentialless', '')
        ..setAttribute(
          'sandbox',
          'allow-scripts allow-same-origin allow-presentation',
        );
      frame.style
        ..border = '0'
        ..width = '100%'
        ..height = '100%';
      frame.src = url.toString();
    },
  );
}

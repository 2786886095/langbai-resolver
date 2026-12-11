import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter_inappwebview/flutter_inappwebview.dart';
import 'package:path_provider/path_provider.dart';

class DouyinPlayerFrame extends StatefulWidget {
  const DouyinPlayerFrame({super.key, required this.url});
  final Uri url;

  @override
  State<DouyinPlayerFrame> createState() => _DouyinPlayerFrameState();
}

class _DouyinPlayerFrameState extends State<DouyinPlayerFrame> {
  static Future<WebViewEnvironment?>? _windowsProfile;
  static Future<WebViewEnvironment?> _prepareWindows() async {
    try {
      if (await WebViewEnvironment.getAvailableVersion() == null) {
        throw StateError('未安装 WebView2');
      }
      final support = await getApplicationSupportDirectory();
      return await WebViewEnvironment.create(
        settings: WebViewEnvironmentSettings(
          userDataFolder: '${support.path}\\douyin-public-player',
        ),
      );
    } catch (_) {
      _windowsProfile = null; // Allow retry if WebView2 was installed since.
      rethrow;
    }
  }

  late final Future<WebViewEnvironment?> _environment =
      defaultTargetPlatform == TargetPlatform.windows
      ? (_windowsProfile ??= _prepareWindows())
      : Future.value();
  bool _failed = false;

  @override
  Widget build(BuildContext context) {
    // Same embedding context as Web. Navigation, permissions, pop-ups and
    // downloads are not delegated to the host app. No session headers or JS
    // handlers are installed. Keep the Android frame third-party: enabling
    // plugin "incognito" there would erase cookies of the login WebView.
    final src = const HtmlEscape().convert(widget.url.toString());
    final html = '''<!doctype html><html><head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; frame-src https://open.douyin.com; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<style>html,body,iframe{width:100%;height:100%;margin:0;border:0;background:black;display:block}</style>
</head><body><iframe title="抖音官方视频播放器" sandbox="allow-scripts allow-same-origin allow-presentation" allow="fullscreen; autoplay" allowfullscreen referrerpolicy="origin" src="$src"></iframe></body></html>''';
    return FutureBuilder<WebViewEnvironment?>(
      future: _environment,
      builder: (context, snapshot) {
        if (_failed || snapshot.hasError) {
          return const Center(
            child: Text('未能载入官方播放器', style: TextStyle(color: Colors.white)),
          );
        }
        if (snapshot.connectionState != ConnectionState.done) {
          return const Center(child: CircularProgressIndicator());
        }
        return InAppWebView(
          webViewEnvironment: snapshot.data,
          initialData: InAppWebViewInitialData(
            data: html,
            baseUrl: WebUri('https://preview.invalid/'),
          ),
          initialSettings: InAppWebViewSettings(
            incognito: defaultTargetPlatform != TargetPlatform.android,
            javaScriptEnabled: true,
            thirdPartyCookiesEnabled: false,
            sharedCookiesEnabled: false,
            allowFileAccess: false,
            allowContentAccess: false,
            allowsInlineMediaPlayback: true,
            mediaPlaybackRequiresUserGesture: true,
            supportMultipleWindows: false,
            useShouldOverrideUrlLoading: true,
          ),
          shouldOverrideUrlLoading: (_, action) async {
            if (!action.isForMainFrame ||
                const {
                  'about:blank',
                  'https://preview.invalid/',
                }.contains(action.request.url?.toString())) {
              return NavigationActionPolicy.ALLOW;
            }
            return NavigationActionPolicy.CANCEL;
          },
          onPermissionRequest: (_, request) async =>
              PermissionResponse(action: PermissionResponseAction.DENY),
          onCreateWindow: (_, _) async => false,
          onReceivedError: (_, request, _) {
            if (mounted &&
                (request.isForMainFrame == true ||
                    request.url.uriValue == widget.url)) {
              setState(() => _failed = true);
            }
          },
          onReceivedHttpError: (_, request, _) {
            if (mounted && request.url.uriValue == widget.url) {
              setState(() => _failed = true);
            }
          },
        );
      },
    );
  }
}

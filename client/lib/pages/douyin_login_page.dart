import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_inappwebview/flutter_inappwebview.dart';

import '../services/douyin_session_service.dart';
import '../theme/langbai_theme.dart';

class DouyinLoginPage extends StatefulWidget {
  const DouyinLoginPage({super.key});

  @override
  State<DouyinLoginPage> createState() => _DouyinLoginPageState();
}

class _DouyinLoginPageState extends State<DouyinLoginPage> {
  InAppWebViewController? _controller;
  WebViewEnvironment? _environment;
  bool _preparing = true;
  bool _checking = false;
  bool _reading = false;
  bool _returnRequested = false;
  Timer? _sessionTimer;
  double _progress = 0;
  String? _error;

  @override
  void initState() {
    super.initState();
    _prepare();
  }

  Future<void> _prepare() async {
    setState(() {
      _preparing = true;
      _error = null;
    });
    try {
      final environment = await DouyinSessionService.instance.prepareWebView();
      if (!mounted) return;
      setState(() {
        _environment = environment;
        _preparing = false;
      });
    } on Object catch (error) {
      if (!mounted) return;
      setState(() {
        _preparing = false;
        _error = error.toString().replaceFirst('Bad state: ', '');
      });
    }
  }

  @override
  void dispose() {
    _sessionTimer?.cancel();
    super.dispose();
  }

  Future<void> _finishLogin({
    bool manual = true,
    bool returning = false,
  }) async {
    final controller = _controller;
    if (!mounted || ModalRoute.of(context)?.isCurrent != true) return;
    if (returning) {
      _returnRequested = true;
      _sessionTimer?.cancel();
    }
    // A Back gesture and the poll timer may race. The in-flight capture owns
    // the pop and must finish persisting the session before notifying ParserPage.
    if (_reading) return;
    if (controller == null) {
      if (_returnRequested) Navigator.pop(context, false);
      return;
    }
    _reading = true;
    if (manual) {
      setState(() {
        _checking = true;
        _error = null;
      });
    }
    try {
      var captured = await DouyinSessionService.instance.capture(controller);
      if (!mounted || ModalRoute.of(context)?.isCurrent != true) return;
      if (!captured && _returnRequested && !returning) {
        // The in-flight poll may have snapshotted the anonymous jar just
        // before QR confirmation. Re-read once after the Back request.
        captured = await DouyinSessionService.instance.capture(controller);
        if (!mounted || ModalRoute.of(context)?.isCurrent != true) return;
      }
      if (captured || _returnRequested) {
        _sessionTimer?.cancel();
        Navigator.pop(context, captured);
      } else if (manual) {
        setState(() => _error = '尚未收到此应用内官方页面的会话。请确认已在此页完成登录，并稍等片刻。');
      }
    } on Object {
      if (!mounted || ModalRoute.of(context)?.isCurrent != true) return;
      if (_returnRequested) {
        Navigator.pop(context, false);
      } else if (manual) {
        setState(() => _error = '无法读取或保存本机会话，请检查应用存储后重试。');
      }
    } finally {
      _reading = false;
      if (mounted && manual) setState(() => _checking = false);
    }
  }

  bool _isAllowedNavigation(WebUri? url) {
    if (url == null) return true;
    if (url.scheme.toLowerCase() != 'https' || url.userInfo.isNotEmpty) {
      return false;
    }
    final host = url.host.toLowerCase();
    return host == 'douyin.com' ||
        host.endsWith('.douyin.com') ||
        host == 'iesdouyin.com' ||
        host.endsWith('.iesdouyin.com');
  }

  @override
  Widget build(BuildContext context) {
    return PopScope<bool>(
      canPop: false,
      onPopInvokedWithResult: (didPop, _) {
        if (!didPop) unawaited(_finishLogin(manual: false, returning: true));
      },
      child: _loginScreen(context),
    );
  }

  Widget _loginScreen(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('抖音登录'),
        actions: [
          TextButton(
            onPressed: _checking || _controller == null
                ? null
                : () => _finishLogin(),
            child: _checking
                ? const SizedBox.square(
                    dimension: 18,
                    child: CircularProgressIndicator(strokeWidth: 2),
                  )
                : const Text('登录完成'),
          ),
          const SizedBox(width: 8),
        ],
      ),
      body: Column(
        children: [
          Container(
            width: double.infinity,
            padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
            color: context.palette.navigationSelected,
            child: const Text(
              '请在下方抖音官方页面登录。首次登录成功后会自动返回；若未返回可点“登录完成”。系统浏览器或抖音 App 的登录不会同步。',
            ),
          ),
          if (_progress > 0 && _progress < 1)
            LinearProgressIndicator(value: _progress),
          if (_error != null)
            Container(
              width: double.infinity,
              padding: const EdgeInsets.all(12),
              color: Theme.of(context).colorScheme.errorContainer,
              child: Text(
                _error!,
                style: TextStyle(
                  color: Theme.of(context).colorScheme.onErrorContainer,
                ),
              ),
            ),
          Expanded(
            child: _preparing
                ? const Center(child: CircularProgressIndicator())
                : _error != null && _controller == null
                ? Center(
                    child: FilledButton.icon(
                      onPressed: _prepare,
                      icon: const Icon(Icons.refresh_rounded),
                      label: const Text('重试'),
                    ),
                  )
                : InAppWebView(
                    webViewEnvironment: _environment,
                    initialUrlRequest: URLRequest(
                      url: WebUri('https://www.douyin.com/'),
                    ),
                    initialSettings: InAppWebViewSettings(
                      javaScriptEnabled: true,
                      thirdPartyCookiesEnabled: true,
                      useShouldOverrideUrlLoading: true,
                      mediaPlaybackRequiresUserGesture: true,
                      supportMultipleWindows: false,
                    ),
                    onWebViewCreated: (controller) {
                      if (mounted) setState(() => _controller = controller);
                    },
                    onLoadStop: (_, url) {
                      // A QR confirmation can finish without another page navigation.
                      // Do not immediately close a deliberate session refresh.
                      if (!mounted ||
                          !_isAllowedNavigation(url) ||
                          url == null ||
                          DouyinSessionService.instance.isLoggedIn) {
                        return;
                      }
                      _sessionTimer ??= Timer.periodic(
                        const Duration(seconds: 2),
                        (_) => _finishLogin(manual: false),
                      );
                    },
                    onProgressChanged: (_, progress) {
                      if (mounted) setState(() => _progress = progress / 100);
                    },
                    shouldOverrideUrlLoading: (_, action) async =>
                        _isAllowedNavigation(action.request.url)
                        ? NavigationActionPolicy.ALLOW
                        : NavigationActionPolicy.CANCEL,
                    onCreateWindow: (controller, action) async {
                      final url = action.request.url;
                      if (_isAllowedNavigation(url)) {
                        await controller.loadUrl(urlRequest: action.request);
                      }
                      return false;
                    },
                  ),
          ),
        ],
      ),
    );
  }
}

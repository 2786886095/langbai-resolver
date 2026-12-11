import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_inappwebview/flutter_inappwebview.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:media_harbor/pages/douyin_login_page.dart';
import 'package:media_harbor/pages/parser_page.dart';
import 'package:media_harbor/services/douyin_session_service.dart';
import 'package:media_harbor/theme/langbai_theme.dart';
import 'package:shared_preferences/shared_preferences.dart';

// Mock only the external WebView/cookie jar and OS services. The route,
// capture(), persistence, parser card and first resolve call are the app's own.
class _Browser extends InAppWebViewPlatform {
  final cookies = _Jar();
  @override
  PlatformCookieManager createPlatformCookieManager(
    PlatformCookieManagerCreationParams params,
  ) => cookies;

  @override
  PlatformInAppWebViewWidget createPlatformInAppWebViewWidget(
    PlatformInAppWebViewWidgetCreationParams params,
  ) => _View(params);
}

class _Jar extends PlatformCookieManager {
  _Jar() : super.implementation(const PlatformCookieManagerCreationParams());
  String? session;
  Completer<void>? readGate;
  int reads = 0;

  @override
  Future<List<Cookie>> getCookies({
    required WebUri url,
    PlatformInAppWebViewController? iosBelow11WebViewController,
    PlatformInAppWebViewController? webViewController,
  }) async {
    if (url.host != 'www.douyin.com' || url.scheme != 'https') {
      throw StateError('wrong origin');
    }
    reads++;
    final snapshot = session;
    if (readGate != null) await readGate!.future;
    return [
      Cookie(name: 'ttwid', value: 'anonymous-test'),
      if (snapshot != null) Cookie(name: 'sessionid', value: snapshot),
    ];
  }

  @override
  Future<bool> deleteCookies({
    required WebUri url,
    String path = '/',
    String? domain,
    PlatformInAppWebViewController? iosBelow11WebViewController,
    PlatformInAppWebViewController? webViewController,
  }) async {
    session = null;
    return true;
  }
}

class _Controller extends PlatformInAppWebViewController {
  _Controller()
    : super.implementation(
        const PlatformInAppWebViewControllerCreationParams(id: 1),
      );
}

class _View extends PlatformInAppWebViewWidget {
  _View(super.params) : super.implementation();
  @override
  Widget build(BuildContext context) => const SizedBox.expand();
  @override
  T controllerFromPlatform<T>(PlatformInAppWebViewController controller) =>
      InAppWebViewController.fromPlatform(platform: controller) as T;
  @override
  void dispose() {}
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  final mobile = TargetPlatformVariant(<TargetPlatform>{
    TargetPlatform.android,
    TargetPlatform.iOS,
  });
  final browser = _Browser();
  const storage = FlutterSecureStorage();
  const key = 'douyin_login_cookie_v1';
  const channel = MethodChannel('com.langbai.resolver/local_media');
  final requests = <String?>[];
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;

  setUp(() async {
    InAppWebViewPlatform.instance = browser;
    FlutterSecureStorage.setMockInitialValues({});
    SharedPreferences.setMockInitialValues({});
    browser.cookies.session = null;
    browser.cookies.readGate = null;
    browser.cookies.reads = 0;
    await DouyinSessionService.instance.restore();
    requests.clear();
    messenger.setMockMethodCallHandler(channel, (call) async {
      if (call.method == 'resolve') {
        requests.add(call.arguments['douyin_cookie'] as String?);
        return <String, dynamic>{
          'media_id': 'fixture',
          'source_url': 'https://www.douyin.com/video/7718009486174625201',
          'platform': 'Douyin',
          'title': '已识别作品',
          'options': <Object?>[],
        };
      }
      return null;
    });
  });
  tearDown(() {
    messenger.setMockMethodCallHandler(channel, null);
  });

  Future<void> mount(WidgetTester t) async {
    await t.pumpWidget(
      MaterialApp(
        theme: LangbaiTheme.light(),
        home: const Scaffold(body: ParserPage()),
      ),
    );
    await t.pumpAndSettle();
  }

  Future<void> tap(WidgetTester t, String label) async {
    final item = find.text(label);
    await t.ensureVisible(item);
    await t.tap(item);
    await t.pumpAndSettle();
  }

  Future<void> openLogin(WidgetTester t, [String label = '登录抖音']) async {
    await tap(t, label);
    expect(find.byType(DouyinLoginPage), findsOneWidget);
    final params = t
        .widget<InAppWebView>(find.byType(InAppWebView))
        .platform
        .params;
    final controller = InAppWebViewController.fromPlatform(
      platform: _Controller(),
    );
    params.onWebViewCreated!.call(controller);
    params.onLoadStop!.call(controller, WebUri('https://www.douyin.com/'));
    await t.pump();
  }

  testWidgets(
    'first capture, login route pop, immediate resolve, refresh, remount and logout',
    (t) async {
      await mount(t);
      await openLogin(t);
      await t.pump(const Duration(seconds: 2));
      expect(
        find.byType(DouyinLoginPage),
        findsOneWidget,
      ); // anonymous jar stays on the login page
      expect(await storage.read(key: key), isNull);
      browser.cookies.session = 'first-fixture';
      await t.pump(const Duration(seconds: 2));
      await t.pumpAndSettle();
      expect(find.byType(DouyinLoginPage), findsNothing);
      expect(find.text('本机已保存抖音会话'), findsOneWidget);
      final saved = await storage.read(key: key);
      expect(saved, contains('sessionid=first-fixture'));
      await t.enterText(
        find.byType(TextField).first,
        'https://v.douyin.com/D-xd6x83oqY/',
      );
      await tap(t, '开始解析');
      expect(requests, [saved]);
      expect(find.text('本机已保存抖音会话'), findsOneWidget);
      await openLogin(t, '刷新会话');
      await t.pump(const Duration(seconds: 3));
      expect(
        find.byType(DouyinLoginPage),
        findsOneWidget,
      ); // old cookie must not auto-dismiss refresh
      browser.cookies.session = 'updated-fixture';
      await tap(t, '登录完成');
      expect(find.byType(DouyinLoginPage), findsNothing);
      expect(
        await storage.read(key: key),
        contains('sessionid=updated-fixture'),
      );
      await t.pumpWidget(const SizedBox());
      await t.pumpAndSettle();
      await mount(t);
      expect(find.text('本机已保存抖音会话'), findsOneWidget);
      await tap(t, '退出');
      expect(await storage.read(key: key), isNull);
      expect(browser.cookies.session, isNull);
      expect(find.text('登录抖音'), findsOneWidget);
    },
    variant: mobile,
  );

  testWidgets(
    'system back immediately after provider sign-in reconciles before first poll',
    (t) async {
      await mount(t);
      await openLogin(t);
      expect(browser.cookies.reads, 0);
      browser.cookies.session = 'just-signed-in';
      await t.binding.handlePopRoute();
      await t.pumpAndSettle();
      expect(find.byType(DouyinLoginPage), findsNothing);
      expect(find.text('本机已保存抖音会话'), findsOneWidget);
      expect(
        await storage.read(key: key),
        contains('sessionid=just-signed-in'),
      );
    },
    variant: mobile,
  );

  testWidgets(
    'back during in-flight capture shares one read and returns once',
    (t) async {
      await mount(t);
      await openLogin(t);
      browser.cookies.session = 'finishing';
      final gate = Completer<void>();
      browser.cookies.readGate = gate;
      await t.pump(const Duration(seconds: 2));
      expect(browser.cookies.reads, 1);
      await t.binding.handlePopRoute();
      await t.pump();
      gate.complete();
      await t.pumpAndSettle();
      expect(browser.cookies.reads, 1);
      expect(find.byType(DouyinLoginPage), findsNothing);
      expect(find.text('本机已保存抖音会话'), findsOneWidget);
    },
    variant: mobile,
  );

  testWidgets(
    'back after an anonymous snapshot rechecks a newly signed-in jar once',
    (t) async {
      await mount(t);
      await openLogin(t);
      final gate = Completer<void>();
      browser.cookies.readGate = gate;
      await t.pump(const Duration(seconds: 2));
      expect(browser.cookies.reads, 1);
      browser.cookies.session = 'signed-after-snapshot';
      await t.binding.handlePopRoute();
      await t.pump();
      gate.complete();
      await t.pumpAndSettle();
      expect(browser.cookies.reads, 2);
      expect(find.byType(DouyinLoginPage), findsNothing);
      expect(find.text('本机已保存抖音会话'), findsOneWidget);
      expect(
        await storage.read(key: key),
        contains('sessionid=signed-after-snapshot'),
      );
    },
    variant: mobile,
  );

  testWidgets('visible back button also saves a just-completed sign-in', (
    t,
  ) async {
    await mount(t);
    await openLogin(t);
    browser.cookies.session = 'toolbar-back';
    await t.tap(find.byType(BackButton));
    await t.pumpAndSettle();
    expect(find.byType(DouyinLoginPage), findsNothing);
    expect(find.text('本机已保存抖音会话'), findsOneWidget);
    expect(await storage.read(key: key), contains('sessionid=toolbar-back'));
  }, variant: mobile);

  testWidgets(
    'anonymous back returns to parser without promoting a guest cookie',
    (t) async {
      await mount(t);
      await openLogin(t);
      await t.binding.handlePopRoute();
      await t.pumpAndSettle();
      expect(find.byType(DouyinLoginPage), findsNothing);
      expect(find.text('登录抖音'), findsOneWidget);
      expect(await storage.read(key: key), isNull);
    },
    variant: mobile,
  );
}

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:media_harbor/pages/parser_page.dart';
import 'package:media_harbor/services/site_cookie_store.dart';
import 'package:media_harbor/theme/langbai_theme.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  test('SiteCookieStore parses Netscape cookies.txt and counts domains', () async {
    FlutterSecureStorage.setMockInitialValues({});
    await SiteCookieStore.instance.clear();
    const raw = '''
# Netscape HTTP Cookie File
.youtube.com\tTRUE\t/\tTRUE\t1900000000\tSAPISID\tyt_token
#HttpOnly_.xiaohongshu.com\tTRUE\t/\tTRUE\t1900000000\tweb_session\txhs_token
invalid line without tabs
''';
    final domains = await SiteCookieStore.instance.save(raw);
    expect(domains, 2);
    expect(SiteCookieStore.instance.hasCookies, isTrue);
    expect(SiteCookieStore.instance.cookiesTxt, contains('SAPISID\tyt_token'));
    expect(SiteCookieStore.instance.cookiesTxt, contains('#HttpOnly_.xiaohongshu.com'));
    await SiteCookieStore.instance.clear();
    expect(SiteCookieStore.instance.hasCookies, isFalse);
  });

  testWidgets('multi-image post displays batch save all button', (tester) async {
    FlutterSecureStorage.setMockInitialValues({});
    SharedPreferences.setMockInitialValues({});
    const channel = MethodChannel('com.langbai.resolver/local_media');
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(channel, (call) async {
      if (call.method == 'resolve') {
        return {
          'media_id': 'gallery-batch',
          'platform': 'Douyin',
          'source_url': 'https://www.douyin.com/note/7643104807914401929',
          'title': '三张图测试',
          'options': [
            {
              'id': 'image:1',
              'kind': 'image',
              'label': '图片 1',
              'extension': 'webp',
              'preview_url': 'https://cdn.example/1.webp',
            },
            {
              'id': 'image:2',
              'kind': 'image',
              'label': '图片 2',
              'extension': 'webp',
              'preview_url': 'https://cdn.example/2.webp',
            },
            {
              'id': 'image:3',
              'kind': 'image',
              'label': '图片 3',
              'extension': 'webp',
              'preview_url': 'https://cdn.example/3.webp',
            },
          ],
          'warnings': <String>[],
        };
      }
      return null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));

    await tester.pumpWidget(
      MaterialApp(
        theme: LangbaiTheme.light(),
        home: const Scaffold(
          body: ParserPage(
            initialUrl: 'https://www.douyin.com/note/7643104807914401929',
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('保存图片到本地'), findsOneWidget);
    expect(find.text('保存全部图片 (3 张)'), findsOneWidget);
  });
}

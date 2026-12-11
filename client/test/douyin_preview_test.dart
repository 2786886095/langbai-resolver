import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:media_harbor/models/media_models.dart';
import 'package:media_harbor/pages/parser_page.dart';
import 'package:media_harbor/theme/langbai_theme.dart';
import 'package:media_harbor/widgets/douyin_video_preview.dart';
import 'package:shared_preferences/shared_preferences.dart';

const _id = '7718009486174625201';
const _source = 'https://www.douyin.com/video/$_id';
const _player = 'https://open.douyin.com/player/video?vid=$_id&autoplay=0';

Map<String, dynamic> _metadata(String source, {String platform = 'Douyin'}) => {
  'media_id': 'identified-post',
  'source_url': source,
  'platform': platform,
  'title': '续接上次 一次抽四个高资究竟有多爽',
  'creator': '猫猫头不猫车',
  'options': [],
  'warnings': ['原站未开放保存'],
};

void main() {
  test(
    'public player is bound to the exact canonical post, never a download',
    () {
      final media = MediaInfo.fromJson(_metadata(_source));
      expect(douyinPlayerFor(media).toString(), _player);
      expect(media.options, isEmpty);
      for (final source in [
        'https://www.douyin.com/note/$_id',
        'https://v.douyin.com/short/',
        'https://www.douyin.com.evil.test/video/$_id',
        'https://www.douyin.com@evil.test/video/$_id',
        'http://www.douyin.com/video/$_id',
        '$_source?next=https://evil.test',
        '$_source#frame',
        'file:///video/$_id',
      ]) {
        expect(
          douyinPlayerFor(MediaInfo.fromJson(_metadata(source))),
          isNull,
          reason: source,
        );
      }
      expect(
        douyinPlayerFor(
          MediaInfo.fromJson(_metadata(_source, platform: 'Generic')),
        ),
        isNull,
      );
      final gallery = MediaInfo.fromJson({
        ..._metadata(_source),
        'options': [
          {'id': 'image:1', 'kind': 'image', 'label': '图片', 'extension': 'jpg'},
        ],
      });
      expect(douyinPlayerFor(gallery), isNull);
    },
  );

  testWidgets(
    'three read-only photos page in order, without video or a download button',
    (tester) async {
      const note = 'https://www.douyin.com/note/7643104807914401929';
      final urls = List.generate(3, (i) => 'https://cdn.example.test/p$i.webp');
      FlutterSecureStorage.setMockInitialValues({});
      SharedPreferences.setMockInitialValues({});
      const channel = MethodChannel('com.langbai.resolver/local_media');
      final messenger =
          TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
      messenger.setMockMethodCallHandler(
        channel,
        (call) async => call.method == 'resolve'
            ? {..._metadata(note), 'preview_image_urls': urls}
            : null,
      );
      addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
      await tester.pumpWidget(
        MaterialApp(
          theme: LangbaiTheme.light(),
          home: const Scaffold(body: ParserPage(initialUrl: note)),
        ),
      );
      await tester.pumpAndSettle();
      for (var page = 0; page < 3; page++) {
        expect(find.text('图文预览 · ${page + 1} / 3'), findsOneWidget);
        expect(find.byKey(ValueKey('read-only-gallery-$page')), findsOneWidget);
        final image = tester.widget<Image>(
          find.descendant(
            of: find.byKey(ValueKey('read-only-gallery-$page')),
            matching: find.byType(Image),
          ),
        );
        final provider =
            (image.image as ResizeImage).imageProvider as NetworkImage;
        expect(provider.url, urls[page]);
        if (page < 2) {
          await tester.ensureVisible(find.byTooltip('下一张'));
          await tester.tap(find.byTooltip('下一张'));
          await tester.pumpAndSettle();
        }
      }
      expect(find.byType(DouyinVideoPreview), findsNothing);
      expect(find.text('下载所选资源'), findsNothing);
      expect(
        tester
            .widget<IconButton>(
              find.byWidgetPredicate(
                (w) => w is IconButton && w.tooltip == '下一张',
              ),
            )
            .onPressed,
        isNull,
      );
      await tester.tap(find.byTooltip('上一张'));
      await tester.pumpAndSettle();
      expect(find.text('图文预览 · 2 / 3'), findsOneWidget);
    },
  );

  testWidgets(
    'parser result offers in-page preview but no save action for the restricted real-post shape',
    (tester) async {
      FlutterSecureStorage.setMockInitialValues({});
      SharedPreferences.setMockInitialValues({});
      const channel = MethodChannel('com.langbai.resolver/local_media');
      final messenger =
          TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
      messenger.setMockMethodCallHandler(
        channel,
        (call) async => call.method == 'resolve' ? _metadata(_source) : null,
      );
      addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
      await tester.pumpWidget(
        MaterialApp(
          theme: LangbaiTheme.light(),
          home: const Scaffold(
            body: ParserPage(initialUrl: 'https://v.douyin.com/D-xd6x83oqY/'),
          ),
        ),
      );
      await tester.pumpAndSettle();
      final preview = tester.widget<DouyinVideoPreview>(
        find.byType(DouyinVideoPreview),
      );
      expect(preview.url.toString(), _player);
      expect(find.text('页内预览'), findsOneWidget);
      expect(find.text('打开原帖'), findsOneWidget);
      expect(find.text('下载所选资源'), findsNothing);
    },
  );

  testWidgets(
    'player is opt-in, can be closed and leaves original-post action intact',
    (tester) async {
      debugDefaultTargetPlatformOverride = TargetPlatform.windows;
      var opened = false;
      try {
        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: DouyinVideoPreview(
                url: Uri.parse(_player),
                openOriginal: () => opened = true,
              ),
            ),
          ),
        );
        expect(find.text('重新加载播放器'), findsNothing);
        await tester.tap(find.text('页内预览'));
        await tester.pumpAndSettle();
        expect(find.text('重新加载播放器'), findsOneWidget);
        expect(
          find.text('未能载入官方播放器'),
          findsOneWidget,
        ); // No WebView2 plugin in a widget test.
        expect(opened, isFalse);
        await tester.tap(find.text('关闭预览'));
        await tester.pumpAndSettle();
        expect(find.text('重新加载播放器'), findsNothing);
        await tester.tap(find.text('打开原帖'));
        expect(opened, isTrue);
      } finally {
        debugDefaultTargetPlatformOverride = null;
      }
    },
  );
}

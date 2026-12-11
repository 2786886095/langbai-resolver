import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:media_harbor/pages/parser_page.dart';
import 'package:media_harbor/theme/langbai_theme.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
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
            ? {
                'media_id': 'album',
                'platform': 'Douyin',
                'source_url': note,
                'title': '只读图集',
                'options': [],
                'warnings': [],
                'preview_image_urls': urls,
              }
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
      expect(find.text('页内预览'), findsNothing);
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
}

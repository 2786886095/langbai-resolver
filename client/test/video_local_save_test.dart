import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:media_harbor/pages/parser_page.dart';
import 'package:media_harbor/theme/langbai_theme.dart';
import 'package:shared_preferences/shared_preferences.dart';

const _channel = MethodChannel('com.langbai.resolver/local_media');
const _source = 'https://www.douyin.com/video/7718009486174625201';
const _video = {
  'id': 'video:origin',
  'kind': 'video',
  'label': '原站视频',
  'extension': 'mp4',
};
const _cover = {
  'id': 'image:cover',
  'kind': 'image',
  'label': '封面',
  'extension': 'jpg',
};

void main() {
  Future<List<Map<Object?, Object?>>> resolve(
    WidgetTester tester,
    List<Object?> options,
  ) async {
    FlutterSecureStorage.setMockInitialValues({});
    SharedPreferences.setMockInitialValues({});
    final requests = <Map<Object?, Object?>>[];
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(_channel, (call) async {
      if (call.method == 'resolve') {
        return {
          'media_id': 'verified-post',
          'platform': 'Douyin',
          'source_url': _source,
          'title': '已识别的抖音视频',
          'creator': '发布者',
          'options': options,
          'warnings': <String>[],
        };
      }
      if (call.method == 'download') {
        requests.add(Map<Object?, Object?>.from(call.arguments as Map));
        return {'filename': 'authorized.mp4', 'message': '测试本地保存完成'};
      }
      return null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(_channel, null));
    await tester.pumpWidget(
      MaterialApp(
        theme: LangbaiTheme.light(),
        home: const Scaffold(body: ParserPage(initialUrl: _source)),
      ),
    );
    await tester.pumpAndSettle();
    return requests;
  }

  testWidgets(
    'an authorized video has one local-save action using its real option',
    (tester) async {
      final requests = await resolve(tester, [_video, _cover]);
      expect(find.text('页内预览'), findsNothing);
      expect(find.text('打开原帖'), findsNothing);
      final save = find.text('保存视频到本地');
      expect(save, findsOneWidget);
      expect(requests, isEmpty);
      await tester.ensureVisible(save);
      await tester.tap(save);
      await tester.pumpAndSettle();
      expect(requests.single['option_id'], _video['id']);
      expect(requests.single['media_type'], 'video');
      expect(requests.single['save_destination'], 'files');
    },
  );
  testWidgets(
    'restricted canonical video has an explicit local-save result and no action',
    (tester) async {
      final requests = await resolve(tester, []);
      expect(find.text('此视频无法保存到本地'), findsOneWidget);
      expect(find.textContaining('原始文件'), findsOneWidget);
      expect(find.text('保存视频到本地'), findsNothing);
      expect(find.text('页内预览'), findsNothing);
      expect(find.text('打开原帖'), findsNothing);
      expect(requests, isEmpty);
    },
  );
  testWidgets('a cover cannot be offered as a video', (tester) async {
    final requests = await resolve(tester, [_cover]);
    expect(find.text('此视频无法保存到本地'), findsOneWidget);
    expect(find.text('保存视频到本地'), findsNothing);
    expect(find.text('保存封面到本地'), findsOneWidget);
    expect(find.text('打开原帖'), findsNothing);
    expect(requests, isEmpty);
  });
}

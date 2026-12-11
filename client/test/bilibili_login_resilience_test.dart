import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:media_harbor/services/bilibili_auth_service.dart';

const cookieKey = 'bilibili_login_cookie_v1';
const accountKey = 'bilibili_login_account_v1';
const cookie = 'SESSDATA=fixture-only';
const storage = FlutterSecureStorage();
final auth = BilibiliAuthService.instance;

Future<T> simulated<T>(
  Future<T> Function() run,
  http.Response Function(http.Request) respond,
) => http.runWithClient(run, () => MockClient((r) async => respond(r)));

http.Response jsonResponse(Map<String, Object?> body) =>
    http.Response.bytes(utf8.encode(jsonEncode(body)), 200);

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUp(() async {
    debugDefaultTargetPlatformOverride = TargetPlatform.android;
    FlutterSecureStorage.setMockInitialValues({});
    await auth.logout();
  });
  tearDown(() {
    debugDefaultTargetPlatformOverride = null;
  });

  test(
    'a transient nav API error preserves the confirmed account and cookie',
    () async {
      FlutterSecureStorage.setMockInitialValues({
        cookieKey: cookie,
        accountKey: '{"name":"cached-user"}',
      });
      final result = await simulated(
        auth.restore,
        (_) => jsonResponse({'code': -412}),
      );
      expect(result?.name, 'cached-user');
      expect(auth.isLoggedIn, isTrue);
      expect(await storage.read(key: cookieKey), cookie);
    },
  );

  test(
    'an unconfirmed account response cannot erase an existing QR session',
    () async {
      FlutterSecureStorage.setMockInitialValues({cookieKey: cookie});
      final result = await simulated(
        auth.restore,
        (_) => jsonResponse({'code': 0}),
      );
      expect(result, isNotNull);
      expect(await storage.read(key: cookieKey), cookie);
    },
  );

  test('explicit unauthenticated nav response clears previous login', () async {
    FlutterSecureStorage.setMockInitialValues({
      cookieKey: cookie,
      accountKey: '{"name":"past"}',
    });
    final result = await simulated(
      auth.restore,
      (_) => jsonResponse({'code': -101}),
    );
    expect(result, isNull);
    expect(auth.isLoggedIn, isFalse);
    expect(await storage.read(key: cookieKey), isNull);
    expect(await storage.read(key: accountKey), isNull);
  });

  test(
    'QR confirmation survives a temporary profile outage, restores on retry',
    () async {
      const session = BilibiliQrSession(
        url: 'https://passport.bilibili.com/login',
        key: 'sample',
      );
      final result = await simulated(() => auth.poll(session), (r) {
        if (r.url.path.endsWith('/poll')) {
          return jsonResponse({
            'code': 0,
            'data': {
              'code': 0,
              'url':
                  'https://passport.bilibili.com/login?SESSDATA=fixture-only',
            },
          });
        }
        throw http.ClientException('offline');
      });
      expect(result.state, BilibiliQrState.confirmed);
      expect(auth.account, isNotNull);
      expect(await storage.read(key: cookieKey), cookie);
      final recovered = await simulated(auth.refreshAccount, (r) {
        expect(r.headers['cookie'], cookie);
        return jsonResponse({
          'code': 0,
          'data': {'isLogin': true, 'uname': 'recovered'},
        });
      });
      expect(recovered.name, 'recovered');
    },
  );
}

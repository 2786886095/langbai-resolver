import 'package:flutter/foundation.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';

const _siteCookiesKey = 'site_netscape_cookies_txt_v1';
const _maxCookiesChars = 200000;

/// Optional user-imported Netscape cookies.txt stored encrypted on this device.
/// Never reads browser profiles; sent only to local/loopback resolvers.
class SiteCookieStore {
  SiteCookieStore._();

  static final instance = SiteCookieStore._();
  static const _storage = FlutterSecureStorage();

  static bool get isSupported =>
      !kIsWeb &&
      (defaultTargetPlatform == TargetPlatform.windows ||
          defaultTargetPlatform == TargetPlatform.android ||
          defaultTargetPlatform == TargetPlatform.iOS ||
          defaultTargetPlatform == TargetPlatform.macOS ||
          defaultTargetPlatform == TargetPlatform.linux);

  String? _cookiesTxt;
  int _domainCount = 0;

  String? get cookiesTxt => _cookiesTxt;
  bool get hasCookies => _cookiesTxt != null && _cookiesTxt!.isNotEmpty;
  int get domainCount => _domainCount;

  static ({String content, int domains})? parseNetscape(String raw) {
    final kept = <String>['# Netscape HTTP Cookie File'];
    final domains = <String>{};
    var total = kept.first.length;
    for (final rawLine in raw.split(RegExp(r'\r?\n'))) {
      var line = rawLine.trim();
      if (line.isEmpty) continue;
      var httpOnly = false;
      if (line.startsWith('#HttpOnly_')) {
        httpOnly = true;
        line = line.substring('#HttpOnly_'.length);
      } else if (line.startsWith('#')) {
        continue;
      }
      final fields = line.split('\t');
      if (fields.length != 7) continue;
      final domain = fields[0].trim().toLowerCase();
      final name = fields[5].trim();
      final value = fields[6].trim();
      if (domain.isEmpty || name.isEmpty || value.isEmpty) continue;
      final formatted = '${httpOnly ? '#HttpOnly_' : ''}${fields.join('\t')}';
      if (total + formatted.length + 1 > _maxCookiesChars) break;
      kept.add(formatted);
      total += formatted.length + 1;
      domains.add(domain.replaceFirst(RegExp(r'^\.+'), ''));
    }
    if (kept.length <= 1) return null;
    return (content: '${kept.join('\n')}\n', domains: domains.length);
  }

  Future<bool> restore() async {
    if (!isSupported) return false;
    final stored = await _storage.read(key: _siteCookiesKey);
    if (stored == null || stored.trim().isEmpty) {
      _cookiesTxt = null;
      _domainCount = 0;
      return false;
    }
    final parsed = parseNetscape(stored);
    if (parsed == null) {
      _cookiesTxt = null;
      _domainCount = 0;
      return false;
    }
    _cookiesTxt = parsed.content;
    _domainCount = parsed.domains;
    return true;
  }

  Future<int> save(String raw) async {
    final parsed = parseNetscape(raw);
    if (parsed == null) {
      throw const FormatException(
        '未识别到有效的 Netscape cookies.txt 条目（每行应包含 7 列 Tab 分隔字段）',
      );
    }
    if (isSupported) {
      await _storage.write(key: _siteCookiesKey, value: parsed.content);
    }
    _cookiesTxt = parsed.content;
    _domainCount = parsed.domains;
    return parsed.domains;
  }

  Future<void> clear() async {
    _cookiesTxt = null;
    _domainCount = 0;
    if (isSupported) {
      await _storage.delete(key: _siteCookiesKey);
    }
  }
}

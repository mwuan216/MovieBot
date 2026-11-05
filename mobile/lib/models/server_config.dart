import 'package:shared_preferences/shared_preferences.dart';

class ServerConfig {
  String serverUrl;

  ServerConfig({
    required this.serverUrl,
  });

  static const String _defaultUrl = 'http://10.0.2.2:8088';

  static Future<ServerConfig> load() async {
    final prefs = await SharedPreferences.getInstance();
    final url = prefs.getString('moviebot_server_url') ?? _defaultUrl;
    return ServerConfig(serverUrl: url);
  }

  Future<void> save() async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString('moviebot_server_url', serverUrl);
  }
}

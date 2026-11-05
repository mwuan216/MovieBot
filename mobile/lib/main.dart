import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'models/server_config.dart';
import 'screens/movie_catalogue_screen.dart';
import 'theme/glass_theme.dart';

void main() async {
  WidgetsFlutterBinding.ensureInitialized();

  // Đặt thanh trạng thái hệ thống trong suốt chuẩn Material 3
  SystemChrome.setSystemUIOverlayStyle(
    const SystemUiOverlayStyle(
      statusBarColor: Colors.transparent,
      statusBarIconBrightness: Brightness.light,
      systemNavigationBarColor: Colors.transparent,
      systemNavigationBarIconBrightness: Brightness.light,
    ),
  );

  // Load cấu hình kết nối tới MovieBot Server
  final config = await ServerConfig.load();

  runApp(MovieBotApp(config: config));
}

class MovieBotApp extends StatelessWidget {
  final ServerConfig config;

  const MovieBotApp({super.key, required this.config});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'MovieBot Cinema',
      debugShowCheckedModeBanner: false,
      theme: GlassTheme.getDarkTheme(),
      themeMode: ThemeMode.dark,
      home: MovieCatalogueScreen(config: config),
    );
  }
}

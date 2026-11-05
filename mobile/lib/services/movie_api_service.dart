import 'dart:convert';
import 'package:http/http.dart' as http;
import '../models/server_config.dart';
import '../models/movie_item.dart';

class MovieApiService {
  final ServerConfig config;

  MovieApiService(this.config);

  String get _baseUrl => config.serverUrl.replaceAll(RegExp(r'/+$'), '');

  Future<bool> testConnection() async {
    try {
      final uri = Uri.parse('$_baseUrl/api/stats');
      final res = await http.get(uri).timeout(const Duration(seconds: 6));
      return res.statusCode == 200;
    } catch (_) {
      return false;
    }
  }

  Future<Map<String, dynamic>> getStats() async {
    try {
      final uri = Uri.parse('$_baseUrl/api/stats');
      final res = await http.get(uri).timeout(const Duration(seconds: 8));
      if (res.statusCode == 200) {
        return jsonDecode(res.body) as Map<String, dynamic>;
      }
      return {};
    } catch (_) {
      return {};
    }
  }

  Future<Map<String, dynamic>> fetchMovies({
    int page = 1,
    int limit = 30,
    String? search,
    String sortBy = 'upload_desc',
    String? tag,
  }) async {
    final queryParams = <String, String>{
      'page': page.toString(),
      'limit': limit.toString(),
      'sort_by': sortBy,
    };
    if (search != null && search.trim().isNotEmpty) {
      queryParams['search'] = search.trim();
    }
    if (tag != null && tag.trim().isNotEmpty && tag != 'all') {
      queryParams['tag'] = tag.trim();
    }

    final uri = Uri.parse('$_baseUrl/api/movies').replace(queryParameters: queryParams);
    final res = await http.get(uri).timeout(const Duration(seconds: 15));

    if (res.statusCode == 200) {
      final data = jsonDecode(res.body) as Map<String, dynamic>;
      final rawItems = (data['items'] as List<dynamic>? ?? []);
      final movies = rawItems.map((json) => MovieItem.fromJson(json as Map<String, dynamic>)).toList();
      return {
        'page': data['page'] ?? page,
        'total': data['total'] ?? movies.length,
        'pages': data['pages'] ?? 1,
        'items': movies,
      };
    }
    throw Exception('Lỗi nạp phim từ máy chủ MovieBot: ${res.statusCode}');
  }

  Future<bool> triggerSync() async {
    try {
      final uri = Uri.parse('$_baseUrl/api/movies/sync');
      final res = await http.post(uri).timeout(const Duration(seconds: 10));
      return res.statusCode == 200;
    } catch (_) {
      return false;
    }
  }
}

class MovieItem {
  final int id;
  final int messageId;
  final String chatId;
  final String title;
  final String fileName;
  final String caption;
  final int fileSize;
  final int duration;
  final int width;
  final int height;
  final List<String> tags;
  final bool hasThumb;
  final DateTime? createdAt;

  MovieItem({
    required this.id,
    required this.messageId,
    required this.chatId,
    required this.title,
    required this.fileName,
    required this.caption,
    required this.fileSize,
    required this.duration,
    required this.width,
    required this.height,
    required this.tags,
    required this.hasThumb,
    this.createdAt,
  });

  factory MovieItem.fromJson(Map<String, dynamic> json) {
    DateTime? parseDate(dynamic val) {
      if (val == null) return null;
      try {
        return DateTime.parse(val.toString().replaceAll(' ', 'T'));
      } catch (_) {
        return null;
      }
    }

    final rawTitle = json['title'] as String? ?? json['file_name'] as String? ?? 'Movie';
    final rawTags = json['tags'];
    List<String> tagsList = [];
    if (rawTags is List) {
      tagsList = rawTags.map((e) => e.toString()).toList();
    } else if (rawTags is String && rawTags.isNotEmpty) {
      tagsList = rawTags.split(',').map((e) => e.trim()).where((e) => e.isNotEmpty).toList();
    }

    return MovieItem(
      id: (json['id'] as num?)?.toInt() ?? (json['message_id'] as num).toInt(),
      messageId: (json['message_id'] as num?)?.toInt() ?? (json['id'] as num).toInt(),
      chatId: json['chat_id']?.toString() ?? '',
      title: rawTitle,
      fileName: json['file_name'] as String? ?? 'movie.mp4',
      caption: json['caption'] as String? ?? '',
      fileSize: (json['file_size'] as num?)?.toInt() ?? 0,
      duration: (json['duration'] as num?)?.toInt() ?? 0,
      width: (json['width'] as num?)?.toInt() ?? 0,
      height: (json['height'] as num?)?.toInt() ?? 0,
      tags: tagsList,
      hasThumb: json['has_thumb'] == true || json['has_thumb'] == 1,
      createdAt: parseDate(json['created_at']),
    );
  }

  String get cleanTitle {
    var clean = title;
    clean = clean.replaceAll(RegExp(r'\.(mp4|mkv|mov|avi|webm|m4v|3gp)$', caseSensitive: false), '');
    clean = clean.replaceAll('_', ' ');
    return clean.trim();
  }

  String get formattedFileSize {
    if (fileSize <= 0) return '0 B';
    const suffixes = ['B', 'KB', 'MB', 'GB', 'TB'];
    double b = fileSize.toDouble();
    int i = 0;
    while (b >= 1024 && i < suffixes.length - 1) {
      b /= 1024;
      i++;
    }
    return '${b.toStringAsFixed(b >= 100 || i == 0 ? 0 : 1)} ${suffixes[i]}';
  }

  String get formattedDuration {
    if (duration <= 0) return '';
    final d = Duration(seconds: duration);
    final hours = d.inHours;
    final minutes = d.inMinutes.remainder(60);
    final seconds = d.inSeconds.remainder(60);

    final minStr = minutes.toString().padLeft(2, '0');
    final secStr = seconds.toString().padLeft(2, '0');

    if (hours > 0) {
      final hrStr = hours.toString().padLeft(2, '0');
      return '$hrStr:$minStr:$secStr';
    }
    return '$minStr:$secStr';
  }

  String getStreamUrl(String baseUrl) {
    final cleanUrl = baseUrl.replaceAll(RegExp(r'/+$'), '');
    return '$cleanUrl/api/movies/$messageId/stream';
  }

  String getThumbnailUrl(String baseUrl) {
    final cleanUrl = baseUrl.replaceAll(RegExp(r'/+$'), '');
    return '$cleanUrl/api/movies/$messageId/thumbnail';
  }
}

import 'package:flutter/material.dart';
import '../models/server_config.dart';
import '../services/movie_api_service.dart';
import '../theme/glass_theme.dart';

class SettingsScreen extends StatefulWidget {
  final ServerConfig config;

  const SettingsScreen({
    super.key,
    required this.config,
  });

  @override
  State<SettingsScreen> createState() => _SettingsScreenState();
}

class _SettingsScreenState extends State<SettingsScreen> {
  late TextEditingController _urlController;
  bool _isTesting = false;
  bool? _testSuccess;
  String? _testMessage;

  @override
  void initState() {
    super.initState();
    _urlController = TextEditingController(text: widget.config.serverUrl);
  }

  @override
  void dispose() {
    _urlController.dispose();
    super.dispose();
  }

  Future<void> _testConnection() async {
    final tempConfig = ServerConfig(serverUrl: _urlController.text.trim());
    setState(() {
      _isTesting = true;
      _testSuccess = null;
      _testMessage = null;
    });

    final api = MovieApiService(tempConfig);
    final isOk = await api.testConnection();
    Map<String, dynamic> stats = {};
    if (isOk) {
      stats = await api.getStats();
    }

    if (!mounted) return;
    setState(() {
      _isTesting = false;
      _testSuccess = isOk;
      if (isOk) {
        final total = stats['total_movies'] ?? 0;
        final topic = stats['topic_movie'] ?? '317';
        _testMessage = 'Kết nối thành công! Đã kết nối Topic #$topic ($total phim).';
      } else {
        _testMessage = 'Không thể kết nối tới máy chủ. Vui lòng kiểm tra lại IP/Port và mạng.';
      }
    });
  }

  Future<void> _saveSettings() async {
    final url = _urlController.text.trim();
    if (url.isEmpty) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('Vui lòng nhập địa chỉ máy chủ')),
      );
      return;
    }

    widget.config.serverUrl = url;
    await widget.config.save();

    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      const SnackBar(
        content: Text('Đã lưu cấu hình máy chủ thành công!'),
        backgroundColor: Color(0xFF16A34A),
      ),
    );
    Navigator.of(context).pop(true);
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: GlassTheme.bgDark,
      appBar: AppBar(
        title: const Text('Cài đặt máy chủ MovieBot'),
        leading: IconButton(
          icon: const Icon(Icons.arrow_back_ios_new_rounded, color: Colors.white),
          onPressed: () => Navigator.of(context).pop(),
        ),
      ),
      body: SingleChildScrollView(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            GlassContainer(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Row(
                    children: [
                      Icon(Icons.dns_rounded, color: Color(0xFF38BDF8), size: 22),
                      SizedBox(width: 10),
                      Text(
                        'Địa chỉ máy chủ MovieBot',
                        style: TextStyle(fontWeight: FontWeight.bold, fontSize: 16, color: Colors.white),
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),
                  Text(
                    'Nhập địa chỉ IP và Port của máy chủ MovieBot đang chạy (mặc định Port 8088)',
                    style: TextStyle(color: Colors.grey.shade400, fontSize: 12),
                  ),
                  const SizedBox(height: 14),
                  Container(
                    decoration: BoxDecoration(
                      color: Colors.white.withOpacity(0.08),
                      borderRadius: BorderRadius.circular(12),
                    ),
                    child: TextField(
                      controller: _urlController,
                      style: const TextStyle(color: Colors.white, fontSize: 14),
                      decoration: const InputDecoration(
                        hintText: 'http://192.168.1.100:8088 hoặc http://vps_ip:8088',
                        hintStyle: TextStyle(color: Colors.white38),
                        border: InputBorder.none,
                        contentPadding: EdgeInsets.symmetric(horizontal: 14, vertical: 12),
                      ),
                    ),
                  ),
                  const SizedBox(height: 14),
                  Row(
                    children: [
                      Expanded(
                        child: OutlinedButton.icon(
                          style: OutlinedButton.styleFrom(
                            foregroundColor: const Color(0xFF38BDF8),
                            side: const BorderSide(color: Color(0xFF38BDF8)),
                            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                          ),
                          onPressed: _isTesting ? null : _testConnection,
                          icon: _isTesting
                              ? const SizedBox(width: 16, height: 16, child: CircularProgressIndicator(strokeWidth: 2))
                              : const Icon(Icons.cable_rounded, size: 18),
                          label: const Text('Kiểm tra kết nối'),
                        ),
                      ),
                      const SizedBox(width: 10),
                      Expanded(
                        child: ElevatedButton.icon(
                          style: ElevatedButton.styleFrom(
                            backgroundColor: const Color(0xFF1972D2),
                            foregroundColor: Colors.white,
                            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                          ),
                          onPressed: _saveSettings,
                          icon: const Icon(Icons.save_rounded, size: 18),
                          label: const Text('Lưu cài đặt'),
                        ),
                      ),
                    ],
                  ),
                  if (_testMessage != null) ...[
                    const SizedBox(height: 12),
                    Container(
                      padding: const EdgeInsets.all(10),
                      decoration: BoxDecoration(
                        color: _testSuccess == true
                            ? const Color(0xFF16A34A).withOpacity(0.2)
                            : const Color(0xFFDC2626).withOpacity(0.2),
                        borderRadius: BorderRadius.circular(8),
                        border: Border.all(
                          color: _testSuccess == true ? const Color(0xFF16A34A) : const Color(0xFFDC2626),
                        ),
                      ),
                      child: Row(
                        children: [
                          Icon(
                            _testSuccess == true ? Icons.check_circle_rounded : Icons.error_rounded,
                            color: _testSuccess == true ? const Color(0xFF4ADE80) : const Color(0xFFF87171),
                            size: 18,
                          ),
                          const SizedBox(width: 8),
                          Expanded(
                            child: Text(
                              _testMessage!,
                              style: TextStyle(
                                fontSize: 12,
                                color: _testSuccess == true ? const Color(0xFF4ADE80) : const Color(0xFFF87171),
                              ),
                            ),
                          ),
                        ],
                      ),
                    ),
                  ],
                ],
              ),
            ),
            const SizedBox(height: 16),
            GlassContainer(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    'Hướng dẫn kết nối:',
                    style: TextStyle(fontWeight: FontWeight.bold, fontSize: 14, color: Colors.white),
                  ),
                  const SizedBox(height: 8),
                  Text(
                    '1. Đảm bảo MovieBot đang chạy trên VPS hoặc máy chủ qua lệnh:\n'
                    '   python main.py\n\n'
                    '2. API server tự động khởi chạy tại Port 8088.\n\n'
                    '3. Trên Android Emulator, nhập:\n'
                    '   http://10.0.2.2:8088\n\n'
                    '4. Trên điện thoại thật cùng mạng Wi-Fi, nhập IP máy tính:\n'
                    '   http://192.168.x.x:8088\n\n'
                    '5. Nếu chạy VPS, mở Port 8088 và nhập:\n'
                    '   http://<IP_VPS>:8088',
                    style: TextStyle(color: Colors.grey.shade400, fontSize: 12, height: 1.4),
                  ),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }
}

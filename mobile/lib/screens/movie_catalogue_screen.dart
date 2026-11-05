import 'dart:async';
import 'dart:math';
import 'dart:ui';
import 'package:flutter/material.dart';
import 'package:intl/intl.dart';
import '../models/movie_item.dart';
import '../models/server_config.dart';
import '../services/movie_api_service.dart';
import '../theme/glass_theme.dart';
import 'smart_video_player_screen.dart';
import 'settings_screen.dart';

/// Màn hình Kho Phim MovieBot:
/// - Danh sách phim/video đồng bộ từ Telegram Topic 317
/// - Tìm kiếm phim tức thì (debounced)
/// - Sắp xếp đa dạng: Mới nhất, Cũ nhất, Dung lượng lớn/nhỏ, Tên A-Z, Tên Z-A, Thời lượng
/// - Bộ lọc phân loại: Phim HD (> 1GB), Clip ngắn, Tag/Thể loại (#Vietsub, #HànhĐộng...)
/// - Chế độ hiển thị: Lưới Poster 2 cột (Grid) hoặc Danh sách chi tiết (List)
/// - Nút quét và đồng bộ kho phim trực tiếp
/// - Chạm để phát tức thì trên Smart Movie Player
class MovieCatalogueScreen extends StatefulWidget {
  final ServerConfig config;

  const MovieCatalogueScreen({
    super.key,
    required this.config,
  });

  @override
  State<MovieCatalogueScreen> createState() => _MovieCatalogueScreenState();
}

class _MovieCatalogueScreenState extends State<MovieCatalogueScreen> {
  final List<MovieItem> _movies = [];
  final ScrollController _scrollController = ScrollController();
  final TextEditingController _searchController = TextEditingController();

  int _currentPage = 1;
  final int _pageSize = 30;
  int _totalMovies = 0;
  bool _isLoading = false;
  bool _isLoadingMore = false;
  bool _hasMore = true;
  String? _errorMessage;

  // Lọc & sắp xếp
  String _sortBy = 'upload_desc';
  String _selectedCategory = 'all';
  String _searchQuery = '';
  bool _isSearchOpen = false;
  bool _isGridView = true;
  Timer? _debounceTimer;

  final List<Map<String, String>> _categories = [
    {'id': 'all', 'label': 'Tất cả phim'},
    {'id': 'hd_large', 'label': 'Phim HD (> 1GB)'},
    {'id': 'short_clip', 'label': 'Clip ngắn (< 300MB)'},
    {'id': 'vietsub', 'label': '#Vietsub'},
    {'id': 'thuyetminh', 'label': '#ThuyếtMinh'},
    {'id': 'hanhdong', 'label': '#HànhĐộng'},
    {'id': 'netflix', 'label': '#Netflix'},
    {'id': 'kinhdi', 'label': '#KinhDị'},
    {'id': 'hoathinh', 'label': '#HoạtHình'},
  ];

  @override
  void initState() {
    super.initState();
    _scrollController.addListener(_onScroll);
    _loadInitial();
  }

  @override
  void dispose() {
    _scrollController.dispose();
    _searchController.dispose();
    _debounceTimer?.cancel();
    super.dispose();
  }

  void _onScroll() {
    if (_scrollController.position.pixels >= _scrollController.position.maxScrollExtent - 400) {
      if (!_isLoading && !_isLoadingMore && _hasMore) {
        _loadMore();
      }
    }
  }

  Future<void> _loadInitial() async {
    setState(() {
      _isLoading = true;
      _errorMessage = null;
      _currentPage = 1;
      _movies.clear();
      _hasMore = true;
    });

    try {
      final api = MovieApiService(widget.config);
      String? tagFilter;
      if (_selectedCategory != 'all' && _selectedCategory != 'hd_large' && _selectedCategory != 'short_clip') {
        tagFilter = _selectedCategory;
      }

      final result = await api.fetchMovies(
        page: 1,
        limit: _pageSize,
        search: _searchQuery.isNotEmpty ? _searchQuery : null,
        sortBy: _sortBy,
        tag: tagFilter,
      );

      var items = (result['items'] as List<MovieItem>? ?? []);

      // Lọc phụ theo dung lượng
      if (_selectedCategory == 'hd_large') {
        items = items.where((m) => m.fileSize >= 1024 * 1024 * 1024).toList();
      } else if (_selectedCategory == 'short_clip') {
        items = items.where((m) => m.fileSize < 300 * 1024 * 1024).toList();
      }

      final total = (result['total'] as num?)?.toInt() ?? items.length;

      setState(() {
        _movies.addAll(items);
        _totalMovies = total;
        _isLoading = false;
        _hasMore = items.length >= _pageSize;
      });
    } catch (e) {
      setState(() {
        _isLoading = false;
        _errorMessage = 'Không thể kết nối máy chủ MovieBot: $e\nHãy kiểm tra lại địa chỉ máy chủ trong cài đặt.';
      });
    }
  }

  Future<void> _loadMore() async {
    if (_isLoadingMore || !_hasMore) return;

    setState(() => _isLoadingMore = true);
    final nextPage = _currentPage + 1;

    try {
      final api = MovieApiService(widget.config);
      String? tagFilter;
      if (_selectedCategory != 'all' && _selectedCategory != 'hd_large' && _selectedCategory != 'short_clip') {
        tagFilter = _selectedCategory;
      }

      final result = await api.fetchMovies(
        page: nextPage,
        limit: _pageSize,
        search: _searchQuery.isNotEmpty ? _searchQuery : null,
        sortBy: _sortBy,
        tag: tagFilter,
      );

      final items = (result['items'] as List<MovieItem>? ?? []);

      setState(() {
        _currentPage = nextPage;
        _movies.addAll(items);
        _isLoadingMore = false;
        if (items.isEmpty || items.length < _pageSize) {
          _hasMore = false;
        }
      });
    } catch (e) {
      setState(() => _isLoadingMore = false);
    }
  }

  void _onSearchChanged(String query) {
    _debounceTimer?.cancel();
    _debounceTimer = Timer(const Duration(milliseconds: 350), () {
      setState(() {
        _searchQuery = query;
      });
      _loadInitial();
    });
  }

  void _onCategorySelected(String categoryId) {
    if (_selectedCategory == categoryId) return;
    setState(() {
      _selectedCategory = categoryId;
    });
    _loadInitial();
  }

  void _onSortChanged(String newSort) {
    if (_sortBy == newSort) return;
    setState(() {
      _sortBy = newSort;
    });
    _loadInitial();
  }

  void _openPlayer(int index) {
    Navigator.of(context).push(
      MaterialPageRoute(
        builder: (ctx) => SmartVideoPlayerScreen(
          playlist: _movies,
          initialIndex: index,
          config: widget.config,
        ),
      ),
    );
  }

  void _playRandomMovie() {
    if (_movies.isEmpty) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('Kho phim đang trống hoặc chưa nạp được phim!'),
          backgroundColor: Colors.redAccent,
        ),
      );
      return;
    }
    final randomIndex = Random().nextInt(_movies.length);
    final randomMovie = _movies[randomIndex];
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text('🎲 Đang phát ngẫu nhiên: ${randomMovie.cleanTitle}'),
        duration: const Duration(seconds: 2),
        backgroundColor: const Color(0xFF1972D2),
      ),
    );
    _openPlayer(randomIndex);
  }

  Future<void> _triggerServerSync() async {
    ScaffoldMessenger.of(context).showSnackBar(
      const SnackBar(
        content: Text('Đang kích hoạt quét và đồng bộ kho phim từ Telegram...'),
        duration: Duration(seconds: 2),
      ),
    );
    try {
      final api = MovieApiService(widget.config);
      await api.triggerSync();
      await Future.delayed(const Duration(seconds: 2));
      _loadInitial();
    } catch (_) {}
  }

  String _getSortDisplayName() {
    switch (_sortBy) {
      case 'upload_desc':
        return 'Mới tải lên';
      case 'upload_asc':
        return 'Cũ nhất';
      case 'size_desc':
        return 'Dung lượng lớn nhất';
      case 'size_asc':
        return 'Dung lượng nhỏ nhất';
      case 'duration_desc':
        return 'Thời lượng dài nhất';
      case 'name_asc':
        return 'Tên A → Z';
      case 'name_desc':
        return 'Tên Z → A';
      default:
        return 'Sắp xếp';
    }
  }

  void _showSortMenu() {
    final sortOptions = [
      {'id': 'upload_desc', 'label': 'Mới tải lên nhất'},
      {'id': 'upload_asc', 'label': 'Cũ nhất'},
      {'id': 'size_desc', 'label': 'Dung lượng lớn nhất (HD/4K)'},
      {'id': 'size_asc', 'label': 'Dung lượng nhỏ nhất'},
      {'id': 'duration_desc', 'label': 'Thời lượng dài nhất'},
      {'id': 'name_asc', 'label': 'Tên phim A → Z'},
      {'id': 'name_desc', 'label': 'Tên phim Z → A'},
    ];

    showModalBottomSheet(
      context: context,
      backgroundColor: Colors.transparent,
      builder: (ctx) => BackdropFilter(
        filter: ImageFilter.blur(sigmaX: 16, sigmaY: 16),
        child: Container(
          decoration: BoxDecoration(
            color: const Color(0xFF0F172A).withOpacity(0.94),
            borderRadius: const BorderRadius.vertical(top: Radius.circular(24)),
            border: Border.all(color: Colors.white12),
          ),
          padding: const EdgeInsets.symmetric(vertical: 20, horizontal: 16),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const Padding(
                padding: EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                child: Text(
                  'Sắp xếp kho phim',
                  style: TextStyle(color: Colors.white, fontSize: 17, fontWeight: FontWeight.bold),
                ),
              ),
              const SizedBox(height: 10),
              ...sortOptions.map((opt) {
                final isSelected = _sortBy == opt['id'];
                return ListTile(
                  shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                  selected: isSelected,
                  selectedTileColor: const Color(0xFF1972D2).withOpacity(0.25),
                  leading: Icon(
                    isSelected ? Icons.check_circle_rounded : Icons.radio_button_unchecked_rounded,
                    color: isSelected ? const Color(0xFF38BDF8) : Colors.grey,
                  ),
                  title: Text(
                    opt['label']!,
                    style: TextStyle(
                      color: isSelected ? Colors.white : Colors.grey.shade300,
                      fontWeight: isSelected ? FontWeight.bold : FontWeight.normal,
                    ),
                  ),
                  onTap: () {
                    Navigator.of(ctx).pop();
                    _onSortChanged(opt['id']!);
                  },
                );
              }),
            ],
          ),
        ),
      ),
    );
  }

  void _showMovieDetails(MovieItem item) {
    showModalBottomSheet(
      context: context,
      backgroundColor: Colors.transparent,
      builder: (ctx) => BackdropFilter(
        filter: ImageFilter.blur(sigmaX: 18, sigmaY: 18),
        child: Container(
          decoration: BoxDecoration(
            color: const Color(0xFF0F172A).withOpacity(0.95),
            borderRadius: const BorderRadius.vertical(top: Radius.circular(24)),
            border: Border.all(color: Colors.white12),
          ),
          padding: const EdgeInsets.all(20),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  ClipRRect(
                    borderRadius: BorderRadius.circular(10),
                    child: Container(
                      width: 64,
                      height: 80,
                      color: Colors.black45,
                      child: Image.network(
                        item.getThumbnailUrl(widget.config.serverUrl),
                        fit: BoxFit.cover,
                        errorBuilder: (_, __, ___) => const Icon(Icons.movie_rounded, color: Colors.white54, size: 30),
                      ),
                    ),
                  ),
                  const SizedBox(width: 14),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          item.cleanTitle,
                          style: const TextStyle(color: Colors.white, fontSize: 16, fontWeight: FontWeight.bold),
                          maxLines: 2,
                          overflow: TextOverflow.ellipsis,
                        ),
                        const SizedBox(height: 6),
                        Row(
                          children: [
                            Container(
                              padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                              decoration: BoxDecoration(
                                color: const Color(0xFF1972D2).withOpacity(0.3),
                                borderRadius: BorderRadius.circular(6),
                                border: Border.all(color: const Color(0xFF38BDF8).withOpacity(0.4)),
                              ),
                              child: Text(
                                item.formattedFileSize,
                                style: const TextStyle(color: Color(0xFF38BDF8), fontSize: 12, fontWeight: FontWeight.bold),
                              ),
                            ),
                            if (item.formattedDuration.isNotEmpty) ...[
                              const SizedBox(width: 6),
                              Container(
                                padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                                decoration: BoxDecoration(
                                  color: Colors.white10,
                                  borderRadius: BorderRadius.circular(6),
                                ),
                                child: Text(
                                  item.formattedDuration,
                                  style: const TextStyle(color: Colors.white70, fontSize: 11),
                                ),
                              ),
                            ],
                          ],
                        ),
                      ],
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 20),
              const Divider(color: Colors.white12, height: 1),
              const SizedBox(height: 12),
              _buildDetailRow('Tên tệp gốc:', item.fileName),
              _buildDetailRow('Kích thước:', '${item.fileSize} bytes (~${item.formattedFileSize})'),
              if (item.width > 0 && item.height > 0)
                _buildDetailRow('Độ phân giải:', '${item.width} x ${item.height}'),
              if (item.createdAt != null)
                _buildDetailRow('Ngày tải lên:', DateFormat('dd/MM/yyyy HH:mm').format(item.createdAt!)),
              _buildDetailRow('Telegram Msg ID:', '#${item.messageId}'),
              const SizedBox(height: 20),
              SizedBox(
                width: double.infinity,
                height: 48,
                child: ElevatedButton.icon(
                  style: ElevatedButton.styleFrom(
                    backgroundColor: const Color(0xFF1972D2),
                    foregroundColor: Colors.white,
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                  ),
                  onPressed: () {
                    Navigator.of(ctx).pop();
                    final idx = _movies.indexOf(item);
                    if (idx >= 0) _openPlayer(idx);
                  },
                  icon: const Icon(Icons.play_arrow_rounded, size: 24),
                  label: const Text('Phát phim ngay', style: TextStyle(fontSize: 15, fontWeight: FontWeight.bold)),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildDetailRow(String label, String value) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 4),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(
            width: 120,
            child: Text(label, style: TextStyle(color: Colors.grey.shade400, fontSize: 12)),
          ),
          Expanded(
            child: Text(
              value,
              style: const TextStyle(color: Colors.white, fontSize: 12, fontWeight: FontWeight.w500),
            ),
          ),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: GlassTheme.bgDark,
      body: SafeArea(
        child: Column(
          children: [
            // 1. THANH TIÊU ĐỀ & TÌM KIẾM GLASS APP BAR
            _buildAppBar(),

            // 2. THANH CUỘN CATEGORIES & TAGS
            _buildCategoryBar(),

            // 3. THANH THỐNG KÊ & SẮP XẾP
            _buildControlBar(),

            // 4. DANH SÁCH / LƯỚI PHIM
            Expanded(
              child: _buildMovieContent(),
            ),
          ],
        ),
      ),
      floatingActionButton: _movies.isNotEmpty
          ? FloatingActionButton.extended(
              onPressed: _playRandomMovie,
              backgroundColor: const Color(0xFF1972D2),
              icon: const Icon(Icons.shuffle_rounded, color: Colors.white),
              label: const Text(
                'Phát ngẫu nhiên',
                style: TextStyle(fontWeight: FontWeight.bold, color: Colors.white),
              ),
            )
          : null,
    );
  }

  Widget _buildAppBar() {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
      child: Row(
        children: [
          Container(
            padding: const EdgeInsets.all(8),
            decoration: BoxDecoration(
              gradient: const LinearGradient(
                colors: [Color(0xFF1972D2), Color(0xFF38BDF8)],
                begin: Alignment.topLeft,
                end: Alignment.bottomRight,
              ),
              borderRadius: BorderRadius.circular(12),
              boxShadow: [
                BoxShadow(color: const Color(0xFF1972D2).withOpacity(0.3), blurRadius: 10, offset: const Offset(0, 3)),
              ],
            ),
            child: const Icon(Icons.movie_filter_rounded, color: Colors.white, size: 22),
          ),
          const SizedBox(width: 12),
          if (!_isSearchOpen) ...[
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    'MWPlayer',
                    style: TextStyle(fontWeight: FontWeight.bold, fontSize: 18, color: Colors.white),
                  ),
                  Text(
                    _totalMovies > 0 ? '$_totalMovies phim trong kho' : 'Kho phim Telegram',
                    style: TextStyle(fontSize: 12, color: Colors.grey.shade400),
                  ),
                ],
              ),
            ),
            IconButton(
              icon: const Icon(Icons.shuffle_rounded, color: Color(0xFF38BDF8)),
              tooltip: 'Phát ngẫu nhiên 1 phim',
              onPressed: _playRandomMovie,
            ),
            IconButton(
              icon: const Icon(Icons.search_rounded, color: Colors.white),
              tooltip: 'Tìm kiếm phim',
              onPressed: () => setState(() => _isSearchOpen = true),
            ),
            IconButton(
              icon: const Icon(Icons.sync_rounded, color: Colors.white),
              tooltip: 'Quét & Đồng bộ kho phim',
              onPressed: _triggerServerSync,
            ),
            IconButton(
              icon: const Icon(Icons.settings_outlined, color: Colors.white),
              tooltip: 'Cài đặt máy chủ',
              onPressed: () async {
                final updated = await Navigator.of(context).push<bool>(
                  MaterialPageRoute(builder: (ctx) => SettingsScreen(config: widget.config)),
                );
                if (updated == true) _loadInitial();
              },
            ),
          ] else ...[
            Expanded(
              child: Container(
                height: 42,
                decoration: BoxDecoration(
                  color: Colors.white.withOpacity(0.08),
                  borderRadius: BorderRadius.circular(20),
                ),
                child: TextField(
                  controller: _searchController,
                  autofocus: true,
                  onChanged: _onSearchChanged,
                  style: const TextStyle(fontSize: 14, color: Colors.white),
                  decoration: InputDecoration(
                    hintText: 'Tìm theo tên phim, hashtag...',
                    hintStyle: TextStyle(fontSize: 13, color: Colors.grey.shade500),
                    prefixIcon: const Icon(Icons.search_rounded, size: 20, color: Colors.white70),
                    suffixIcon: _searchController.text.isNotEmpty
                        ? IconButton(
                            icon: const Icon(Icons.clear_rounded, size: 18, color: Colors.white70),
                            onPressed: () {
                              _searchController.clear();
                              _onSearchChanged('');
                            },
                          )
                        : null,
                    border: InputBorder.none,
                    contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
                  ),
                ),
              ),
            ),
            IconButton(
              icon: const Icon(Icons.close_rounded, color: Colors.white70),
              onPressed: () {
                setState(() {
                  _isSearchOpen = false;
                  _searchController.clear();
                  _searchQuery = '';
                });
                _loadInitial();
              },
            ),
          ],
        ],
      ),
    );
  }

  Widget _buildCategoryBar() {
    return SizedBox(
      height: 42,
      child: ListView.builder(
        scrollDirection: Axis.horizontal,
        padding: const EdgeInsets.symmetric(horizontal: 14),
        itemCount: _categories.length,
        itemBuilder: (ctx, i) {
          final cat = _categories[i];
          final isSelected = _selectedCategory == cat['id'];
          return Padding(
            padding: const EdgeInsets.symmetric(horizontal: 4),
            child: ChoiceChip(
              label: Text(
                cat['label']!,
                style: TextStyle(
                  fontSize: 12,
                  fontWeight: isSelected ? FontWeight.bold : FontWeight.w500,
                  color: isSelected ? Colors.white : Colors.grey.shade300,
                ),
              ),
              selected: isSelected,
              selectedColor: const Color(0xFF1972D2),
              backgroundColor: Colors.white.withOpacity(0.06),
              side: BorderSide.none,
              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
              onSelected: (_) => _onCategorySelected(cat['id']!),
            ),
          );
        },
      ),
    );
  }

  Widget _buildControlBar() {
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 6),
      child: Row(
        children: [
          // Nút sắp xếp
          InkWell(
            borderRadius: BorderRadius.circular(10),
            onTap: _showSortMenu,
            child: Container(
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
              decoration: BoxDecoration(
                color: Colors.white.withOpacity(0.07),
                borderRadius: BorderRadius.circular(10),
                border: Border.all(color: Colors.white12),
              ),
              child: Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  const Icon(Icons.sort_rounded, size: 16, color: Color(0xFF38BDF8)),
                  const SizedBox(width: 6),
                  Text(
                    _getSortDisplayName(),
                    style: const TextStyle(fontSize: 12, fontWeight: FontWeight.bold, color: Colors.white),
                  ),
                  const SizedBox(width: 4),
                  const Icon(Icons.arrow_drop_down_rounded, size: 18, color: Colors.white70),
                ],
              ),
            ),
          ),
          const Spacer(),
          // Chuyển đổi Grid / List
          IconButton(
            icon: Icon(
              _isGridView ? Icons.view_list_rounded : Icons.grid_view_rounded,
              size: 20,
              color: const Color(0xFF38BDF8),
            ),
            tooltip: _isGridView ? 'Xem dạng danh sách' : 'Xem dạng lưới',
            onPressed: () => setState(() => _isGridView = !_isGridView),
          ),
        ],
      ),
    );
  }

  Widget _buildMovieContent() {
    if (_isLoading) {
      return Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const CircularProgressIndicator(color: Color(0xFF1972D2)),
            const SizedBox(height: 14),
            Text(
              'Đang nạp kho phim từ máy chủ MovieBot...',
              style: TextStyle(fontSize: 13, color: Colors.grey.shade400),
            ),
          ],
        ),
      );
    }

    if (_errorMessage != null) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Icon(Icons.cloud_off_rounded, size: 48, color: Colors.orangeAccent),
              const SizedBox(height: 12),
              Text(
                _errorMessage!,
                textAlign: TextAlign.center,
                style: const TextStyle(fontSize: 14, color: Colors.white70),
              ),
              const SizedBox(height: 16),
              ElevatedButton.icon(
                style: ElevatedButton.styleFrom(
                  backgroundColor: const Color(0xFF1972D2),
                  foregroundColor: Colors.white,
                  shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                ),
                onPressed: _loadInitial,
                icon: const Icon(Icons.refresh_rounded),
                label: const Text('Thử lại'),
              ),
            ],
          ),
        ),
      );
    }

    if (_movies.isEmpty) {
      return Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Icon(Icons.movie_outlined, size: 64, color: Colors.white24),
            const SizedBox(height: 12),
            Text(
              _searchQuery.isNotEmpty ? 'Không tìm thấy phim phù hợp' : 'Chưa có phim nào trong kho',
              style: const TextStyle(fontSize: 15, fontWeight: FontWeight.bold, color: Colors.white),
            ),
            const SizedBox(height: 6),
            Text(
              _searchQuery.isNotEmpty ? 'Thử tìm từ khóa khác hoặc xóa bộ lọc' : 'Bấm nút làm mới hoặc tải phim qua MovieBot',
              style: TextStyle(fontSize: 12, color: Colors.grey.shade400),
            ),
            const SizedBox(height: 14),
            ElevatedButton.icon(
              style: ElevatedButton.styleFrom(backgroundColor: const Color(0xFF1972D2), foregroundColor: Colors.white),
              onPressed: _triggerServerSync,
              icon: const Icon(Icons.sync_rounded),
              label: const Text('Quét kho phim Telegram'),
            ),
          ],
        ),
      );
    }

    return RefreshIndicator(
      color: const Color(0xFF1972D2),
      onRefresh: _loadInitial,
      child: _isGridView ? _buildGrid() : _buildList(),
    );
  }

  Widget _buildGrid() {
    return GridView.builder(
      controller: _scrollController,
      padding: const EdgeInsets.only(left: 14, right: 14, top: 4, bottom: 20),
      gridDelegate: const SliverGridDelegateWithFixedCrossAxisCount(
        crossAxisCount: 2,
        childAspectRatio: 0.72,
        crossAxisSpacing: 12,
        mainAxisSpacing: 12,
      ),
      itemCount: _movies.length + (_isLoadingMore ? 2 : 0),
      itemBuilder: (ctx, i) {
        if (i >= _movies.length) {
          return const Center(child: CircularProgressIndicator(strokeWidth: 2));
        }
        final item = _movies[i];
        return _buildMovieGridCard(item, i);
      },
    );
  }

  Widget _buildMovieGridCard(MovieItem item, int index) {
    final thumbUrl = item.getThumbnailUrl(widget.config.serverUrl);

    return GlassContainer(
      radius: 14,
      padding: EdgeInsets.zero,
      onTap: () => _openPlayer(index),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // Poster Image với Badges & Play Icon
          Expanded(
            child: Stack(
              fit: StackFit.expand,
              children: [
                Image.network(
                  thumbUrl,
                  fit: BoxFit.cover,
                  errorBuilder: (_, __, ___) => Container(
                    color: const Color(0xFF1E293B),
                    child: const Center(
                      child: Icon(Icons.movie_rounded, size: 40, color: Colors.white24),
                    ),
                  ),
                ),
                // Gradient bóng đổ phía dưới poster
                Positioned.fill(
                  child: DecoratedBox(
                    decoration: BoxDecoration(
                      gradient: LinearGradient(
                        begin: Alignment.topCenter,
                        end: Alignment.bottomCenter,
                        colors: [Colors.transparent, Colors.black.withOpacity(0.75)],
                        stops: const [0.55, 1.0],
                      ),
                    ),
                  ),
                ),
                // Nút Play ở giữa poster
                Center(
                  child: ClipRRect(
                    borderRadius: BorderRadius.circular(24),
                    child: BackdropFilter(
                      filter: ImageFilter.blur(sigmaX: 8, sigmaY: 8),
                      child: Container(
                        padding: const EdgeInsets.all(10),
                        decoration: BoxDecoration(
                          color: const Color(0xFF1972D2).withOpacity(0.8),
                          shape: BoxShape.circle,
                        ),
                        child: const Icon(Icons.play_arrow_rounded, color: Colors.white, size: 26),
                      ),
                    ),
                  ),
                ),
                // Badge Dung lượng góc trên bên phải
                Positioned(
                  top: 8,
                  right: 8,
                  child: Container(
                    padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                    decoration: BoxDecoration(
                      color: Colors.black.withOpacity(0.75),
                      borderRadius: BorderRadius.circular(6),
                      border: Border.all(color: Colors.white24, width: 0.5),
                    ),
                    child: Text(
                      item.formattedFileSize,
                      style: const TextStyle(color: Colors.white, fontSize: 10, fontWeight: FontWeight.bold),
                    ),
                  ),
                ),
                // Badge Thời lượng góc dưới bên phải
                if (item.formattedDuration.isNotEmpty)
                  Positioned(
                    bottom: 8,
                    right: 8,
                    child: Container(
                      padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                      decoration: BoxDecoration(
                        color: Colors.black87,
                        borderRadius: BorderRadius.circular(4),
                      ),
                      child: Text(
                        item.formattedDuration,
                        style: const TextStyle(color: Colors.white, fontSize: 10, fontWeight: FontWeight.w600),
                      ),
                    ),
                  ),
                // Nút 3 chấm tùy chọn
                Positioned(
                  top: 4,
                  left: 4,
                  child: IconButton(
                    padding: EdgeInsets.zero,
                    constraints: const BoxConstraints(),
                    icon: Container(
                      padding: const EdgeInsets.all(4),
                      decoration: BoxDecoration(
                        color: Colors.black.withOpacity(0.6),
                        shape: BoxShape.circle,
                      ),
                      child: const Icon(Icons.more_vert_rounded, color: Colors.white, size: 16),
                    ),
                    onPressed: () => _showMovieDetails(item),
                  ),
                ),
              ],
            ),
          ),
          // Metadata tệp phim phía dưới
          Padding(
            padding: const EdgeInsets.all(10),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  item.cleanTitle,
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(fontWeight: FontWeight.bold, fontSize: 12.5, height: 1.25, color: Colors.white),
                ),
                const SizedBox(height: 6),
                if (item.tags.isNotEmpty)
                  Wrap(
                    spacing: 4,
                    runSpacing: 2,
                    children: item.tags.take(2).map((t) => Container(
                      padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 1),
                      decoration: BoxDecoration(
                        color: const Color(0xFF1972D2).withOpacity(0.2),
                        borderRadius: BorderRadius.circular(4),
                      ),
                      child: Text(
                        t,
                        style: const TextStyle(color: Color(0xFF38BDF8), fontSize: 9.5, fontWeight: FontWeight.bold),
                      ),
                    )).toList(),
                  ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildList() {
    return ListView.separated(
      controller: _scrollController,
      padding: const EdgeInsets.only(left: 14, right: 14, top: 4, bottom: 20),
      itemCount: _movies.length + (_isLoadingMore ? 1 : 0),
      separatorBuilder: (_, __) => const SizedBox(height: 10),
      itemBuilder: (ctx, i) {
        if (i >= _movies.length) {
          return const Center(child: CircularProgressIndicator(strokeWidth: 2));
        }
        final item = _movies[i];
        final thumbUrl = item.getThumbnailUrl(widget.config.serverUrl);

        return GlassContainer(
          radius: 14,
          padding: const EdgeInsets.all(10),
          onTap: () => _openPlayer(i),
          child: Row(
            children: [
              // Thumbnail 16:9
              ClipRRect(
                borderRadius: BorderRadius.circular(10),
                child: SizedBox(
                  width: 105,
                  height: 68,
                  child: Stack(
                    fit: StackFit.expand,
                    children: [
                      Image.network(
                        thumbUrl,
                        fit: BoxFit.cover,
                        errorBuilder: (_, __, ___) => Container(
                          color: const Color(0xFF1E293B),
                          child: const Icon(Icons.movie_rounded, color: Colors.grey),
                        ),
                      ),
                      Center(
                        child: Container(
                          padding: const EdgeInsets.all(6),
                          decoration: BoxDecoration(
                            color: const Color(0xFF1972D2).withOpacity(0.85),
                            shape: BoxShape.circle,
                          ),
                          child: const Icon(Icons.play_arrow_rounded, color: Colors.white, size: 20),
                        ),
                      ),
                    ],
                  ),
                ),
              ),
              const SizedBox(width: 12),
              // Thông tin phim
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      item.cleanTitle,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(fontWeight: FontWeight.bold, fontSize: 13, height: 1.2, color: Colors.white),
                    ),
                    const SizedBox(height: 6),
                    Row(
                      children: [
                        Text(
                          item.formattedFileSize,
                          style: TextStyle(fontSize: 11, color: Colors.grey.shade400, fontWeight: FontWeight.w600),
                        ),
                        if (item.formattedDuration.isNotEmpty) ...[
                          const SizedBox(width: 8),
                          Text(
                            item.formattedDuration,
                            style: const TextStyle(fontSize: 11, color: Colors.white70),
                          ),
                        ],
                        if (item.tags.isNotEmpty) ...[
                          const SizedBox(width: 8),
                          Text(
                            item.tags.first,
                            style: const TextStyle(fontSize: 11, color: Color(0xFF38BDF8), fontWeight: FontWeight.bold),
                          ),
                        ],
                      ],
                    ),
                  ],
                ),
              ),
              // Nút 3 chấm
              IconButton(
                icon: const Icon(Icons.more_vert_rounded, size: 18, color: Colors.white70),
                onPressed: () => _showMovieDetails(item),
              ),
            ],
          ),
        );
      },
    );
  }
}

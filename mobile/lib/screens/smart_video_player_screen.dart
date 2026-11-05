import 'dart:async';
import 'dart:math';
import 'dart:ui';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:video_player/video_player.dart';
import '../models/movie_item.dart';
import '../models/server_config.dart';

/// Trình phát phim thông minh MovieBot Cinema:
/// - Vuốt dọc nửa trái: Tăng/giảm độ sáng màn hình
/// - Vuốt dọc nửa phải: Tăng/giảm âm lượng
/// - Vuốt ngang: Tua tiến/tua lùi với HUD xem trước thời gian trực quan
/// - Chạm 2 lần (Double-tap) trái/phải: Tua nhanh ±10 giây kèm hiệu ứng gợn sóng nhấp nháy
/// - Tự động ẩn thanh điều khiển (Auto-hide controls sau 3.5s)
/// - Khóa màn hình (Screen Lock) chống chạm nhầm
/// - Tỉ lệ khung hình (Contain, Cover, 16:9, Stretch)
/// - Điều chỉnh tốc độ phát (0.5x, 0.75x, 1x, 1.25x, 1.5x, 2x)
/// - Xoay màn hình ngang/dọc chủ động
/// - Danh sách tập / video trong kho phim (Quick Playlist drawer)
class SmartVideoPlayerScreen extends StatefulWidget {
  final List<MovieItem> playlist;
  final int initialIndex;
  final ServerConfig config;

  const SmartVideoPlayerScreen({
    super.key,
    required this.playlist,
    required this.initialIndex,
    required this.config,
  });

  @override
  State<SmartVideoPlayerScreen> createState() => _SmartVideoPlayerScreenState();
}

class _SmartVideoPlayerScreenState extends State<SmartVideoPlayerScreen> {
  late int _currentIndex;
  VideoPlayerController? _controller;
  bool _isInitialized = false;
  bool _isLoading = true;
  String? _errorMessage;

  // Trạng thái điều khiển
  bool _showControls = true;
  Timer? _hideControlsTimer;
  bool _isLocked = false;
  bool _showUnlockHint = false;
  Timer? _unlockHintTimer;

  // Cử chỉ vuốt độ sáng & âm lượng
  double _brightness = 0.85; // 0.05 - 1.0
  bool _showBrightnessHUD = false;
  Timer? _brightnessTimer;

  double _volume = 1.0; // 0.0 - 1.0
  bool _showVolumeHUD = false;
  Timer? _volumeTimer;

  // Cử chỉ vuốt tua ngang (Horizontal drag seeking)
  bool _isGestureSeeking = false;
  Duration _gestureSeekStartPos = Duration.zero;
  int _gestureSeekDeltaSec = 0;
  Duration _gestureSeekTargetPos = Duration.zero;

  // Hiệu ứng Double tap ±10s
  bool _showDoubleTapLeft = false;
  bool _showDoubleTapRight = false;
  Timer? _doubleTapTimer;

  // Tùy chọn phát
  double _playbackSpeed = 1.0;
  BoxFit _aspectRatioFit = BoxFit.contain;
  String _aspectRatioLabel = 'Chuẩn (Contain)';
  bool _isLandscape = true;

  // Kéo thanh timeline
  bool _isDraggingSlider = false;
  double _sliderDragValue = 0.0;

  MovieItem get _currentItem => widget.playlist[_currentIndex];

  @override
  void initState() {
    super.initState();
    _currentIndex = widget.initialIndex;

    // Vào chế độ toàn màn hình xem phim và mặc định nằm ngang
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky);
    SystemChrome.setPreferredOrientations([
      DeviceOrientation.landscapeLeft,
      DeviceOrientation.landscapeRight,
    ]);

    _initController(_currentIndex);
  }

  @override
  void dispose() {
    _hideControlsTimer?.cancel();
    _unlockHintTimer?.cancel();
    _brightnessTimer?.cancel();
    _volumeTimer?.cancel();
    _doubleTapTimer?.cancel();

    _controller?.removeListener(_onControllerUpdate);
    _controller?.dispose();

    // Khôi phục lại giao diện hệ thống và hướng màn hình
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.edgeToEdge);
    SystemChrome.setPreferredOrientations([
      DeviceOrientation.portraitUp,
      DeviceOrientation.landscapeLeft,
      DeviceOrientation.landscapeRight,
    ]);

    super.dispose();
  }

  Future<void> _initController(int index) async {
    setState(() {
      _isLoading = true;
      _isInitialized = false;
      _errorMessage = null;
    });

    final oldController = _controller;
    oldController?.removeListener(_onControllerUpdate);
    await oldController?.dispose();

    final item = widget.playlist[index];
    final streamUrl = item.getStreamUrl(widget.config.serverUrl);
    final uri = Uri.parse(streamUrl);

    final controller = VideoPlayerController.networkUrl(uri);
    _controller = controller;

    try {
      await controller.initialize();
      if (!mounted) return;

      await controller.setVolume(_volume);
      await controller.setPlaybackSpeed(_playbackSpeed);
      await controller.play();

      controller.addListener(_onControllerUpdate);

      setState(() {
        _isInitialized = true;
        _isLoading = false;
      });

      _startHideControlsTimer();
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isLoading = false;
        _errorMessage = 'Không thể phát video: $e';
      });
    }
  }

  void _onControllerUpdate() {
    if (!mounted || _controller == null) return;
    setState(() {});
  }

  void _startHideControlsTimer() {
    _hideControlsTimer?.cancel();
    if (!_showControls || _isLocked) return;
    _hideControlsTimer = Timer(const Duration(milliseconds: 3500), () {
      if (mounted && _controller != null && _controller!.value.isPlaying && !_isDraggingSlider) {
        setState(() {
          _showControls = false;
        });
      }
    });
  }

  void _toggleControls() {
    if (_isLocked) {
      setState(() => _showUnlockHint = true);
      _unlockHintTimer?.cancel();
      _unlockHintTimer = Timer(const Duration(seconds: 2), () {
        if (mounted) setState(() => _showUnlockHint = false);
      });
      return;
    }

    setState(() {
      _showControls = !_showControls;
    });

    if (_showControls) {
      _startHideControlsTimer();
    }
  }

  void _togglePlayPause() {
    if (_controller == null || !_isInitialized) return;
    if (_controller!.value.isPlaying) {
      _controller!.pause();
      _hideControlsTimer?.cancel();
      setState(() => _showControls = true);
    } else {
      if (_controller!.value.position >= _controller!.value.duration) {
        _controller!.seekTo(Duration.zero);
      }
      _controller!.play();
      _startHideControlsTimer();
    }
  }

  void _seekDelta(int seconds) {
    if (_controller == null || !_isInitialized) return;
    final current = _controller!.value.position;
    final total = _controller!.value.duration;
    var target = current + Duration(seconds: seconds);
    if (target < Duration.zero) target = Duration.zero;
    if (target > total) target = total;
    _controller!.seekTo(target);
    _startHideControlsTimer();
  }

  void _triggerDoubleTap(bool isRight) {
    if (_isLocked || _controller == null || !_isInitialized) return;

    if (isRight) {
      _seekDelta(10);
      setState(() {
        _showDoubleTapRight = true;
        _showDoubleTapLeft = false;
      });
    } else {
      _seekDelta(-10);
      setState(() {
        _showDoubleTapLeft = true;
        _showDoubleTapRight = false;
      });
    }

    _doubleTapTimer?.cancel();
    _doubleTapTimer = Timer(const Duration(milliseconds: 650), () {
      if (mounted) {
        setState(() {
          _showDoubleTapLeft = false;
          _showDoubleTapRight = false;
        });
      }
    });
  }

  void _onVerticalDragUpdate(DragUpdateDetails details, double screenWidth, double screenHeight) {
    if (_isLocked) return;

    final isLeft = details.globalPosition.dx < screenWidth * 0.5;
    final delta = details.primaryDelta ?? 0.0;
    // Vuốt lên tăng, vuốt xuống giảm
    final sensitivity = 1.0 / (screenHeight * 0.75);

    if (isLeft) {
      // Độ sáng
      setState(() {
        _brightness = (_brightness - delta * sensitivity).clamp(0.05, 1.0);
        _showBrightnessHUD = true;
      });
      _brightnessTimer?.cancel();
      _brightnessTimer = Timer(const Duration(milliseconds: 1400), () {
        if (mounted) setState(() => _showBrightnessHUD = false);
      });
    } else {
      // Âm lượng
      setState(() {
        _volume = (_volume - delta * sensitivity).clamp(0.0, 1.0);
        _showVolumeHUD = true;
      });
      _controller?.setVolume(_volume);
      _volumeTimer?.cancel();
      _volumeTimer = Timer(const Duration(milliseconds: 1400), () {
        if (mounted) setState(() => _showVolumeHUD = false);
      });
    }
  }

  void _onHorizontalDragStart(DragStartDetails details) {
    if (_isLocked || _controller == null || !_isInitialized) return;
    _hideControlsTimer?.cancel();
    setState(() {
      _isGestureSeeking = true;
      _gestureSeekStartPos = _controller!.value.position;
      _gestureSeekDeltaSec = 0;
      _gestureSeekTargetPos = _gestureSeekStartPos;
    });
  }

  void _onHorizontalDragUpdate(DragUpdateDetails details, double screenWidth) {
    if (!_isGestureSeeking || _controller == null || !_isInitialized) return;

    final duration = _controller!.value.duration;
    if (duration.inSeconds <= 0) return;

    final secPerPixel = max(0.2, min(duration.inSeconds / (screenWidth * 1.5), 1.5));
    _gestureSeekDeltaSec += (details.primaryDelta! * secPerPixel).round();

    var targetSec = _gestureSeekStartPos.inSeconds + _gestureSeekDeltaSec;
    if (targetSec < 0) targetSec = 0;
    if (targetSec > duration.inSeconds) targetSec = duration.inSeconds;

    setState(() {
      _gestureSeekTargetPos = Duration(seconds: targetSec);
    });
  }

  void _onHorizontalDragEnd(DragEndDetails details) {
    if (!_isGestureSeeking) return;
    setState(() {
      _isGestureSeeking = false;
    });
    if (_controller != null && _isInitialized) {
      _controller!.seekTo(_gestureSeekTargetPos);
      _startHideControlsTimer();
    }
  }

  void _toggleOrientation() {
    setState(() {
      _isLandscape = !_isLandscape;
    });
    if (_isLandscape) {
      SystemChrome.setPreferredOrientations([
        DeviceOrientation.landscapeLeft,
        DeviceOrientation.landscapeRight,
      ]);
    } else {
      SystemChrome.setPreferredOrientations([
        DeviceOrientation.portraitUp,
      ]);
    }
  }

  void _toggleAspectRatio() {
    setState(() {
      if (_aspectRatioFit == BoxFit.contain) {
        _aspectRatioFit = BoxFit.cover;
        _aspectRatioLabel = 'Toàn màn hình (Cover)';
      } else if (_aspectRatioFit == BoxFit.cover) {
        _aspectRatioFit = BoxFit.fill;
        _aspectRatioLabel = 'Kéo dãn (Stretch)';
      } else {
        _aspectRatioFit = BoxFit.contain;
        _aspectRatioLabel = 'Chuẩn (Contain)';
      }
    });

    ScaffoldMessenger.of(context).removeCurrentSnackBar();
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        duration: const Duration(seconds: 1),
        backgroundColor: Colors.black87,
        content: Text('Tỉ lệ: $_aspectRatioLabel', textAlign: TextAlign.center),
      ),
    );
  }

  void _showSpeedDialog() {
    final speeds = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0];
    showModalBottomSheet(
      context: context,
      backgroundColor: Colors.transparent,
      builder: (ctx) => BackdropFilter(
        filter: ImageFilter.blur(sigmaX: 16, sigmaY: 16),
        child: Container(
          decoration: BoxDecoration(
            color: const Color(0xFF1E293B).withOpacity(0.92),
            borderRadius: const BorderRadius.vertical(top: Radius.circular(20)),
            border: Border.all(color: Colors.white.withOpacity(0.1)),
          ),
          padding: const EdgeInsets.symmetric(vertical: 20, horizontal: 16),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Text(
                'Tốc độ phát video',
                style: TextStyle(color: Colors.white, fontSize: 16, fontWeight: FontWeight.bold),
              ),
              const SizedBox(height: 16),
              Wrap(
                spacing: 10,
                runSpacing: 10,
                alignment: WrapAlignment.center,
                children: speeds.map((speed) {
                  final isSelected = (_playbackSpeed == speed);
                  return ChoiceChip(
                    label: Text('${speed}x', style: TextStyle(color: isSelected ? Colors.white : Colors.grey.shade300, fontWeight: FontWeight.bold)),
                    selected: isSelected,
                    selectedColor: const Color(0xFF1972D2),
                    backgroundColor: Colors.white.withOpacity(0.08),
                    onSelected: (selected) {
                      if (selected) {
                        setState(() => _playbackSpeed = speed);
                        _controller?.setPlaybackSpeed(speed);
                        Navigator.of(ctx).pop();
                      }
                    },
                  );
                }).toList(),
              ),
            ],
          ),
        ),
      ),
    );
  }

  void _showPlaylistDrawer() {
    showModalBottomSheet(
      context: context,
      isScrollControlled: true,
      backgroundColor: Colors.transparent,
      builder: (ctx) => BackdropFilter(
        filter: ImageFilter.blur(sigmaX: 18, sigmaY: 18),
        child: Container(
          height: MediaQuery.of(context).size.height * 0.75,
          decoration: BoxDecoration(
            color: const Color(0xFF0F172A).withOpacity(0.94),
            borderRadius: const BorderRadius.vertical(top: Radius.circular(24)),
            border: Border.all(color: Colors.white.withOpacity(0.12)),
          ),
          child: Column(
            children: [
              Container(
                margin: const EdgeInsets.only(top: 10, bottom: 8),
                width: 44,
                height: 4,
                decoration: BoxDecoration(color: Colors.white.withOpacity(0.3), borderRadius: BorderRadius.circular(2)),
              ),
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 8),
                child: Row(
                  children: [
                    const Icon(Icons.playlist_play_rounded, color: Color(0xFF38BDF8), size: 24),
                    const SizedBox(width: 10),
                    Expanded(
                      child: Text(
                        'Kho phim MWPlayer (${widget.playlist.length} video)',
                        style: const TextStyle(color: Colors.white, fontSize: 16, fontWeight: FontWeight.bold),
                      ),
                    ),
                    IconButton(
                      icon: const Icon(Icons.close_rounded, color: Colors.white70),
                      onPressed: () => Navigator.of(ctx).pop(),
                    ),
                  ],
                ),
              ),
              if (widget.playlist.length > 1)
                Padding(
                  padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 4),
                  child: SizedBox(
                    width: double.infinity,
                    child: OutlinedButton.icon(
                      style: OutlinedButton.styleFrom(
                        foregroundColor: const Color(0xFF38BDF8),
                        side: const BorderSide(color: Color(0xFF38BDF8)),
                        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
                        padding: const EdgeInsets.symmetric(vertical: 8),
                      ),
                      icon: const Icon(Icons.shuffle_rounded, size: 18),
                      label: const Text('Phát ngẫu nhiên 1 phim khác'),
                      onPressed: () {
                        Navigator.of(ctx).pop();
                        _playRandom();
                      },
                    ),
                  ),
                ),
              const Divider(color: Colors.white12, height: 1),
              Expanded(
                child: ListView.separated(
                  itemCount: widget.playlist.length,
                  separatorBuilder: (_, __) => const Divider(color: Colors.white10, height: 1),
                  itemBuilder: (ctx, i) {
                    final item = widget.playlist[i];
                    final isCurrent = i == _currentIndex;
                    return ListTile(
                      contentPadding: const EdgeInsets.symmetric(horizontal: 16, vertical: 4),
                      leading: ClipRRect(
                        borderRadius: BorderRadius.circular(8),
                        child: Container(
                          width: 58,
                          height: 42,
                          color: Colors.black38,
                          child: Stack(
                            fit: StackFit.expand,
                            children: [
                              Image.network(
                                item.getThumbnailUrl(widget.config.serverUrl),
                                fit: BoxFit.cover,
                                errorBuilder: (_, __, ___) => const Icon(Icons.movie_rounded, color: Colors.white54, size: 20),
                              ),
                              if (isCurrent)
                                Container(
                                  color: const Color(0xFF1972D2).withOpacity(0.6),
                                  child: const Icon(Icons.play_arrow_rounded, color: Colors.white, size: 24),
                                ),
                            ],
                          ),
                        ),
                      ),
                      title: Text(
                        item.cleanTitle,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: isCurrent ? const Color(0xFF38BDF8) : Colors.white,
                          fontWeight: isCurrent ? FontWeight.bold : FontWeight.normal,
                          fontSize: 13,
                        ),
                      ),
                      subtitle: Text(
                        '${item.formattedFileSize}${item.formattedDuration.isNotEmpty ? " • ${item.formattedDuration}" : ""}',
                        style: TextStyle(color: isCurrent ? const Color(0xFF93C5FD) : Colors.grey.shade400, fontSize: 11),
                      ),
                      trailing: isCurrent
                          ? const Icon(Icons.volume_up_rounded, color: Color(0xFF38BDF8), size: 18)
                          : null,
                      onTap: () {
                        Navigator.of(ctx).pop();
                        if (i != _currentIndex) {
                          setState(() => _currentIndex = i);
                          _initController(i);
                        }
                      },
                    );
                  },
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  void _playNext() {
    if (_currentIndex < widget.playlist.length - 1) {
      setState(() => _currentIndex++);
      _initController(_currentIndex);
    }
  }

  void _playPrevious() {
    if (_currentIndex > 0) {
      setState(() => _currentIndex--);
      _initController(_currentIndex);
    }
  }

  void _playRandom() {
    if (widget.playlist.length <= 1) return;
    int nextIdx;
    do {
      nextIdx = Random().nextInt(widget.playlist.length);
    } while (nextIdx == _currentIndex && widget.playlist.length > 1);
    setState(() => _currentIndex = nextIdx);
    _initController(_currentIndex);
  }

  String _formatDuration(Duration d) {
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

  @override
  Widget build(BuildContext context) {
    final size = MediaQuery.of(context).size;
    final w = size.width;
    final h = size.height;

    return Scaffold(
      backgroundColor: Colors.black,
      body: Stack(
        fit: StackFit.expand,
        children: [
          // 1. LỚP VIDEO CHÍNH
          Center(
            child: _buildVideoView(),
          ),

          // 2. LỚP GIẢM ĐỘ SÁNG MÀN HÌNH (Simulation Filter)
          IgnorePointer(
            ignoring: true,
            child: Container(
              color: Colors.black.withOpacity((1.0 - _brightness).clamp(0.0, 0.9)),
            ),
          ),

          // 3. LỚP BẮT CỬ CHỈ THÔNG MINH (GESTURES)
          Positioned.fill(
            child: GestureDetector(
              behavior: HitTestBehavior.opaque,
              onTap: _toggleControls,
              onDoubleTapDown: (details) {
                _triggerDoubleTap(details.globalPosition.dx >= w * 0.5);
              },
              onVerticalDragUpdate: (details) => _onVerticalDragUpdate(details, w, h),
              onHorizontalDragStart: _onHorizontalDragStart,
              onHorizontalDragUpdate: (details) => _onHorizontalDragUpdate(details, w),
              onHorizontalDragEnd: _onHorizontalDragEnd,
              child: Container(color: Colors.transparent),
            ),
          ),

          // 4. HIỆU ỨNG GỢN SÓNG DOUBLE TAP ±10S
          if (_showDoubleTapLeft)
            Positioned(
              left: w * 0.12,
              top: h * 0.35,
              child: _buildDoubleTapBadge(isRewind: true),
            ),
          if (_showDoubleTapRight)
            Positioned(
              right: w * 0.12,
              top: h * 0.35,
              child: _buildDoubleTapBadge(isRewind: false),
            ),

          // 5. HUD HIỂN THỊ ĐỘ SÁNG (BÊN TRÁI)
          AnimatedPositioned(
            duration: const Duration(milliseconds: 250),
            curve: Curves.easeOutCubic,
            left: _showBrightnessHUD ? 24 : -100,
            top: h * 0.28,
            child: _buildBrightnessHUD(),
          ),

          // 6. HUD HIỂN THỊ ÂM LƯỢNG (BÊN PHẢI)
          AnimatedPositioned(
            duration: const Duration(milliseconds: 250),
            curve: Curves.easeOutCubic,
            right: _showVolumeHUD ? 24 : -100,
            top: h * 0.28,
            child: _buildVolumeHUD(),
          ),

          // 7. HUD HIỂN THỊ VUỐT TUA THỜI GIAN (Ở CHÍNH GIỮA)
          if (_isGestureSeeking)
            Center(
              child: _buildSeekHUD(),
            ),

          // 8. NÚT MỞ KHÓA MÀN HÌNH (KHI BỊ KHÓA)
          if (_isLocked)
            Positioned(
              top: 24,
              left: 24,
              child: SafeArea(
                child: AnimatedOpacity(
                  opacity: (_showUnlockHint || _showControls) ? 1.0 : 0.4,
                  duration: const Duration(milliseconds: 200),
                  child: ClipRRect(
                    borderRadius: BorderRadius.circular(30),
                    child: BackdropFilter(
                      filter: ImageFilter.blur(sigmaX: 12, sigmaY: 12),
                      child: Container(
                        decoration: BoxDecoration(
                          color: const Color(0xFF1E293B).withOpacity(0.85),
                          borderRadius: BorderRadius.circular(30),
                          border: Border.all(color: Colors.white24),
                        ),
                        child: IconButton(
                          icon: const Icon(Icons.lock_rounded, color: Colors.orangeAccent, size: 26),
                          tooltip: 'Mở khóa màn hình',
                          onPressed: () {
                            setState(() {
                              _isLocked = false;
                              _showControls = true;
                            });
                            _startHideControlsTimer();
                          },
                        ),
                      ),
                    ),
                  ),
                ),
              ),
            ),

          // 9. BỘ THANH ĐIỀU KHIỂN GLASS CONTROLS (TOP, CENTER, BOTTOM)
          if (!_isLocked && _showControls) ...[
            // Top Bar
            Positioned(
              top: 0,
              left: 0,
              right: 0,
              child: _buildTopControlBar(),
            ),

            // Center Controls (Prev, Rewind 10s, Play/Pause, Forward 10s, Next)
            Center(
              child: _buildCenterControls(),
            ),

            // Bottom Bar (Time, Scrubber Slider, Duration, Playlist, Rotate)
            Positioned(
              bottom: 0,
              left: 0,
              right: 0,
              child: _buildBottomControlBar(),
            ),
          ],
        ],
      ),
    );
  }

  Widget _buildVideoView() {
    if (_isLoading) {
      return const Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          CircularProgressIndicator(color: Color(0xFF38BDF8), strokeWidth: 3),
          SizedBox(height: 16),
          Text('Đang tải luồng video từ Telegram...', style: TextStyle(color: Colors.white70, fontSize: 13)),
        ],
      );
    }

    if (_errorMessage != null) {
      return Container(
        padding: const EdgeInsets.all(24),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Icon(Icons.error_outline_rounded, color: Color(0xFFEF4444), size: 48),
            const SizedBox(height: 12),
            Text(
              _errorMessage!,
              textAlign: TextAlign.center,
              style: const TextStyle(color: Colors.white, fontSize: 14),
            ),
            const SizedBox(height: 16),
            ElevatedButton.icon(
              style: ElevatedButton.styleFrom(
                backgroundColor: const Color(0xFF1972D2),
                foregroundColor: Colors.white,
                shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
              ),
              onPressed: () => _initController(_currentIndex),
              icon: const Icon(Icons.refresh_rounded),
              label: const Text('Thử lại'),
            ),
          ],
        ),
      );
    }

    if (_controller != null && _isInitialized) {
      return FittedBox(
        fit: _aspectRatioFit,
        child: SizedBox(
          width: _controller!.value.size.width,
          height: _controller!.value.size.height,
          child: VideoPlayer(_controller!),
        ),
      );
    }

    return const SizedBox.shrink();
  }

  Widget _buildTopControlBar() {
    return Container(
      decoration: const BoxDecoration(
        gradient: LinearGradient(
          begin: Alignment.topCenter,
          end: Alignment.bottomCenter,
          colors: [Colors.black87, Colors.transparent],
        ),
      ),
      padding: const EdgeInsets.only(left: 12, right: 12, top: 12, bottom: 20),
      child: SafeArea(
        child: Row(
          children: [
            IconButton(
              icon: const Icon(Icons.arrow_back_ios_new_rounded, color: Colors.white, size: 22),
              onPressed: () => Navigator.of(context).pop(),
            ),
            const SizedBox(width: 8),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                mainAxisSize: MainAxisSize.min,
                children: [
                  Text(
                    _currentItem.cleanTitle,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      color: Colors.white,
                      fontSize: 15,
                      fontWeight: FontWeight.bold,
                      letterSpacing: 0.2,
                    ),
                  ),
                  Text(
                    '${_currentItem.formattedFileSize} • Phim ${_currentIndex + 1}/${widget.playlist.length}',
                    style: TextStyle(color: Colors.grey.shade400, fontSize: 11),
                  ),
                ],
              ),
            ),
            // Tỉ lệ khung hình
            IconButton(
              icon: const Icon(Icons.aspect_ratio_rounded, color: Colors.white, size: 22),
              tooltip: 'Tỉ lệ khung hình',
              onPressed: _toggleAspectRatio,
            ),
            // Tốc độ phát
            IconButton(
              icon: const Icon(Icons.speed_rounded, color: Colors.white, size: 22),
              tooltip: 'Tốc độ phát',
              onPressed: _showSpeedDialog,
            ),
            // Khóa màn hình
            IconButton(
              icon: const Icon(Icons.lock_open_rounded, color: Colors.white, size: 22),
              tooltip: 'Khóa màn hình',
              onPressed: () {
                setState(() {
                  _isLocked = true;
                  _showControls = false;
                });
              },
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildCenterControls() {
    final isPlaying = _controller?.value.isPlaying ?? false;

    return Row(
      mainAxisAlignment: MainAxisAlignment.center,
      children: [
        // Video trước
        IconButton(
          iconSize: 34,
          icon: Icon(
            Icons.skip_previous_rounded,
            color: _currentIndex > 0 ? Colors.white : Colors.white24,
          ),
          onPressed: _currentIndex > 0 ? _playPrevious : null,
        ),
        const SizedBox(width: 16),
        // Lùi 10s
        IconButton(
          iconSize: 38,
          icon: const Icon(Icons.replay_10_rounded, color: Colors.white),
          onPressed: () => _seekDelta(-10),
        ),
        const SizedBox(width: 20),
        // Play / Pause chính
        ClipRRect(
          borderRadius: BorderRadius.circular(40),
          child: BackdropFilter(
            filter: ImageFilter.blur(sigmaX: 12, sigmaY: 12),
            child: Container(
              decoration: BoxDecoration(
                color: const Color(0xFF1972D2).withOpacity(0.85),
                shape: BoxShape.circle,
                boxShadow: [
                  BoxShadow(color: const Color(0xFF1972D2).withOpacity(0.4), blurRadius: 20, spreadRadius: 2),
                ],
              ),
              child: IconButton(
                iconSize: 48,
                icon: Icon(
                  isPlaying ? Icons.pause_rounded : Icons.play_arrow_rounded,
                  color: Colors.white,
                ),
                onPressed: _togglePlayPause,
              ),
            ),
          ),
        ),
        const SizedBox(width: 20),
        // Tiến 10s
        IconButton(
          iconSize: 38,
          icon: const Icon(Icons.forward_10_rounded, color: Colors.white),
          onPressed: () => _seekDelta(10),
        ),
        const SizedBox(width: 16),
        // Video tiếp theo
        IconButton(
          iconSize: 34,
          icon: Icon(
            Icons.skip_next_rounded,
            color: _currentIndex < widget.playlist.length - 1 ? Colors.white : Colors.white24,
          ),
          onPressed: _currentIndex < widget.playlist.length - 1 ? _playNext : null,
        ),
        if (widget.playlist.length > 1) ...[
          const SizedBox(width: 14),
          // Phát ngẫu nhiên
          IconButton(
            iconSize: 30,
            tooltip: 'Phát ngẫu nhiên',
            icon: const Icon(
              Icons.shuffle_rounded,
              color: Color(0xFF38BDF8),
            ),
            onPressed: _playRandom,
          ),
        ],
      ],
    );
  }

  Widget _buildBottomControlBar() {
    final position = _controller?.value.position ?? Duration.zero;
    final duration = _controller?.value.duration ?? Duration.zero;

    final posMs = position.inMilliseconds.toDouble();
    final durMs = max(1.0, duration.inMilliseconds.toDouble());
    final currentSliderVal = _isDraggingSlider ? _sliderDragValue : posMs.clamp(0.0, durMs);

    return Container(
      decoration: const BoxDecoration(
        gradient: LinearGradient(
          begin: Alignment.bottomCenter,
          end: Alignment.topCenter,
          colors: [Colors.black87, Colors.transparent],
        ),
      ),
      padding: const EdgeInsets.only(left: 16, right: 16, bottom: 12, top: 20),
      child: SafeArea(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            // Thanh Slider tua video
            SliderTheme(
              data: SliderTheme.of(context).copyWith(
                trackHeight: 3.5,
                thumbShape: const RoundSliderThumbShape(enabledThumbRadius: 6),
                overlayShape: const RoundSliderOverlayShape(overlayRadius: 14),
                activeTrackColor: const Color(0xFF38BDF8),
                inactiveTrackColor: Colors.white24,
                thumbColor: Colors.white,
              ),
              child: Slider(
                value: currentSliderVal.clamp(0.0, durMs),
                min: 0.0,
                max: durMs,
                onChanged: (val) {
                  setState(() {
                    _isDraggingSlider = true;
                    _sliderDragValue = val;
                  });
                },
                onChangeEnd: (val) {
                  setState(() {
                    _isDraggingSlider = false;
                  });
                  _controller?.seekTo(Duration(milliseconds: val.toInt()));
                  _startHideControlsTimer();
                },
              ),
            ),
            // Hàng thời gian và các nút bổ trợ
            Row(
              children: [
                Text(
                  _formatDuration(position),
                  style: const TextStyle(color: Colors.white, fontSize: 12, fontWeight: FontWeight.bold),
                ),
                const Text(' / ', style: TextStyle(color: Colors.white54, fontSize: 12)),
                Text(
                  _formatDuration(duration),
                  style: TextStyle(color: Colors.grey.shade400, fontSize: 12),
                ),
                const Spacer(),
                // Danh sách video
                TextButton.icon(
                  style: TextButton.styleFrom(
                    foregroundColor: Colors.white,
                    padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                  ),
                  icon: const Icon(Icons.playlist_play_rounded, size: 20, color: Color(0xFF38BDF8)),
                  label: const Text('Kho phim', style: TextStyle(fontSize: 12, fontWeight: FontWeight.w600)),
                  onPressed: _showPlaylistDrawer,
                ),
                // Xoay màn hình
                IconButton(
                  icon: Icon(
                    _isLandscape ? Icons.screen_lock_landscape_rounded : Icons.screen_lock_portrait_rounded,
                    color: Colors.white,
                    size: 20,
                  ),
                  tooltip: 'Đổi hướng màn hình',
                  onPressed: _toggleOrientation,
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildBrightnessHUD() {
    final pct = (_brightness * 100).toInt();
    IconData icon;
    if (_brightness > 0.6) {
      icon = Icons.brightness_high_rounded;
    } else if (_brightness > 0.3) {
      icon = Icons.brightness_medium_rounded;
    } else {
      icon = Icons.brightness_low_rounded;
    }

    return ClipRRect(
      borderRadius: BorderRadius.circular(16),
      child: BackdropFilter(
        filter: ImageFilter.blur(sigmaX: 14, sigmaY: 14),
        child: Container(
          width: 54,
          padding: const EdgeInsets.symmetric(vertical: 14),
          decoration: BoxDecoration(
            color: const Color(0xFF0F172A).withOpacity(0.85),
            borderRadius: BorderRadius.circular(16),
            border: Border.all(color: Colors.white24),
          ),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(icon, color: const Color(0xFFFBBF24), size: 24),
              const SizedBox(height: 12),
              Container(
                width: 6,
                height: 90,
                decoration: BoxDecoration(
                  color: Colors.white12,
                  borderRadius: BorderRadius.circular(3),
                ),
                child: Align(
                  alignment: Alignment.bottomCenter,
                  child: Container(
                    height: 90 * _brightness,
                    decoration: BoxDecoration(
                      color: const Color(0xFFFBBF24),
                      borderRadius: BorderRadius.circular(3),
                    ),
                  ),
                ),
              ),
              const SizedBox(height: 10),
              Text(
                '$pct%',
                style: const TextStyle(color: Colors.white, fontSize: 11, fontWeight: FontWeight.bold),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildVolumeHUD() {
    final pct = (_volume * 100).toInt();
    IconData icon;
    if (_volume == 0) {
      icon = Icons.volume_off_rounded;
    } else if (_volume > 0.5) {
      icon = Icons.volume_up_rounded;
    } else {
      icon = Icons.volume_down_rounded;
    }

    return ClipRRect(
      borderRadius: BorderRadius.circular(16),
      child: BackdropFilter(
        filter: ImageFilter.blur(sigmaX: 14, sigmaY: 14),
        child: Container(
          width: 54,
          padding: const EdgeInsets.symmetric(vertical: 14),
          decoration: BoxDecoration(
            color: const Color(0xFF0F172A).withOpacity(0.85),
            borderRadius: BorderRadius.circular(16),
            border: Border.all(color: Colors.white24),
          ),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(icon, color: const Color(0xFF38BDF8), size: 24),
              const SizedBox(height: 12),
              Container(
                width: 6,
                height: 90,
                decoration: BoxDecoration(
                  color: Colors.white12,
                  borderRadius: BorderRadius.circular(3),
                ),
                child: Align(
                  alignment: Alignment.bottomCenter,
                  child: Container(
                    height: 90 * _volume,
                    decoration: BoxDecoration(
                      color: const Color(0xFF38BDF8),
                      borderRadius: BorderRadius.circular(3),
                    ),
                  ),
                ),
              ),
              const SizedBox(height: 10),
              Text(
                '$pct%',
                style: const TextStyle(color: Colors.white, fontSize: 11, fontWeight: FontWeight.bold),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildSeekHUD() {
    final isForward = _gestureSeekDeltaSec >= 0;
    final total = _controller?.value.duration ?? Duration.zero;

    return ClipRRect(
      borderRadius: BorderRadius.circular(20),
      child: BackdropFilter(
        filter: ImageFilter.blur(sigmaX: 16, sigmaY: 16),
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 16),
          decoration: BoxDecoration(
            color: const Color(0xFF0F172A).withOpacity(0.88),
            borderRadius: BorderRadius.circular(20),
            border: Border.all(color: Colors.white24),
          ),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Icon(
                    isForward ? Icons.fast_forward_rounded : Icons.fast_rewind_rounded,
                    color: isForward ? const Color(0xFF38BDF8) : const Color(0xFFF97316),
                    size: 28,
                  ),
                  const SizedBox(width: 8),
                  Text(
                    '${isForward ? '+' : ''}$_gestureSeekDeltaSec s',
                    style: TextStyle(
                      color: isForward ? const Color(0xFF38BDF8) : const Color(0xFFF97316),
                      fontSize: 18,
                      fontWeight: FontWeight.bold,
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 8),
              Text(
                '${_formatDuration(_gestureSeekTargetPos)} / ${_formatDuration(total)}',
                style: const TextStyle(color: Colors.white, fontSize: 14, fontWeight: FontWeight.w600),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildDoubleTapBadge({required bool isRewind}) {
    return ClipRRect(
      borderRadius: BorderRadius.circular(40),
      child: BackdropFilter(
        filter: ImageFilter.blur(sigmaX: 14, sigmaY: 14),
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 12),
          decoration: BoxDecoration(
            color: Colors.white.withOpacity(0.2),
            borderRadius: BorderRadius.circular(40),
            border: Border.all(color: Colors.white30),
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(
                isRewind ? Icons.fast_rewind_rounded : Icons.fast_forward_rounded,
                color: Colors.white,
                size: 24,
              ),
              const SizedBox(width: 6),
              Text(
                isRewind ? '10s' : '10s',
                style: const TextStyle(color: Colors.white, fontWeight: FontWeight.bold, fontSize: 15),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

import 'dart:ui';
import 'package:flutter/material.dart';

/// Hệ thống Theme Liquid Glass chuẩn Material 3 chuyên dụng cho rạp phim cá nhân MovieBot
class GlassTheme {
  // Brand colors
  static const Color primaryBlue = Color(0xFF1972D2);
  static const Color cyanAccent = Color(0xFF38BDF8);
  static const Color amberAccent = Color(0xFFFBBF24);
  static const Color redAccent = Color(0xFFEF4444);

  // Background dark shades
  static const Color bgDark = Color(0xFF090D16);
  static const Color bgSurface = Color(0xFF0F172A);

  // Blur values
  static const double cardBlur = 16.0;
  static const double navBlur = 20.0;

  static ThemeData getDarkTheme() {
    return ThemeData(
      useMaterial3: true,
      brightness: Brightness.dark,
      colorScheme: ColorScheme.fromSeed(
        seedColor: primaryBlue,
        brightness: Brightness.dark,
        surface: bgSurface,
        background: bgDark,
      ),
      scaffoldBackgroundColor: bgDark,
      appBarTheme: const AppBarTheme(
        backgroundColor: Colors.transparent,
        elevation: 0,
        centerTitle: false,
        titleTextStyle: TextStyle(fontSize: 18, fontWeight: FontWeight.bold, color: Colors.white),
      ),
    );
  }

  static Color getGlassSurfaceColor({double opacity = 0.75}) {
    return const Color(0xFF161F2E).withOpacity(opacity);
  }

  static Border getGlassBorder({double width = 1.0}) {
    return Border.all(
      color: Colors.white.withOpacity(0.12),
      width: width,
    );
  }

  static List<BoxShadow> getGlassShadows() {
    return [
      BoxShadow(
        color: Colors.black.withOpacity(0.4),
        blurRadius: 18,
        offset: const Offset(0, 4),
      ),
    ];
  }
}

/// Container kính mờ có hiệu ứng phản chiếu ánh sáng và specular border
class GlassContainer extends StatelessWidget {
  final Widget child;
  final double? width;
  final double? height;
  final EdgeInsetsGeometry? padding;
  final EdgeInsetsGeometry? margin;
  final double radius;
  final double blur;
  final double? opacity;
  final Color? backgroundColor;
  final Border? border;
  final VoidCallback? onTap;

  const GlassContainer({
    super.key,
    required this.child,
    this.width,
    this.height,
    this.padding,
    this.margin,
    this.radius = 16.0,
    this.blur = GlassTheme.cardBlur,
    this.opacity,
    this.backgroundColor,
    this.border,
    this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final borderRadius = BorderRadius.circular(radius);
    final effectiveColor = backgroundColor ?? GlassTheme.getGlassSurfaceColor(opacity: opacity ?? 0.75);
    final effectiveBorder = border ?? GlassTheme.getGlassBorder();

    Widget content = Container(
      width: width,
      height: height,
      padding: padding,
      decoration: BoxDecoration(
        color: effectiveColor,
        borderRadius: borderRadius,
        border: effectiveBorder,
      ),
      child: child,
    );

    if (onTap != null) {
      content = Material(
        color: Colors.transparent,
        child: InkWell(
          borderRadius: borderRadius,
          onTap: onTap,
          child: content,
        ),
      );
    }

    return Container(
      margin: margin,
      decoration: BoxDecoration(
        borderRadius: borderRadius,
        boxShadow: GlassTheme.getGlassShadows(),
      ),
      child: ClipRRect(
        borderRadius: borderRadius,
        child: BackdropFilter(
          filter: ImageFilter.blur(sigmaX: blur, sigmaY: blur),
          child: content,
        ),
      ),
    );
  }
}

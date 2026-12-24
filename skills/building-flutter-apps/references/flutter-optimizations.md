# Flutter Optimizations

## Read first

1. Never use `shrinkWrap` to fix layout; constrain or use slivers.
2. Prefer `FadeTransition` over `Opacity` for animations; avoid `saveLayer()` churn.
3. Dispose every controller/ticker/subscription via `dispose()` or `ref.onDispose()`.
4. Stable keys for dynamic/reordered lists; avoid `UniqueKey` except forced recreation.
5. Move CPU-heavy parse/work off UI isolate when it can miss frame budget.

## Trigger

Signals: shrinkWrap, FadeTransition, Sliver, RepaintBoundary, Impeller, Isolate.run, AnimationController, IndexedStack, TickerMode, reduceMotionOf

## Keys

| Situation                       | Key Type    | Example                    |
| ------------------------------- | ----------- | -------------------------- |
| Reorderable list                | `ValueKey`  | `ValueKey(item.id)`        |
| Heterogeneous children          | `ValueKey`  | Items with different types |
| Multiple similar siblings       | `ObjectKey` | `ObjectKey(item)`          |
| Force widget recreation         | `UniqueKey` | `UniqueKey()`              |
| Access widget state from parent | `GlobalKey` | Form validation            |

```dart
ListView.builder(
  itemCount: items.length,
  itemBuilder: (context, index) => ProductCard(
    key: ValueKey(items[index].id),
    product: items[index],
  ),
)
```

Rules:

- Never create `UniqueKey` or `GlobalKey` in `build()`: a new key each build throws away the subtree state. Build `ValueKey`/`ObjectKey` inline from stable data, as above; never hold a key in a local variable in `build()`. Lints: `flutter_key_created_in_build`, `flutter_unique_or_global_key`.
- Key only when state preservation matter
- Prefer `ValueKey` > `ObjectKey` > `UniqueKey` > `GlobalKey`

## Slivers

Use `CustomScrollView`, not `ListView` in `SingleChildScrollView`.

```dart
CustomScrollView(
  slivers: [
    SliverAppBar(
      expandedHeight: 200,
      pinned: true,
      flexibleSpace: FlexibleSpaceBar(
        title: Text(l10n.productsTitle),
        background: Image.network(
          url,
          fit: .cover,
          cacheWidth: 1080, // device pixels
          semanticLabel: l10n.productsHeaderImageLabel,
        ),
      ),
    ),
    SliverPadding(
      padding: const EdgeInsets.all(Spacing.s16),
      sliver: SliverGrid(
        delegate: SliverChildBuilderDelegate(
          (context, index) => ProductCard(product: items[index]),
          childCount: items.length,
        ),
        gridDelegate: const SliverGridDelegateWithFixedCrossAxisCount(
          crossAxisCount: 2,
          mainAxisSpacing: Spacing.s12,
          crossAxisSpacing: Spacing.s12,
        ),
      ),
    ),
  ],
)
```

`SliverList` for multi scroll section. `ListView.builder` for simple standalone list. Same-height items → `SliverFixedExtentList` skip layout calc.

## Avoid `shrinkWrap: true`

`shrinkWrap: true` on `ListView`/`GridView` kill lazy load. Measure all children upfront — slow big lists.

| Parent Context | Fix                                                         |
| -------------- | ----------------------------------------------------------- |
| Column/Row     | Wrap in `Expanded` or fixed-height `SizedBox`               |
| Bottom sheet   | `DraggableScrollableSheet` with scroll controller           |
| Nested scroll  | `CustomScrollView` + `SliverList` (see [Slivers](#slivers)) |

```dart
// WRONG — measures all children at once.
ListView.builder(
  shrinkWrap: true,
)
```

```dart
Column(
  children: [
    const Header(),
    Expanded(
      child: ListView.builder(
        itemBuilder: (context, index) => const SizedBox.shrink(),
      ),
    ),
  ],
)
```

```dart
DraggableScrollableSheet(
  builder: (context, scrollController) => ListView.builder(
    controller: scrollController,
    itemBuilder: (context, index) => const SizedBox.shrink(),
  ),
)
```

## Animations

### Implicit vs Explicit

```
Does the animation repeat or need manual control?
  → No:  Implicit (AnimatedContainer, AnimatedOpacity, AnimatedSwitcher)
  → Yes: Explicit (AnimationController + AnimatedBuilder)
```

```dart
AnimatedContainer(
  duration: Durations.short2,
  curve: Easing.standard,
  padding: EdgeInsets.all(isExpanded ? Spacing.s24 : Spacing.s8),
  decoration: BoxDecoration(
    color: isSelected ? colors.primaryContainer : colors.surface,
    borderRadius: Radii.rounded12,
  ),
  child: child,
)
```

### Motion Tokens and Reduced Motion

- Take duration and curve from the Material 3 tokens `Durations.*` and `Easing.*`, or from the app's own motion tokens. Never repeat literals at each call site. The [120ms limit](performance.md) holds for tokens too: `Durations.short1` (50ms) and `short2` (100ms) fit, longer tokens do not.
- Keep the platform page transition. Do not map `TargetPlatform.android` to `ZoomPageTransitionsBuilder`: it turns predictive back off.
- Custom motion that slides, scales or rotates must stop when the user asks for less motion. The framework does not apply `MediaQuery.reduceMotionOf` (iOS Reduce Motion, Flutter 3.50+; on 3.47 read `disableAnimationsOf` alone) for you. `MediaQuery.disableAnimationsOf` covers Android "Remove animations".

```dart
final reduceMotion =
    MediaQuery.reduceMotionOf(context) ||
    MediaQuery.disableAnimationsOf(context);

return AnimatedSlide(
  offset: isOpen ? Offset.zero : const Offset(0, 1),
  duration: reduceMotion ? Duration.zero : Durations.short2,
  curve: Easing.standard,
  child: child,
);
```

### AnimatedBuilder — Pass Child

Pass static subtree as `child`, not `builder`. Builder run every frame:

```dart
AnimatedBuilder(
  animation: _controller,
  child: const Icon(Icons.refresh, size: IconSizes.s48),  // built once
  builder: (context, child) {
    return Transform.rotate(
      angle: _controller.value * 2 * pi,
      child: child,  // reused every frame
    );
  },
)
```

### Opacity — Avoid the Widget

`Opacity` trigger `saveLayer()`. Use `FadeTransition` or semi-transparent color:

```dart
// WRONG — calls saveLayer()
Opacity(opacity: 0.5, child: Container(color: Colors.blue))

// RIGHT — no saveLayer
Container(color: context.colors.primary.withValues(alpha: 0.5))

// RIGHT — for animated opacity
FadeTransition(opacity: _animation, child: child)
```

### AnimationController Disposal

Always dispose. `SingleTickerProviderStateMixin` one controller, `TickerProviderStateMixin` many:

```dart
class _MyWidgetState extends State<MyWidget>
    with SingleTickerProviderStateMixin {
  late final AnimationController _controller;

  @override
  void initState() {
    super.initState();
    _controller = AnimationController(
      duration: Durations.short2,
      vsync: this,
    );
  }

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return FadeTransition(opacity: _controller, child: const FlutterLogo());
  }
}
```

## Rendering Costs

### saveLayer() Triggers

| Widget        | Trigger                           |
| ------------- | --------------------------------- |
| `Opacity`     | Always                            |
| `ShaderMask`  | Always                            |
| `ColorFilter` | Always                            |
| `Chip`        | When `disabledColorAlpha != 0xff` |
| `Text`        | When using `overflowShader`       |

### Clipping

Use `borderRadius` on `Container`, not `ClipRRect` wrap. Avoid `Clip.antiAliasWithSaveLayer` — allocate off-screen buffer.

### Intrinsic Layout Passes

Avoid `IntrinsicWidth`/`IntrinsicHeight`; use fixed height or `ConstrainedBox`:

```dart
// EXPENSIVE — double layout pass
IntrinsicHeight(child: Row(children: [/* many children */]))

// BETTER — fixed height
SizedBox(height: Spacing.s64, child: Row(children: [/* children */]))
```

## Isolates

Move heavy compute off main thread. UI thread render frame <16ms (60fps) or <8ms (120fps).

Use `Isolate.run` for one-shot heavy work:

```dart
final products = await Isolate.run(
  () => switch (jsonDecode(jsonString)) {
    List<Object?> items => [
        for (final item in items)
          ProductModel.fromJson(item as Map<String, dynamic>).toEntity(),
      ],
    _ => throw const FormatException('Expected product list payload'),
  },
);
```

| Task                   | Use Isolate? |
| ---------------------- | ------------ |
| Parse <100 items       | No           |
| Parse 1000+ items      | Yes          |
| Image processing       | Yes          |
| Cryptographic hashing  | Yes          |
| Simple math / File I/O | No           |

Isolate no access `ref`, providers, Flutter widgets. Pass only simple or serializable objects.

## App Size

### --split-debug-info

Strip debug symbols. Cut size 30–50%:

```bash
flutter build apk --split-debug-info=build/debug-info --obfuscate
flutter build ipa --split-debug-info=build/debug-info --obfuscate
```

Keep debug info dir for crash symbolication.

### Tree Shaking

Help Dart compiler drop dead code:

- Import specific files, not barrel export
- Use `show` to import only needed symbols
- Remove unused deps from `pubspec.yaml`

### Deferred Loading

Split big features into separate download unit:

```dart
import 'heavy_feature.dart' deferred as heavy;

Future<void> loadFeature() async {
  await heavy.loadLibrary();
  // Now safe to use heavy.HeavyWidget()
}
```

### Platform-Specific Assets

Exclude assets from platforms not needing:

```yaml
flutter:
  assets:
    - path: assets/logo.png
    - path: assets/web_worker.js
      platforms: [web]
    - path: assets/desktop_icon.png
      platforms: [windows, linux, macos]
```

### Analyze Build Size

```bash
flutter build apk --analyze-size
```

Open output JSON in DevTools > App Size tool for per-package breakdown.

## Accessibility

### Semantics

```dart
Semantics(
  label: l10n.deleteProductSemantics(product.name),
  button: true,
  child: AppIconButton(
    tooltip: l10n.deleteProductTooltip,
    icon: Icons.delete,
    onPressed: () => onDelete(product.id),
  ),
)
```

Hide decorative: `ExcludeSemantics(child: decorativeWidget)`. Tooltips,
semantic labels, form labels, and visible accessibility copy come from
`AppLocalizations`, never hardcoded widget strings.

### Checklist

| Requirement      | Target                                                 |
| ---------------- | ------------------------------------------------------ |
| Tap targets      | Min 48x48 logical pixels                               |
| Contrast ratio   | Min 4.5:1 (text vs background)                         |
| Color dependence | Never rely on color alone                              |
| Screen reader    | Every interactive widget has a localized label/tooltip |
| Scale factors    | UI legible at 200% text scale                          |

Test with TalkBack (Android) + VoiceOver (iOS) on real devices.

## Adaptive & Responsive

### MediaQuery.sizeOf

Use `MediaQuery.sizeOf`, not `MediaQuery.of` — rebuild only on size change. With context extensions (see [extensions/context-ui.md](extensions/context-ui.md)):

```dart
@override
Widget build(BuildContext context) {
  if (context.isExpanded) {
    return const TabletLayout();
  }
  return const PhoneLayout();
}
```

### LayoutBuilder

Use when sizing depend on parent constraints, not full window:

```dart
LayoutBuilder(
  builder: (context, constraints) {
    final crossAxisCount = constraints.maxWidth >= Breakpoints.medium ? 3 : 2;
    return GridView.builder(
      gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
        crossAxisCount: crossAxisCount,
      ),
      itemBuilder: (context, index) => ItemCard(items[index]),
      itemCount: items.length,
    );
  },
)
```

### Breakpoints

Follow Material 3 window size classes:

| Class    | Width   | UI                        |
| -------- | ------- | ------------------------- |
| Compact  | < 600   | Single column, bottom nav |
| Medium   | 600–839 | Two columns, rail nav     |
| Expanded | 840+    | Multi-pane, permanent nav |

Name the thresholds once as tokens; never compare widths to raw numbers:

```dart
// core/theme/breakpoints.dart
abstract final class Breakpoints {
  static const double medium = 600;
  static const double expanded = 840;
}
```

## Build Modes

| Mode    | Use                 | Optimizations                        |
| ------- | ------------------- | ------------------------------------ |
| Debug   | Development         | Hot reload, asserts, no tree shaking |
| Profile | Performance testing | Optimized + profiling                |
| Release | Production          | Full AOT, tree shaking, no asserts   |

Profile in **profile mode**, not debug.

## Impeller

Flutter render engine. Pre-compile shaders at build time, kill shader compile jank. No setup.

| Platform              | Renderer                                                              |
| --------------------- | --------------------------------------------------------------------- |
| iOS                   | Impeller only                                                         |
| Android               | Impeller on API 29+; OpenGL fallback on older devices or without Vulkan |
| macOS, Linux, Windows | Impeller by default since Flutter 3.47                                |
| Web                   | Skia                                                                  |

## Frame Budget

| Display | Budget | Build + Render |
| ------- | ------ | -------------- |
| 60Hz    | 16ms   | 8ms + 8ms      |
| 120Hz   | 8ms    | 4ms + 4ms      |

Frame exceed budget: profile DevTools, check rebuild count, look for intrinsic pass + `saveLayer()`, move heavy work to isolate.

## RepaintBoundary

Wrap only custom paint/chart/map/independent animation subtrees. Do not wrap simple widgets.

```dart
RepaintBoundary(child: ComplexChart(data: chartData))
```

## Preserving Tab State

| Tab host                      | Form                                                                                                                                                           |
| ----------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| App-level tabs                | `StatefulShellRoute.indexedStack` + `goBranch` ([shell tabs](common-patterns/routing-app-shell.md#statefulshellroute-tabs)); hidden branches stay alive and paused |
| Tabs inside one screen        | `TabBarView` + `AutomaticKeepAliveClientMixin`, below                                                                                                          |
| Hand-built `IndexedStack`     | Wrap each child in `TickerMode`, below                                                                                                                         |
| `body: pages[index]`, `switch` | Never: each switch drops the tab's state, and auto-dispose providers fetch again                                                                                                   |

A plain `IndexedStack` keeps hidden children alive but does not pause them: their animations and provider listeners keep running. Riverpod pauses a consumer's subscriptions under `TickerMode(enabled: false)`:

```dart
IndexedStack(
  index: index,
  children: [
    for (final (i, tab) in tabs.indexed)
      TickerMode(enabled: i == index, child: tab),
  ],
)
```

Keep a `TabBarView` tab alive on switch:

```dart
class _ProductTabState extends State<ProductTab>
    with AutomaticKeepAliveClientMixin {
  @override
  bool get wantKeepAlive => true;

  @override
  Widget build(BuildContext context) {
    super.build(context);  // required
    return const ProductGrid();
  }
}
```

## Start Work at Its Trigger

The trigger is the event that causes the work. Start the work there. Never defer it to the next frame with `addPostFrameCallback`, `scheduleFrameCallback` or `endOfFrame`. Never delay it with a zero-delay wait: `scheduleMicrotask`, `Future.microtask`, `Future.delayed(Duration.zero)`, `Timer(Duration.zero)`, `Timer.run` or `await null`. Also refused: a `Future(...)` call that runs the work in a later turn of the event loop, and `await Future.value()` that only yields.

- User action: run the work in the event handler.
- State change: the notifier method that changes state also records that a reaction is due, here as a serial number. A widget that is already mounted reacts with `ref.listen` in `build()` ([UI effects](state-management/async-mutations.md#ui-effects)).

```dart
@Riverpod(keepAlive: true)
class WelcomeNotifier extends _$WelcomeNotifier {
  @override
  WelcomeState build() => const WelcomeState();

  // The sign-in success path calls this.
  void maybeShowWelcomeMessage() {
    if (state.welcomeShown) return;
    state = state.copyWith(
      welcomeShown: true,
      messageSerial: state.messageSerial + 1,
    );
  }
}

class SignInScreen extends ConsumerWidget {
  const SignInScreen({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    ref.listen(
      welcomeProvider.select((state) => state.messageSerial),
      (previous, next) {
        if (previous != next && context.mounted) {
          showWelcomeSnackBar(context, context.l10n);
        }
      },
    );
    return const SignInView();
  }
}
```

This listener belongs to one screen. Use it only when that screen stays on display until the message shows, as `SignInScreen` does while sign-in runs. If the screen can pause or leave first, keep the message in durable state with an event identity, deliver it as the pause boundaries list says, and acknowledge it after it shows ([pause boundaries](state-management-lifecycle.md#pause-projection-and-mode-boundaries)).

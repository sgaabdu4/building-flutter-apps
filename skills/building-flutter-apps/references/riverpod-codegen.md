# Riverpod 3.x Codegen

## Read first

1. Every provider shape uses `@riverpod`/`@Riverpod(keepAlive: true)` codegen. No manual providers.
2. Never import `package:riverpod/legacy.dart` or use banned providers.
3. Generated provider names are SSOT; rename annotated fn/class, then regenerate.
4. No provider-derived caches in `ConsumerState`; use computed providers or build-local values.
5. Keep `keepAlive` for app-wide services/repos/nav-surviving state, not transient UI.

## Trigger

Signals: @riverpod, @Riverpod(keepAlive), Notifier, AsyncNotifier, riverpod_annotation, riverpod_generator

Generate all providers with annotations. Never write providers manually. Never import `package:riverpod/legacy.dart`.

Hard rule: this applies to every provider shape: state, computed value, repository, datasource, service/client, family, future, stream, and notifier. Manual `Provider(...)`, `FutureProvider(...)`, `StreamProvider(...)`, `StateProvider(...)`, `NotifierProvider(...)`, `AsyncNotifierProvider(...)`, `StateNotifierProvider(...)`, and `ChangeNotifierProvider(...)` are banned.

## Setup

```yaml
# pubspec.yaml — see core-stack.md for canonical versions
dependencies:
  flutter_riverpod: <version>
  riverpod_annotation: <version>

dev_dependencies:
  build_runner: <version>
  riverpod_generator: <version>
```

Canonical [analysis_options.yaml](analysis_options.yaml): `flutter_skill_lints` + `riverpod_lint`. Apply [analysis-options.md](analysis-options.md#install) before `dart analyze` (use `dart analyze`, not `flutter analyze` — see [analysis-options.md](analysis-options.md#use-dart-analyze-not-flutter-analyze)).

Every file with providers needs:

```dart
import 'package:riverpod_annotation/riverpod_annotation.dart';

part 'my_file.g.dart';
```

Add `package:flutter_riverpod/flutter_riverpod.dart` only when the file also uses Flutter-side APIs (`ConsumerWidget`, `WidgetRef`, `ProviderScope`) → otherwise `unnecessary_import`: `riverpod_annotation` already exports `Ref`, `AsyncValue`, `ProviderContainer` and the generated-provider bases.

## Generated Provider Names

Riverpod 3.x strip "Notifier" suffix from class-based provider names:

| Class             | Generated Provider |
| ----------------- | ------------------ |
| `CartNotifier`    | `cartProvider`     |
| `ProductNotifier` | `productProvider`  |
| `AuthNotifier`    | `authProvider`     |

Functional providers keep full name:

| Function                 | Generated Provider          |
| ------------------------ | --------------------------- |
| `productRepository(Ref)` | `productRepositoryProvider` |
| `cartTotal(Ref)`         | `cartTotalProvider`         |

Never write `xxxNotifierProvider` — not exist in codegen output.

Never create an alias/manual provider to "simplify" a generated provider. Rename the annotated function/class instead, regenerate `.g.dart`, and update call sites.

## Provider Types

### keepAlive Providers (long-lived)

For repositories, datasources, services, feature notifiers, and computed values whose deps are all keepAlive:

```dart
// Functional provider — returns a value, lives forever
@Riverpod(keepAlive: true)
ProductRepository productRepository(Ref ref) {
  return ProductRepository(
    ref.read(productRemoteDatasourceProvider),
    ref.read(productLocalDatasourceProvider),
  );
}

// Class-based notifier — manages mutable state, lives forever
@Riverpod(keepAlive: true)
class CartNotifier extends _$CartNotifier {
  @override
  CartState build() => const CartState();

  void addItem(Product product) {
    state = state.copyWith(
      items: [...state.items, product],
    );
  }
}

// Computed value — every dep is keepAlive, so it stays keepAlive too
@Riverpod(keepAlive: true)
Money cartTotal(Ref ref) {
  final items = ref.watch(cartProvider.select((s) => s.items));
  return items.fold(.usd(0), (sum, item) => sum + item.price);
}
```

### Auto-dispose Providers (short-lived)

For one-time fetches and computed values with any auto-dispose dep ([lifecycle match](performance.md#keepalive-vs-auto-dispose)):

```dart
// Async fetch — disposes when unused
@riverpod
Future<Product> productDetail(Ref ref, String id) async {
  final repo = ref.read(productRepositoryProvider);
  return repo.fetchById(id);
}
```

### Family Providers (parameterized)

Codegen handle family automatically via function parameters. Family providers default to `@riverpod`; avoid `@Riverpod(keepAlive: true)` with unbounded args.

```dart
// Parameters become family args — no FamilyNotifier needed
@riverpod
Future<List<Product>> productsByCategory(Ref ref, String category) async {
  final repo = ref.read(productRepositoryProvider);
  return repo.fetchByCategory(category);
}

// Users come back to the same key: keep each loaded key for a fixed time, then free it.
// Take the link after the fetch, so a failure is never cached.
@riverpod
Future<Product> cachedProduct(Ref ref, String id) async {
  final product = await ref.read(productRepositoryProvider).fetchById(id);
  if (!ref.mounted) return product;
  final link = ref.keepAlive();
  final timer = Timer(const Duration(minutes: 5), link.close);
  ref.onDispose(timer.cancel);
  return product;
}

// Class-based with parameters
@riverpod
class ProductEditorNotifier extends _$ProductEditorNotifier {
  @override
  Future<ProductFormState> build(String productId) async {
    final product = await ref.read(productRepositoryProvider).fetchById(productId);
    return ProductFormState(name: product.name, price: product.price);
  }
}
```

### Generic Providers (type parameters)

Generated providers support generics:

```dart
@riverpod
T larger<T extends num>(Ref ref, T a, T b) {
  return a >= b ? a : b;
}

// Usage: watch inside build.
class LargerValues extends ConsumerWidget {
  const LargerValues({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final l10n = context.l10n;
    final int integer = ref.watch(largerProvider<int>(2, 3));
    final double decimal = ref.watch(largerProvider<double>(2.5, 3.5));
    return Text(l10n.largerValues(integer, decimal));
  }
}
```

## Provider-Derived UI Data

`ConsumerState` may own lifecycle handles. It must not cache `ref.watch` data.

```dart
// Wrong: provider data copied into State.
class _HistoryCardState extends ConsumerState<HistoryCard> {
  List<Workout> _historyCache = const [];

  @override
  Widget build(BuildContext context) {
    _historyCache = ref.watch(historyProvider);
    return HistoryList(items: _historyCache);
  }
}
```

Use a generated computed provider, or a local `build` value for cheap transforms:

```dart
@riverpod
List<Workout> visibleHistory(Ref ref) =>
    ref.watch(historyProvider).where((item) => item.isVisible).toList();

class HistoryScreen extends ConsumerWidget {
  const HistoryScreen({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final visible = ref.watch(visibleHistoryProvider);
    return HistoryList(items: visible);
  }
}
```

## Unified Ref

Use `Ref` for providers. Do not use `AutoDisposeRef`, `FutureProviderRef`, or generated `ExampleRef`.

```dart
@riverpod
String greeting(Ref ref) => 'Hello';

// NOT: String greeting(GreetingRef ref)
```

`Ref` and `WidgetRef` stay separate. `WidgetRef` for widgets only.

## Automatic Retry

Providers that fail during init retry automatically with exponential backoff (200ms initial, double up to 6.4s).

Customize globally:

```dart
const _maxProviderRetries = 5;

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await Crash.init(
    appRunner: () => runApp(
      ProviderScope(
        retry: (retryCount, error) {
          if (error is ProviderException) return null; // Don't retry dependency failures
          if (retryCount > _maxProviderRetries) return null; // Stop after max retries
          return Duration(seconds: retryCount * 2);
        },
        child: const MyApp(),
      ),
    ),
  );
}
```

Customize per provider:

```dart
@Riverpod(keepAlive: true, retry: myRetryLogic)
Future<Config> appConfig(Ref ref) async {
  return await fetchConfig();
}
```

A provider whose screen shows the error with a retry button, a failed view, turns the automatic retry off. With the default, a failed load stays in the loading state through about ten retries, roughly 38 seconds, and each manual retry starts that delay again. With `noRetry`, the error shows at once.

```dart
// core/providers/no_retry.dart
Duration? noRetry(int _, Object _) => null;

@Riverpod(keepAlive: true, retry: noRetry)
class ProductNotifier extends _$ProductNotifier {
  // ...
}
```

## ProviderException

Provider errors wrap in `ProviderException`. Distinguishes "provider failed" from "dependency of provider failed":

```dart
try {
  ref.watch(failingProvider);
} on ProviderException catch (e) {
  switch (e.exception) {
    case NetworkError():
      // Handle network error
    default:
      rethrow;
  }
}
```

## Mutations (experimental)

> API may change without major version bump.

Mutations track side-effect state (idle, pending, success, error) separately from provider state. Prevent providers from being disposed while side-effect runs.

Mutation = one file-scope (top-level) `final`, not a class member → rebuilds + consumers share one instance. Name = `<verb><Noun>Mutation`. Both are project rules: Riverpod docs also allow a `static final` on a Notifier and name mutations `addTodo` or `addTodoMutation`.

```dart
// features/todos/presentation/screens/add_todo_screen.dart
import 'dart:async';

import 'package:flutter_riverpod/experimental/mutation.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';
import 'package:my_app/core/extensions/extensions.dart';
import 'package:my_app/core/widgets/atoms/app_primary_button.dart';

final addTodoMutation = Mutation<void>(); // experimental API — may change without major bump

class AddTodoScreen extends ConsumerWidget {
  const AddTodoScreen({super.key});

  Future<void> _addTodo(WidgetRef ref) => addTodoMutation.run(ref, (tsx) async {
        // tsx.get keeps the provider alive until mutation completes
        await tsx.get(todoListProvider.notifier).addTodo('New Todo');
      });

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final addTodo = ref.watch(addTodoMutation);
    final l10n = context.l10n;

    return switch (addTodo) {
      MutationIdle() => AppPrimaryButton(
          onPressed: () => unawaited(_addTodo(ref)),
          label: l10n.addTodoSubmit,
        ),
      MutationPending() => const CircularProgressIndicator(),
      MutationError() => AppPrimaryButton(
          onPressed: () => unawaited(_addTodo(ref)),
          label: l10n.addTodoRetry,
        ),
      MutationSuccess() => Text(l10n.addTodoDone),
    };
  }
}
```

Use `tsx.get` instead of `ref.read` inside mutations — keeps provider alive until mutation completes.

`MutationState` exposes convenience flags (`isPending`, `isIdle`, `hasError`, `isSuccess`) for simple checks without full pattern matching.

## Offline Persistence (experimental)

> `persist(...)` (`package:flutter_riverpod/experimental/persist.dart`) +
> `riverpod_sqflite` = published, experimental (breaking changes possible
> without a major version). Default local persistence = Hive CE
> ([hive-persistence.md](hive-persistence.md)) → R10 keeps storage calls in
> local datasources behind repositories. Add `riverpod_sqflite` only when the
> feature accepts the experimental API.

Notifier persistence through the official `riverpod_sqflite` storage:

```dart
@Riverpod(keepAlive: true)
class TodosNotifier extends _$TodosNotifier {
  @override
  Future<List<Todo>> build() async {
    persist(
      ref.watch(storageProvider.future),
      key: StorageKeys.todos,
      encode: jsonEncode,
      decode: TodoListCodec.decode,
    );

    return await fetchTodos();
  }
}
```

```dart
// features/todos/data/models/todo_list_codec.dart — parsing stays in the data layer
abstract final class TodoListCodec {
  static List<Todo> decode(String json) => switch (jsonDecode(json)) {
        final List<Object?> items => [
            for (final item in items)
              switch (item) {
                final Map<String, dynamic> map => Todo.fromJson(map),
                _ => throw const FormatException('Expected todo object'),
              },
          ],
        _ => throw const FormatException('Expected todo list payload'),
      };
}
```

During `await`, persisted value shown. After network response, server state take precedence.

### Persistence Addendum

Keep all points below when using persistence:

Execution order:

1. Choose persistence owner (repo/data or notifier).
2. Define key + cache policy.
3. Choose startup mode (`persist(...)` or `await persist(...).future`).
4. Add in-memory persistence tests.

5. **One owner per feature state**: use repository/data persistence or notifier persistence, never both.
6. **Cache policy**: default retention 2 days; set `StorageOptions(cacheTime: ...)` when needed; use `unsafe_forever` only with cleanup.
7. **Persist keys**: keys must be unique, stable across restarts, include family params.
8. **Versioned reset**: use `StorageOptions(destroyKey: ...)` when cached provider state must be hard-reset after a shape change.
9. **Startup mode**: use `persist(...)` for network-first init, or `await persist(...).future` to hydrate state first.
10. **UI signal**: use `AsyncValue.isFromCache` for cached/offline indicators.
11. **Tests**: override storage with `Storage.inMemory()` in unit/widget tests.
12. **Codegen**: use `@JsonPersist()` when JSON-serializable models available.

## Pause/Resume

Riverpod 3.0 pause providers when listeners not visible:

- Widgets off-screen (based on `TickerMode`) pause their providers
- If provider only used by paused providers, it pauses too
- When provider rebuilds, previous subscriptions stay until rebuild completes

Pause-sensitive composition = [pause boundaries](state-management-lifecycle.md#pause-projection-and-mode-boundaries).

Override pause behavior:

```dart
TickerMode(
  enabled: false, // pause listeners
  child: Consumer(
    builder: (context, ref, child) {
      final value = ref.watch(myProvider); // paused
      return Text(value.toString());
    },
  ),
)
```

## Weak Listeners

Listen without preventing auto-dispose:

```dart
ref.listen(
  anotherProvider,
  weak: true,
  (previous, next) {
    // Provider can still dispose even though we're listening
  },
);
```

## Lifecycle Listeners Return Unsubscribe Functions

```dart
final removeListener = ref.onDispose(() => Crash.log('disposed'));
// Call to remove:
removeListener();
```

## Scoping (codegen only)

Scoped providers declare `dependencies: []` and require override before use:

```dart
@Riverpod(dependencies: [])
Future<int> scopedValue(Ref ref) => throw UnimplementedError();

// Must override before use
ProviderScope(
  overrides: [
    scopedValueProvider.overrideWithValue(const .data(42)),
  ],
  child: const MyWidget(),
)
```

Use `@Dependencies([scopedValue])` on widgets consuming scoped providers. Lint rule catches missing overrides at compile time.

## Backend Client Providers

External SDK clients (HTTP, database, auth, storage) follow **config → client → services** chain. Riverpod providers ARE dependency injection — no factory classes, service locators, or wrapper layers needed.

### Rules

1. Expose SDK types directly as providers; no factory class or service locator → providers already inject and override them.
2. SDK client/service providers that need `Ref`, config reactivity, disposal, overrides, returned data or UI-observed state = `@Riverpod(keepAlive: true)` → one client per app lifetime, disposed once. Plain fire-and-forget SDK facades stay direct and boring; see [services-and-singletons.md](services-and-singletons.md).
3. Stable service/repository/datasource/client/plugin wiring = `ref.read()`. `ref.watch()` = only the provider that intentionally owns reactivity, such as rebuilding a client from a live config provider → an incidental watch rebuilds dependents and discards their state.
4. Read config fields by destructuring (`final BackendConfig(:endpoint, :apiKey) = ...`) → one read names exactly the fields the provider uses.
5. No `ServiceFactory`, `ServiceLocator` or `BackendProvider` class → Riverpod providers replace these patterns entirely.

### Pattern

```dart
// core/providers/backend_providers.dart

/// 1. Config — reads from environment, lives forever
@Riverpod(keepAlive: true)
BackendConfig backendConfig(Ref ref) {
  return .fromEnvironment();
}

/// 2. Client — depends on config, configured once
@Riverpod(keepAlive: true)
HttpClient backendClient(Ref ref) {
  final BackendConfig(:endpoint, :apiKey) = ref.watch(backendConfigProvider);
  return HttpClient()
    ..setEndpoint(endpoint)
    ..setApiKey(apiKey);
}

/// 3. Services — each depends on client, one provider per SDK service
@Riverpod(keepAlive: true)
AuthService authService(Ref ref) {
  return AuthService(ref.read(backendClientProvider));
}

@Riverpod(keepAlive: true)
DatabaseService databaseService(Ref ref) {
  return DatabaseService(ref.read(backendClientProvider));
}

@Riverpod(keepAlive: true)
StorageService storageService(Ref ref) {
  return StorageService(ref.read(backendClientProvider));
}
```

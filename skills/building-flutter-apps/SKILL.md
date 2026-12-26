---
name: building-flutter-apps
description: >-
  Flutter Riverpod app architecture and Windows installer delivery. Use before
  changing a Riverpod Flutter app/package or its Windows desktop
  packaging/update pipeline; skip non-Riverpod stacks and pure-Dart work.
license: MIT
metadata:
  author: sgaabdu4
  version: "6.0.0"
---

This skill wins over general Flutter advice, public docs and older code of the project.

## Always

- `flutter_skill_lints` and `riverpod_lint` are wired and `dart analyze --fatal-infos` is clean: edited files while you work, the whole package once at the end, with [Dart Decimate](references/dart-decimate.md). A lint names its own repair.
- Providers come from `@riverpod`. State and entities are sealed Freezed classes, one in a file.
- After each `await`: `ref.mounted` in a notifier, `context.mounted` in a widget; in `finally` as `if (ref.mounted) {…}`, never a `return`.
- A widget draws plain inputs and calls back. Screens and notifiers own navigation, workflow and saving; storage and network calls sit in a datasource behind a repository.
- Text that a user reads or hears comes from `AppLocalizations`.
- A missing value is `null`, never an empty string, `false` or 0. No `value!`. A value with a meaning is a Value Object.
- Work starts at the event that causes it, never after a frame or a zero delay.
- After a write that the server changes, orders or deletes, fetch the saved data again.
- `Crash` in an example counts only when the app already reports errors. Else add no provider and no wrapper.

## Progressive Disclosure Gate

Before code, read only the narrowest row, or the rows that together fit the task. The rules are at the top of each page. `common-patterns` only when no other row fits.

## Trigger Map

| Touching | Read |
|---|---|
| New app, `main.dart`, `ProviderScope`, startup shell | [setup](references/setup.md) + [architecture](references/architecture.md) + [app shell](references/common-patterns/routing-app-shell.md) |
| Set up this skill, lints, Git pre-push, scanners | [setup](references/setup.md) |
| Shape of a notifier, `build()`, loading, `AsyncValue`, paused routes, error reset, cleanup | [notifier](references/state-management/notifier-structure.md) + [lifecycle](references/state-management-lifecycle.md) |
| A mutation, `ref.read`/`watch`/`listen`, cancel, optimistic update, crash after an `await` | [mutations](references/state-management/async-mutations.md) + [lifecycle](references/state-management-lifecycle.md) |
| Provider declaration, family, `keepAlive`, `Mutation` (experimental) | [codegen](references/riverpod-codegen.md) |
| Freezed, union, `fromJson`, `copyWith`, `build.yaml` | [freezed](references/freezed-sealed.md) |
| Repository, datasource, layers, model to entity | [architecture](references/architecture.md) |
| Money, distance, email, slug or an ID as a raw type | [value objects](references/value-objects.md) |
| Typed route, redirect, deep link, custom scheme, cold start, missing item of a route | [app shell](references/common-patterns/routing-app-shell.md) + [deep links](references/deep-linking.md) |
| Wizard, guarded next step, route parameters | [navigation flow](references/common-patterns/navigation-flow.md) |
| Dialog, sheet, snapshot, dismiss then route | [modals](references/common-patterns/modals-navigation.md) + [lifecycle](references/state-management-lifecycle.md) |
| HTTP, remote function, long job and check of its result | [networking](references/networking.md) + [debounce and batch](references/common-patterns/debounce-gate-batch.md) |
| Input on each key, slider or scroll, saving a whole list, reset that keeps marks, `WebView` or player in `build` | [debounce and batch](references/common-patterns/debounce-gate-batch.md) |
| Pages, search, forms, pull to refresh | [lists and forms](references/common-patterns/lists-forms-workflows.md) + [mutations](references/state-management/async-mutations.md) |
| Pull of changes only, sync dates, merge | [delta sync](references/common-patterns/delta-sync.md) |
| Atoms to organisms, design tokens, `core/widgets/` | [atomic design](references/atomic-design.md) |
| A reusable widget that owns state, pages or providers | [presentation widgets](references/presentation-widgets.md) |
| Tooltip, semantics, tap size, contrast, text size | [accessibility](references/atomic-design/accessibility.md) + [optimizations](references/flutter-optimizations.md) |
| Slow build, `.select()`, long lists | [performance](references/performance.md) + [optimizations](references/flutter-optimizations.md) |
| Overflow, unbounded height, `Expanded` or `Positioned` in the wrong place | [layout](references/layout-diagnostics.md) |
| ARB, plural, locale | [localization](references/localization.md) |
| Hive, `TypeAdapter`, TypeId, migration | [hive](references/hive-persistence.md) |
| Crashlytics, FirebaseCrashlytics, Sentry, symbols | [error-reporting.md](references/error-reporting.md) |
| Service, singleton, `unawaited()` | [services](references/services-and-singletons.md) |
| The same behavior in two classes, retry | [mixins](references/mixins.md) |
| `BuildContext` helper, snackbar, current route | [context](references/extensions/context-ui.md) |
| Format of dates, numbers, text, durations | [formatting](references/extensions/primitive-formatting.md) |
| Lookup in lists, `Debouncer`, validators, `Result` | [collections](references/extensions/collections-helpers.md) |
| Records, extension types, patterns, short constructors, dot shorthand, `@RecordUse` | [dart patterns](references/dart-patterns-records.md) |
| Unit and widget tests, fakes, `AppWidgetKeys` | [testing](references/testing.md) |
| E2E on a device, driver, two actors, proof; a fault only on a device or in release, permissions, a plugin that hangs | [E2E](references/dart-mcp-e2e-testing.md) |
| `@Preview` | [previews](references/widget-previews.md) |
| `analysis_options.yaml`, a plugin that does not run | [analyzer](references/analysis-options.md) + [template](references/analysis_options.yaml) |
| Dead code, copies, cycles | [dart decimate](references/dart-decimate.md) |
| Missing generated files, Xcode, Swift package, local and CI differ | [builds](references/build-reproducibility.md) + [versions](references/core-stack.md) |
| Upgrade of packages, generators or Dart | [versions](references/core-stack.md) |
| Windows package, installer, updater | [installer](references/windows-installer-pipeline.md) + [builds](references/build-reproducibility.md) + [versions](references/core-stack.md); copy from [workflow](assets/windows-installer-workflow.yml), [pubspec](assets/inno-bundle-pubspec.yaml), [uninstall check](assets/inno-uninstall-settlement-sentinel.ps1), [virus scan](assets/defender-installer-scan.ps1) |
| None of these | [common patterns](references/common-patterns.md) |

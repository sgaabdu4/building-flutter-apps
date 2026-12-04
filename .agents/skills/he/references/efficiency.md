# Bulk + async + performance

Apply only to the changed flow, unless the user asks for a wider scan. Derive limits from its actual service/behavior contract; unknown limits remain unverified.

| Flow            | Implementation + meaningful assertion                                                                                                                                                                                                                                        |
| --------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Batches         | Reuse native batching/pagination/streams. Exercise empty, boundary + final partial inputs; assert exact records/order, no loss/duplication + expected calls. Account for payload limits and retries, not only item count.                                                    |
| Fan-out / queue | Bound active + pending work; define overload behavior. Hold workers at a controlled boundary, prove both bounds, then release and verify completion, errors + relevant cancellation/timeout cleanup. A semaphore around eagerly created tasks does not bound pending memory. |
| Repeated I/O    | Assert required query/request counts across representative input sizes, cache states + partial failures. Retries must not duplicate effects or amplify overload.                                                                                                             |
| Scaling         | Name input dimensions + expected time/space growth; inspect repeated scans, copies, sorts + I/O. Assert independently justified operation bounds where feasible; include skewed inputs when relevant.                                                                        |

Use controlled inputs, fake clocks or synchronization instead of sleep-based comparisons. Native pattern lints and timing samples do not prove general Big-O.

Async does not make CPU work parallel; unbounded gathers can worsen resource use.

Independent work: use the bounded-concurrency helper. Dart and Swift use `mapWithConcurrency`; JavaScript and TypeScript use `mapLimit`; Python uses `map_with_concurrency`. Reuse the project's helper and keep its concurrency bound explicit. A raw loop that awaits a join still needs the helper; step width, chunk names and join layout do not exempt it.

C1 only reads a literal 1 at the call. Write ordered work with inOrder. Only the second positional argument is the supported positional bound; an explicit named width takes precedence. Named bounds and inline JavaScript options require a literal one. Inline options must have no top-level spread or duplicate bound key. Identifier widths, computed bounds, computed property keys and options variables remain outside guaranteed coverage.

Dart, two independent calls that are not a loop: add this `waitBoth` helper to the project's helpers if it is missing, then call `final (a, b) = await waitBoth(readA(), readB());`. It throws the original error as soon as one call fails; when both fail, it throws the error that comes first in time. For three calls, add a separate `waitThree` helper of the same form.

```dart
Future<(A, B)> waitBoth<A, B>(Future<A> first, Future<B> second) async {
  await Future.wait<void>([first, second], eagerError: true);
  return (await first, await second);
}
```

Each loop is judged on its own, including loops inside async context managers. A helper body or an outer loop's early exit, sleep or condition update does not exempt a nested loop. Python `async with` waits on context entry and exit even without an explicit body await; task groups from asyncio and anyio also join their tasks. A raw loop containing these waits needs a named helper.

Ordered work: use `inOrder` or `inOrderSteps` with a reason; Python uses `in_order` or `in_order_steps`. Pass a static `reason` string with at least 20 characters and more than one word. Literals, constants and literal concatenations are accepted. Dart and Swift use `reason: "..."`; JavaScript uses `{ reason: "..." }`; Python uses `reason="..."`. Write the reason inline at the helper call; options variables are not supported. State the real order constraint. Keep the helper's loop plain; never hide the order with recursion, streams or comments. When TypeScript or Biome flags `reason` as unused in the project's own `inOrder` or `inOrderSteps` definition, make `void reason;` its first statement (`void _reason;` when it destructures `{ reason: _reason }`).

Dart, ordered steps that return values: `inOrderSteps` returns nothing, so declare `late final A a; late final B b;` first and assign them in the steps: `await inOrderSteps([() async { a = await readA(); }, () async { b = await readB(); }], reason: "...");`.

## Hot paths + data layout

[HE-HOT-PATH](requirements.md#he-hot-path) fails each case below that a pattern can find, in old code too; `python3 .hooks/hard-eng.py hot-paths` lists them. Rewrite each finding as the table says; never hide one by moving the same work where the pattern cannot see it. For a requested scan ("deep scan hot paths", "find every place we ..."), run `python3 .hooks/hard-eng.py hot-paths`, then read the request handlers, jobs and loops that patterns cannot judge. Fix each confirmed case at its owner, one per commit.

| Case             | Do                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Sequential async | Use the bounded-concurrency helper above for independent work. Keep a sequence only when a call needs the previous result, the order is part of the contract, or a rate limit requires it. The rules accept: calls on one session, connection, transaction, cursor, socket, page or dialog; a loop over an async stream; a worker loop; a loop that stops early, updates a value its condition reads, or sleeps between calls.                                               |
| Whole rows       | Select only the columns the caller reads: SQL column lists, Supabase `.select('col1, col2')`, Prisma `select`/`omit`, Drizzle `columns`, Django `.only()`/`.values()`, SQLAlchemy `load_only` or column selects, Appwrite `Query.select`. To change a row, write only its changed columns (`.filter(...).update(...)`, `save(update_fields=...)` after `.only()`, an `UPDATE` statement).                                                                                    |
| RLS auth calls   | Inside Postgres `CREATE POLICY`, wrap `auth.uid()`, `auth.jwt()` and `auth.role()` in `(SELECT ...)` so Postgres caches one InitPlan value per query instead of calling it per row. Index every RLS filter column.                                                                                                                                                                                                                                                           |
| URL parsing      | Parse once at the boundary and pass the parsed object or the part needed. Compare strings when only a prefix or origin check is needed.                                                                                                                                                                                                                                                                                                                                      |
| O(1) lookups     | Build a `Set`/`Map`/`dict`/`HashMap` once before the loop for repeated lookups instead of linear scans (`.find`, `.includes`, `in list`, `.iter().any`) or rebuilding sets/maps on each pass.                                                                                                                                                                                                                                                                                |
| Regex            | Build each constant regex once at module level (top-level or `static` in Dart and Swift; `LazyLock`/`OnceLock` in Rust). A JavaScript `g` or `y` regex keeps `lastIndex`, so build it where it is used.                                                                                                                                                                                                                                                                      |
| JSON columns     | Store each key as a typed column (indexed when queried) and each list as a child table. Keep a large schema-free document in object storage and its key in a column. Migrate in deployable steps: add the column, backfill, switch reads, remove the JSON column.                                                                                                                                                                                                            |
| Caches           | Do not add a cache; find why the work is slow and fix that (query, index, data layout, algorithm). When asked to remove existing caches, redesign the slow path and measure before and after per Optimisation, because removal can raise load on a shared service. HTTP cache headers and CDN rules are delivery contracts.                                                                                                                                                  |
| Data layout      | In hot loops over many records: arrays indexed by dense integer IDs instead of hash maps; indexes instead of object references; a structure of arrays when a loop reads few fields of many records (typed arrays, NumPy, `typed_data`, `ContiguousArray`); bitsets instead of boolean arrays; hot flags packed into spare index bits and fixed-capacity inline storage (Swift `InlineArray`) only when measured. Python, JavaScript and Dart cannot choose stack allocation. |

## Deterministic performance budgets

Prefer deterministic proofs over wall-clock timers. Ranked from least to most CI jitter:

1. Exact counts + scaling ratios: count queries, requests, calls, ops, or allocations, and compare `N` against `10×N` to catch superlinear growth without timing noise.
2. Byte or bundle budgets: assert output size, payload bytes, or bundle bytes against a fixed limit.
3. Process CPU time: measure user + system CPU time (`resource.getrusage(resource.RUSAGE_SELF)` in Python; `process.cpuUsage()` in Node/Bun/Deno) so shared-runner pauses do not flake checks.
4. Wall-clock timing only when wall latency is the contract, with a warmup pass and the minimum of repeated runs.

Every `role: "performance"` gate must be scheduled serially (`parallel: false`). Test-runner reports (`performance-junit`, `performance-dart`, and `performance-xcode`) require at least one passing test, zero failures, and zero skipped tests. Report contracts for cross-language budgets and Swift:

- `performance-budget`: cross-language JSON report with `version: 1` and a nonempty `metrics` array.
  - Each metric object requires a unique nonblank `name`, a supported `unit` (`queries`, `requests`, `ops`, `bytes`, `allocations`, `calls`, `ratio`, `cpu_ms`, or `wall_ms`), and finite non-negative numbers `actual` and `budget` with `actual <= budget`.
  - A metric object may also include scaling checks by setting both `scale_small` (object with positive `n` and non-negative `actual`) and `scale_large` (object with positive `n`, non-negative `actual`, and positive `max_ratio`), with `scale_large.n > scale_small.n`.
  - Scaling fails if `scale_small.actual` is `0` and `scale_large.actual > 0`. Otherwise, the scaling ratio is `1.0` when both `actual` values are `0`, or `scale_large.actual / scale_small.actual` when `scale_small.actual > 0`. That ratio must stay `<= max_ratio`.
  - Both local `check` runs and CI print every failing metric line.
- `performance-xcode`: Swift XCTest summary JSON from `xcrun xcresulttool get test-results summary --path <bundle>`; requires `result == "Passed"`, `passedTests >= 1`, `failedTests == 0`, `skippedTests == 0`, and `expectedFailures == 0`.

### Query and request budgets

Count I/O across `N=10` vs `N=100` inputs and assert an O(1) query or request ceiling to catch sync, async, and lazy-load N+1 queries before they ship:

| Stack          | Capture mechanism                                                                                                             | Assertion                                                                                                           |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| Python         | SQLAlchemy `before_cursor_execute`, Django `assertNumQueries`, `sqlite3.set_trace_callback`, or `httpx.MockTransport` counter | Exact query/request count `<= budget`, with a constant (~1x) ratio across `N=10` vs `N=100` proving O(1) I/O growth |
| JS / TS / Deno | Prisma `$on('query')`, Drizzle custom logger, `bun:sqlite` query wrapper, or `fetch` spy                                      | Exact query/request count `<= budget`, with a constant (~1x) ratio across `N=10` vs `N=100` proving O(1) I/O growth |
| Dart / Flutter | Drift `QueryInterceptor` or HTTP mock client counter                                                                          | Exact query/request count `<= budget`, with a constant (~1x) ratio across `N=10` vs `N=100` proving O(1) I/O growth |

## Optimisation

When the requested outcome is a measured improvement (time, memory, size, cost) or when diagnosing a slow workflow under [HE-SLOWNESS-BUG](requirements.md#he-slowness-bug):

1. Reproduce and profile the real workload before editing. Collect the relevant CPU, memory, query, or size breakdown: `cProfile`/`py-spy`/`tracemalloc`, `bun --cpu-prof`, Dart DevTools/VM timeline, SQL `EXPLAIN (ANALYZE, BUFFERS)`, or Rust `cargo flamegraph`/`samply`. Check the target path's share under Amdahl's law: do not tune a <10% path to chase a 10× goal. The plan names the metric, target, measurement command, and correctness constraints. Include a scaling check (`N` vs `10×N` or operation counts) when removing quadratic work, because tiny fixtures hide O(N²) scaling.
2. Show the measurement detects a known change, then freeze the workload, command, and configuration for the comparison.
3. Record revision, configuration, and repeated samples on both sides, enough that the difference exceeds run-to-run spread. Never run competing measurements on the same constrained CPU, disk, or network.
4. One hypothesis per change: fix the underlying cause (algorithm, query, index, I/O, data layout, allocations, or size) without adding a cache (see Caches above). Measure before and after, prove identical output on real inputs (byte-for-byte or exact contract parity), and run the existing gates. Keep only demonstrated improvements or equally fast simplifications, and revert rejected task-owned changes only.
5. Lock in the improvement with a regression test in `tests/performance/` (or the package's performance suite). Choose the highest-ranked proof under Deterministic performance budgets that fits the requirement: counts, scaling ratios, byte or bundle limits, CPU time, or warmed-up wall latency when wall latency is the contract. Record baseline, samples, and decisions in the plan's Baseline/Verification. Stop at the authorised target or budget, or when further work is unjustified; never weaken a check or shrink the workload to meet a target.

Diagnose surprises and dragging workflows ([HE-SLOWNESS-BUG](requirements.md#he-slowness-bug)) with [troubleshooting](../../research/references/troubleshooting.md); measure any speedup per Optimisation above; prove affected journeys per [testing](testing.md).

## CI + test speed

These advisory patterns reduce wasted time in CI and test runs. No gate enforces them; use a pattern only when timing or review shows avoidable waste.

| Area             | Advisory pattern                                                                                                                                                                                                                                                                                                |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Test + coverage  | When a package's test runner collects coverage directly, combine tests and coverage into one command. Exclude performance folders (`test/performance`, `tests/performance`) from unit test commands when the runner and gate rules allow path filters. Run performance tests in the separate performance suite. |
| Check scripts    | When standalone check scripts (such as API-contract or config checks) share a runtime, run them in one process. Avoid starting a new runtime process for each script file.                                                                                                                                      |
| DOM test setup   | Limit DOM test setup (`happy-dom`, UI library preloads) to DOM and component suites. Plain logic tests then skip DOM startup on every worker.                                                                                                                                                                   |
| Test concurrency | Use serial settings (`concurrency: 1`, `-n 0`) only on folders or tags whose tests share state or resources. Run all other tests in the package in parallel.                                                                                                                                                    |

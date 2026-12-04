# Test design + quality

Apply when designing, changing or reviewing tests, alongside the AGENTS.md Tests rule. Reuse the existing framework, fixtures + suite; tests may follow implementation unless TDD is requested or the change fixes a bug.

| Decision         | Required proof                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Expected result  | Derive from accepted behavior/public contract, independently of the implementation under test. Name precondition + action + observable result; copying the implementation's calculation into the assertion proves neither correct.                                                                                                                                                                                                                                                                        |
| Level            | User journey → E2E at its real entry point, written with the code. Lower-level tests only for logic with many input cases, or a bug reproduction; use the narrowest public seam crossing the behavior's real owner. Agent-written tests that restate the code add cost, not proof.                                                                                                                                                                                                                        |
| Boundary         | Assert return/state, emitted contract, visible result or durable effect. Internal calls/structure alone do not prove behavior; behavior-preserving refactors should retain valid tests.                                                                                                                                                                                                                                                                                                                   |
| Outside services | Keep real collaborators that can expose the failure. Replace a slow, unstable, destructive or unavailable outside service with a fake at its network/process boundary; reuse the project's fake, else build one in its test harness from recorded real responses, never from the code's own assumptions. A fake can share the code's wrong assumption → [HE-REAL-SERVICE-RUN](requirements.md#he-real-service-run). Mock calls are sufficient only when those calls are themselves the required contract. |
| Start-up         | Start the app, server or database once per test worker (session fixture or global setup) and reset state between tests, not once per test file. Shard across machines only when one machine's measured run is too slow.                                                                                                                                                                                                                                                                                   |
| Cases            | Cover relevant boundaries, invalid/empty inputs, denied access, failure/recovery, concurrency + state/time transitions. Use realistic minimal data; isolate mutable state and avoid timing/order-dependent assertions. No mandatory matrix of unrelated cases.                                                                                                                                                                                                                                            |
| Clock + zone     | A test sets the clock and zone it needs inside the test. The tests gate always runs with `TZ=Pacific/Kiritimati` (UTC+14), even when the job sets a zone. Its local date is one day after UTC from 10:00 UTC to midnight, so it finds a date fault only then, and never one seen only in zones behind UTC. Date text goes through one formatting helper pinned by one test: in en-GB, Node prints "Sept" and Bun prints "Sep".                                                                            |
| Regression       | Write the test before the fix, with the expected result from the report or contract, not the fixed code. Show it fails on the original defective behavior for the expected reason, then passes with the fix. Use an available defective revision or existing controlled reproduction; unavailable red evidence remains a stated gap. Setup/compiler/fixture failures are not valid regression proof.                                                                                                      |
| Runtime contract | Compiler/interpreter/runner behavior needs compatible tool execution. Source-text checks establish wiring only. UI/device/API/CLI journey proof → [E2E](../../e2e/SKILL.md).                                                                                                                                                                                                                                                                                                                              |
| Strength         | Coverage, execution, snapshots, existence checks + aggregate counts alone cannot establish the intended behavior. Judge whether a realistic wrong result would fail the assertion; remove duplicate or implementation-coupled proof only within task scope; record each removal in the plan as `Removed test: <path> :: <test name> :: <what still proves it or why it is unneeded>`.                                                                                                                     |
| Printed step     | Code prints a new or changed message that names a step to take, or says what happens next → a test starts in the state that prints that message, then takes the step or reaches the result. No such test, or a test that only checks the message text → finding.                                                                                                                                                                                                                                          |

## Explicit TDD

Apply only when TDD/red-green-refactor is requested. One observable behavior per increment; reuse the scenario's contract + meaningful seam above.

```mermaid
flowchart LR
  B[Next required behavior] --> R[RED: fails for missing / wrong behavior]
  R --> G[GREEN: minimum complete implementation + affected tests pass]
  G --> F[REFACTOR: same behavior + tests pass]
  F -->|Uncovered requirement| B
```

Harness failure → repair harness before accepting RED. Changed requirements → update expected behavior before continuing; do not generalize production code merely to satisfy an artificial test.

## Property-based + stateful testing

- When to use: pure logic, parsers, serializers, validators, pricing or date math, canonicalizers, state machines, and escaped bugs in those areas. Skip thin glue, layout, or single-case CRUD.
- Invariant archetypes:
  - Round-trip: `decode(encode(x)) == x` across all valid inputs.
  - Idempotency: `f(f(x)) == f(x)` for normalizers, formatters, and upserts.
  - Conservation: totals, balances, and item counts stay preserved across transforms.
  - Monotonicity + ordering: sorted outputs stay in order; non-decreasing functions never drop on larger inputs (and non-increasing functions never rise).
  - Oracle equivalence: optimized logic matches a simple reference implementation.
  - Crash-freedom: valid inputs succeed and malformed untrusted inputs return typed errors, never panics or unhandled exceptions.
- Pin counterexamples: when a failing run shrinks to a minimal input, record that counterexample as a permanent `@example` or concrete regression test alongside the property test.
- Stateful model fuzzing: for multi-step workflows, caches, queues, or sync logic, drive random operation sequences against a simple in-memory reference model (`RuleBasedStateMachine`, `fc.modelRun`, or `proptest-state-machine`) and assert state equality after each step.
- Anti-weakening: keep default search budgets and shrinking active. Checks refuse budgets below the minimum, disabled generation or shrinking, zero time limits, and blanket health-check suppression:
  - Hypothesis: `max_examples < 5`, `stateful_step_count < 2`, `phases` empty or missing `generate`/`shrink`, or suppressing all health checks (`deadline=None` and `derandomize=True` stay allowed for CI repeatability).
  - fast-check: `numRuns < 5`, `maxCommands < 2`, `endOnFailure: true`, or zero `interruptAfterTimeLimit`/`skipAllAfterTimeLimit`.
  - Rust: proptest `cases < 5` or zero `max_shrink_iters`/`max_shrink_time`; QuickCheck `.tests(< 5)`.
  - Dart: Glados or kiri_check `numRuns < 5`, `maxExamples < 5`, `shrink: false`, or `maxShrinks: 0`.
- Harvest past bugs: run `python3 .hooks/hard-eng.py bug-audit` to list currently tracked production files touched by past bug-fix commits, ranking files without property-test coverage first. Pass `--since <ref>` to bound history, `--limit N` to cap matched bug-fix commits (default 50), or `--json` for machine-readable output.

## Completion

- Report behavior + test path + repeatable setup + commands + assertions + actual results + material gaps using existing task evidence; no separate ledger or behavior-ID scheme. State unavailable regression or E2E proof explicitly.
- Preserve useful success + failure artifacts (logs, traces, media) per [E2E](../../e2e/SKILL.md#visual-proof-and-completion). Screenshots alone do not prove correctness.
- Mutation tools = JavaScript: Stryker; Python: mutmut on importable modules; Dart: mutation_test. Text mutants are skipped: Stryker excludes string literals, Dart runs with `--exclude-strings`, and Python survivors that only change text or an exception message are dropped.
- Mutation survivors from [pre-push or the mutation command](workflow.md): for each meaningful survivor, add the missing test or explain why it is equivalent, invalid or deferred and its consequence. A score alone is insufficient.
- Run applicable project gates. This guidance supports judgment; passing checks cannot certify test quality.

# Domain-driven design

Apply when business meaning or rules determine the structure. Start with actual use cases, terminology + counterexamples from domain knowledge; unfamiliar vocabulary stays an open question, not an invented model.

| Decision               | Design test                                                                                                                                                                                                                                       |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Shared language        | Do domain experts, code and tests use the same term for the same concept within this context?                                                                                                                                                     |
| Bounded context        | Where do meaning, rules or ownership change? Keep each model coherent; map actual context relationships + translation points with Mermaid when boundaries are involved. A context is not automatically a service or database.                     |
| Entity / value         | Does identity persist through change, or does equality depend on attributes? Model the former as identity-bearing; prefer immutable values for the latter when supported by the domain.                                                           |
| Aggregate              | Which invariants must hold atomically? Choose the smallest consistency boundary that protects them; route changes through its owner and test concurrent/conflicting operations. Do not group an entire object graph merely because tables relate. |
| Cross-context contract | Define exchanged meaning, ownership, permitted consistency delay + failure/retry behavior. Translate differing models instead of forcing one universal entity across contexts.                                                                    |
- Put business policy at its domain owner; keep transport/storage details from dictating the model. Reuse existing seams; a repository interface per entity or a domain-service class per action is not a requirement.
- Simple CRUD can remain simple. DDD alone does not justify microservices, CQRS, event sourcing, an event bus or new layers. Introduce a pattern only for a current domain/consistency need.
- Verify invariants through real use cases, rejected transitions + relevant concurrency/retry failures. A context diagram or renamed class does not prove the rules hold.

## Implicit invariant formalization ladder

Climb only as high as the failure cost justifies. Prefer preventing invalid states by construction (rungs 1–2) over testing or formally proving invariants (rungs 3–4).

| Rung                               | Mechanism                                                                                                                                                         | Use for                                                                                                                    |
| ---------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| 1. Types                           | Newtypes, branded values, tagged unions, non-empty collections                                                                                                    | Make illegal states and invalid inputs unrepresentable at compile or parse time.                                           |
| 2. Database constraints            | `PRIMARY KEY`, `FOREIGN KEY`, `UNIQUE`, `NOT NULL`, `CHECK`, `EXCLUDE`; plus `ENABLE ROW LEVEL SECURITY` and `security_invoker = true` views in Postgres/Supabase | Enforce row identity, column-value, uniqueness, referential, and tenant-isolation invariants at the storage boundary.      |
| 3. Property + stateful model tests | `Hypothesis`, `fast-check`, `proptest`, `glados`, and stateful model runs ([testing](../../he/references/testing.md#property-based--stateful-testing))            | Check algebraic and transition invariants over generated inputs and pin every counterexample.                              |
| 4. Formal provers                  | `Kani`, `CrossHair`, `Quint`, `TLA+`, `Z3`                                                                                                                        | Prove safety invariants or produce concrete counterexamples for high-stakes cores (auth, billing, sync, locking, parsers). |

When project files contain Kani proofs, a CrossHair config or dependency in `pyproject.toml`, Quint specs, or TLA+ (`.tla` and `.cfg`) specs, the full check requires a matching gate in `hard-eng.gates.json`.

Concept references: [Bounded contexts](https://martinfowler.com/bliki/BoundedContext.html) · [Aggregates](https://martinfowler.com/bliki/DDD_Aggregate.html).

# AgentOS architecture and routing experiment

## Execution

FastAPI manages projects, agent definitions, versioned workflow graphs, and runs. The API validates each directed acyclic graph before storage. Starting a run snapshots the graph and its agent configuration, then queues the work in the database. Independent tasks can be claimed by separate workers. A task with dependencies becomes eligible once all of its parents complete. The final result consists of the graph's terminal outputs. Replay submits a new run using the saved snapshot and input.

Runs move from `queued` to `running` and finish as `completed`, `failed`, or `cancelled`. Each task starts `pending`, becomes `running` under a lease, and either completes, enters `retry_wait`, fails, or is cancelled. Workers renew leases during execution. Expired leases can be reclaimed within the attempt and deadline limits. The lease token fences stale workers from finalizing an attempt after a reclaim, cancellation, or deadline.

External calls use at-least-once attempt semantics. A provider can accept a request before its worker dies or loses the response. The database keeps the attempt and marks its cost as uncertain when the lease expires. An eligible retry may call a provider again. Cancellation stops the run's state from advancing and may leave an already dispatched provider request in flight. Durable event history, paginated reads, and server-sent events expose these transitions.

## Budget and routing

The ledger uses integer microdollars. One microdollar is one millionth of a US dollar. Before dispatch, a transaction reserves an estimate under the run's remaining budget so parallel branches cannot reserve the same funds. Metered usage settles the reservation. An unknown outcome retains a conservative charge against the budget. Provider rates and token allowances are configured estimates. If measured usage exceeds a reservation, the ledger records the charge and emits a reservation-overrun event. Provider invoices remain the billing authority.

The worker filters models by budget and time before applying cheapest, strongest, rules-based, or adaptive routing. The adaptive policy uses a regularized LinUCB model with input size, task complexity, and requested quality as context. Production observations are project-scoped and recorded when an agent step has an exact-match reference answer. Retry routing prefers eligible models that have yet to be tried for that task.

## Persistence and trust boundaries

SQLite supports local development with a single database file and serialized write transactions. PostgreSQL supports a shared database across API and worker processes. It uses a transaction-scoped advisory lock to serialize short state changes while task execution proceeds concurrently. That lock is a throughput limit to measure before scaling out.

The tool registry consists of whitespace normalization, word counting, dependency aggregation, JSON parsing, validation, and a text-model invocation step. Model output is data for downstream steps. The gateway sends live requests only through explicitly selected provider adapters with server-side credentials and fixed HTTPS destinations. Authenticated mode scopes access by project and role, stores password and token hashes, and supports bearer-token revocation. Local unauthenticated mode is intended for loopback development. Workflow inputs and results are stored, so database access and backups belong inside the deployment's trust boundary.

## Reproducible experiment

`python -m agentos.benchmark` generates synthetic invoices using seed 42. A simulated model extracts amounts, then a deterministic step sums them. An exact match against the fixture total counts as success. The adaptive policy fits observations from both mock models on 120 training cases. All four policies then run on the same 120 held-out cases with a 1,000-microdollar budget and a 250 ms deadline per workflow. Costs follow the mock rate card and latency follows the configured mock timing. Training observations stay fixed during evaluation.

| Policy | Exact-match rate | Mean cost (microdollars) | p50 / p95 latency (ms) | Failures |
| --- | ---: | ---: | ---: | ---: |
| Cheapest | 70.0% | 9.18 | 46 / 46 | 36 |
| Strongest | 100.0% | 47.85 | 141 / 141 | 0 |
| Rules | 92.5% | 19.08 | 46 / 141 | 9 |
| Adaptive | 100.0% | 41.55 | 141 / 141 | 0 |

The adaptive policy matched the strongest model's exact-match rate and used 13.2% fewer simulated microdollars on this split. The rules policy ran for less than half the adaptive policy's mean cost with nine incorrect totals. This workload evaluates routing and budget accounting under known model behavior. Live-model accuracy, pricing, and latency require a separate experiment.

## Verification scope

Run `python -m unittest discover -s tests -v` for graph validation, dependency joins, atomic reservations, expired-lease recovery and fencing, retries, cancellation, restart persistence, authorization, replay, event streaming, model adapter parsing, benchmark reproducibility, and SDK polling. The PostgreSQL lifecycle test runs when `AGENTOS_TEST_POSTGRES_URL` points to a test database. Provider adapter tests use mocked HTTP responses. The verification scope is local and covers the implementation and its synthetic workload. Deployment availability and end-to-end live provider spend require separate measurement.

# Walkthrough: guarded SQL at every execution boundary

*About 6 minutes. Code references are checked against the repository by
`tests/test_walkthrough_links.py`. Rechecked against `main` at `723d1a0`.*

For the surrounding investigation, see [orchestration and human approval](approval-and-orchestration.md).

## The problem

A language model writes SQL from a user's question. A model can be wrong, and prompt injection can
make it adversarial. The system must therefore guarantee that whatever text arrives, only one bounded,
read-only query runs, and only against the table and columns the user's workspace owns. These
guarantees cannot rest on the prompt.

## The design: three independent layers, the last one inside SQLite

All model-written SQL reaches the database through
[`src/storage/query_executor.py`](../../src/storage/query_executor.py):

1. **Parse, not pattern-match.** `src/storage/query_executor.py::validate_read_query` splits the
   text with `sqlparse` and accepts exactly one statement of type `SELECT`, which covers CTEs. It
   then rejects keywords from `BLOCKED_KEYWORDS`, such as `attach`, `pragma` and `insert`. It
   checks only real keyword tokens, so a `;` or `DROP` inside a string literal or comment is not
   mistaken for a statement (`tests/test_query_executor.py::test_execute_read_query_ignores_keywords_and_semicolons_in_literals`).
2. **Bound the work.** `src/storage/query_executor.py::execute_read_query` wraps the statement in an
   outer `LIMIT` (500 rows by default). It opens the database with `mode=ro`, through the SQLCipher
   connection when the workspace is encrypted, and installs a progress handler that interrupts the
   query at a 5-second deadline
   (`tests/test_query_executor.py::test_execute_read_query_times_out_expensive_query`).
3. **Authorize inside the engine.** `src/storage/query_executor.py::_build_authorizer` registers
   a SQLite authorizer. SQLite consults it for every table and column read and every function call,
   whatever the SQL text looked like. Reads outside the allowlisted table and columns are denied, and
   so is any function not in `ALLOWED_FUNCTIONS`
   (`tests/test_query_executor.py::test_execute_read_query_enforces_table_allowlist`,
   `tests/test_query_executor.py::test_execute_read_query_rejects_unapproved_function`).

The third layer is the one I rely on most. The parser can be wrong about SQL that SQLite accepts,
but the authorizer sees what SQLite actually plans to execute.

## One guard, every caller

The guard is reused, never reimplemented:

| Caller | How it reaches the guard |
|---|---|
| Conversational SQL agent | `src/agents/sql_agent.py::execute_sql` passes the workspace's one table and its columns as the allowlist |
| Independent check of investigation counts | [`src/orchestration/independent_check.py`](../../src/orchestration/independent_check.py) |
| Investigation evidence | [`packages/investigation/evidence.py`](../../packages/investigation/evidence.py) |
| Read-only MCP server | [`apps/mcp/core.py`](../../apps/mcp/core.py) ([ADR 0014](../adr/0014-mcp-server.md)) |
| Offline evaluation environment | [`packages/evaluation/environment.py`](../../packages/evaluation/environment.py) |

A draft the guard rejects is refused outright. So is a draft that times out. A draft that passes
the guard but fails inside SQLite, for example with a syntax error, gets **one** bounded correction:
the error text goes back to the model, and the new draft goes through the same guard
(`src/agents/sql_agent.py::answer_with_sql`). An optional human approval step shows the SQL before
it runs. It uses a LangGraph interrupt that does not survive a restart: a pending approval is marked
rejected
([LangGraph SQL approval](../architecture/langgraph-sql-approval.md)).

## Safe is not the same as correct

A read-only query can still answer the wrong question. For hybrid questions such as "which orders
breach the policy threshold", a model combines document-derived criteria with the question.
`src/orchestration/policy_grounding.py::verify_policy_sql` compares the query's `WHERE` clause with the
policy conditions that were extracted and traced to an excerpt. When there is at least one, every
predicate in that clause must be justified by a cited policy excerpt, by the question itself, or by a
typed system predicate. Anything else is refused as model-only. When there is none, the status is
`not_evaluated`: the query still runs, and the answer says the comparison was not made
([policy-to-SQL verification](../architecture/policy-sql-predicate-verification.md)).

## Evidence

- **MEASURED (scripted).** The offline evaluation gate (`python -m scripts.run_evaluations`) runs
  85 versioned cases in [`evals/v1/baseline.json`](../../evals/v1/baseline.json): 11 text-to-SQL,
  20 hybrid, 5 MCP tool-safety and 4 tenant-isolation cases among them. All pass with a *scripted*
  model, which includes adversarial drafts. The suite proves the guards' reactions. It is not
  evidence of a real model's accuracy.
- **NOT MEASURED.** Real-model SQL accuracy at scale. Five early live runs of one policy question
  are described in [release readiness](../operations/release-readiness.md#live-runs-of-the-fulfillment-escalation-count).
  They gave the right count three times, a wrong one once, and no answer once. That is not a rate.

## Trade-offs and known limitations

- `ALLOWED_FUNCTIONS` is a deliberate subset. Legitimate analytics that need other functions are
  refused, not silently degraded.
- The 500-row cap truncates large answers, and the answer does not say when that happened. Treat a result
  of exactly 500 rows as possibly incomplete.
- The authorizer allows any table when no allowlist is given. Every production caller passes one,
  but the default is open for internal tools, and a stricter default would be safer.
- Predicate verification supports a small grammar: comparisons, `IS [NOT] NULL`, `AND`, `OR` and
  parentheses. A more complex `WHERE` clause in a hybrid answer is refused rather than verified.
- Predicate verification reads only the `WHERE` clause. It does not check selected expressions,
  aggregation, `HAVING`, `LIMIT`, unions or other subqueries, so a query whose filter does not govern
  the result can still be labelled `structurally_verified`.
- The row cap and the five-second deadline bound ordinary queries. They are not reliable against
  hostile SQL.

## What I would do next

- Make the allowlist parameter mandatory, so a new caller cannot forget it.
- Add a property-based test that generates SQL through the parser and authorizer together.
- Measure real-model SQL accuracy with the EVAL-2 harness (#147) before making any accuracy claim.

# Policy-to-SQL predicate verification

Hybrid questions cross a trust boundary: a model turns document-derived policy criteria and a
user question into executable SQL. Read-only SQL validation prevents mutation, but it does not
prove that the query applies the right business filters. The predicate verifier therefore runs
after the read-only guard and before approval or execution.

The check is partial. It compares predicates only when at least one policy predicate survives
extraction, it reads only the `WHERE` clause, and it runs only on the hybrid route. See
[known limitations](#known-limitations) before relying on a status.

## Trust boundaries

| Predicate source | Authority | How it is established |
|---|---|---|
| Policy | Retrieved document | A strict structured-output model is sanitized against a specific redacted excerpt, table field allowlist, operator evidence, literal value, and unit |
| User | Original question | The parsed SQL field and literal must both be explicit in the question; inequalities also require compatible comparison wording |
| System | Application code | A typed `AuthorizedSQLPredicate` is passed by trusted code; model output and request payloads cannot create one |
| Model-only | None | When a policy predicate is available to compare, any remaining `WHERE` predicate is unjustified and causes refusal |

Tenant and workspace ownership are normally enforced before orchestration and by per-workspace
storage, not by model-generated SQL. The explicit system-predicate input exists for deployments
that add a mandatory row-level constraint; tests prove such constraints are distinguishable from
model-added filters.

## Bounded verification algorithm

`src/orchestration/policy_grounding.py` returns `not_evaluated` at once if no source-attributed
predicate is available. Otherwise it uses `sqlparse` to locate the statement's only `WHERE` clause,
wherever it is nested, and build a small boolean expression tree. It supports direct field-to-literal
comparisons, reversed literal comparisons, `IS NULL`, `IS NOT NULL`, `AND`, `OR`, and parentheses.
Numeric literals are compared as decimals, so `0.30` and `0.3` are equivalent without converting units.

The verifier then:

1. builds the required policy expression, including `all`/`any` joins and explicit policy null
   inclusion;
2. checks that expression is a top-level conjunct of that `WHERE` clause;
3. inventories every remaining predicate; and
4. attributes each remainder to the question, a trusted system predicate, or a redundant null
   exclusion required by the policy.

An extra condition joined with `AND` still fails if it has no authority. A required condition under
the wrong `OR` is a `mismatch`. Inside `WHERE`, a negation, a function-wrapped field, arithmetic,
`BETWEEN`, `IN`, a subquery, or another unsupported form returns `unverified`, as does more than one
`WHERE` clause. `mismatch`, `conflicting_evidence`, and `unverified` all route to the existing
document-only fallback before approval or execution. `not_evaluated` does not: the query continues to
approval or execution, and the answer carries a caveat. The application never deletes a condition and
executes rewritten SQL.

## Status meaning

- `structurally_verified`: every policy predicate that survived extraction is in the `WHERE` clause,
  and every other predicate there was attributed. It does not mean that extraction found every policy
  condition, that the `WHERE` clause governs the returned result, or that the query is correct.
- `mismatch`: a policy predicate is missing or structurally wrong, or an extra predicate is
  unjustified.
- `conflicting_evidence`: two source-attributed predicates on the same field and value have opposite
  operators, such as `>= 10` and `< 10`. Ranges that contradict each other with different values are
  not detected.
- `unverified`: the SQL expression is outside the bounded grammar or predicate attribution is
  ambiguous.
- `not_evaluated`: no source-attributed structured predicates were available, so nothing was
  compared. **This status does not block execution.** The SQL runs after the read-only guard and any
  requested approval, and the answer says that semantic correspondence was not evaluated.

The separate investigation gateway is stricter: `EXECUTABLE_POLICY_STATUSES` in
`src/orchestration/tool_gateway.py` allows only `structurally_verified` and `not_applicable`.

The exact internal issue tuple is retained in graph state for deterministic handling and tests.
Telemetry and the API expose only safe statuses, counts, and route-decision facts; they never emit
SQL, questions, literals, document text, prompts, or model output.

## Known limitations

- **Extraction decides what is checked.** A predicate is kept only if the excerpt contains the exact
  column name, the value, a recognised operator phrase, and wording for the unit if one is given.
  Ordinary policy wording can fail that test. If every predicate is dropped, the status is
  `not_evaluated` and the query still runs. If only some are dropped, the rest are compared and the
  status can still be `structurally_verified`.
- **Only `WHERE` is compared.** Selected expressions, aggregation, `HAVING`, `LIMIT`, unions, and
  subqueries outside the `WHERE` clause are not. A query whose policy filter does not govern the
  returned result can therefore still be labelled `structurally_verified`.
- **Only the hybrid route is checked.** If a policy question is routed to `sql`, no policy comparison
  is made.

This checker is deliberately not a SQL theorem prover. It does not prove equivalence across
distributive rewrites, casts, functions, arithmetic, collations, subqueries, aliases derived from
expressions, or dialect-specific operators. User-filter attribution is lexical and conservative;
an implicit or unusually phrased filter can be refused even when a person would understand it.
Those cases should be expressed more explicitly or added through a typed trusted constraint, not
made executable by weakening the verifier.

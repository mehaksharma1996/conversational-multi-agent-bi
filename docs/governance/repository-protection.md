# Repository protection for `main`

`main` is protected by one GitHub repository ruleset. This page records what it enforces, why, how
it was verified, how to detect drift, and how the administrator bypass may be used. Changing the
ruleset needs the owner's explicit approval, and this page changes in the same pull request.

| Item | Value |
|---|---|
| Ruleset | `main-protection`, ID `29259389` |
| Enforcement | `active` |
| Target | `~DEFAULT_BRANCH` (currently `main`); no exclusions |
| Activated | 2026-12-11 06:12:10 UTC, applied by the owner |
| Verified | 2026-12-11, read-only (see [Verification](#verification-methodology)) |
| Other protection | None: this is the only ruleset, and `main` has no classic branch protection |

## What it enforces

**Every change arrives through a pull request.**

- 0 approving reviews are required. A single maintainer cannot approve their own pull request.
  Review is still expected, but approval cannot be a technical gate in this setup.
- Every review conversation must be resolved before merging.
- Stale reviews are not dismissed, and neither code-owner review nor last-push approval is
  required.
- **Merge commits only.** Squash and rebase are refused on `main`, which keeps stacked pull requests
  and their shared commits intact. The repository still allows squash and rebase elsewhere; the
  ruleset is what restricts `main`.

**Required status checks** (all from GitHub Actions, app ID 15368):

- `frontend`
- `quality (ubuntu-latest, 3.12)` and `quality (ubuntu-latest, 3.14)`
- `quality (windows-latest, 3.12)` and `quality (windows-latest, 3.14)`
- `pgvector`
- `containers`
- `streamlit-dev`
- `security`

`benchmarks` (continue-on-error, indicative only) and `Dependabot` report, but are deliberately not
required.

**Strict synchronization.** A pull request branch must be up to date with `main` before it can merge,
so the required checks ran on the code that will land. The checks are also enforced when a branch is
created.

**History protection.** `main` cannot be deleted. Non-fast-forward (force) pushes are blocked.

### Single-maintainer approval settings

GitHub also returns `require_extra_approval_for_unattributed_changes: true`. It is on by default for
new and existing rulesets and is in public preview. It adds one approval to the configured count
when Copilot opens a pull request under its own identity, with no person attributed. GitHub
documents that it has no effect when the ruleset requires zero approvals, so it does not affect
this workflow. It becomes relevant only if the required approvals are raised to one or more **and**
Copilot opens pull requests itself. It is left at GitHub's default.

## Administrator bypass

- **Who and how.** The repository admin role is a bypass actor in `pull_request` mode only. It can
  merge a pull request whose rules fail. It can never push to `main` directly or force-push.
  GitHub records each bypass on the pull request and in Rule insights.
- **Policy.** The bypass is **not** used to merge feature work, and in particular not while
  `security` fails. It is reserved for documented emergencies:
  - a fix for an actively exploitable vulnerability or a broken `main`;
  - a security remediation that strictly reduces known exposure.
- **Procedure.**
  1. Before merging, record on the pull request the reason, the failing rules, the evidence
     (CI run IDs, advisories), and the owner's explicit approval.
  2. Merge as a merge commit through the pull request.
  3. Afterwards, comment with the merge commit and the bypassed rules.
- **Current consequence.** `security` (pip-audit `--strict`) fails on every branch while orjson has
  unpatched advisories ([#243](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/243)).
  Until that is remediated, no pull request can merge without the bypass, and feature pull requests
  wait. No advisory is ignored to make the check pass.

## Verification methodology

The ruleset was verified on 2026-12-11 by read-only API calls. Nothing was created or changed.

1. **Configuration diff.** The live ruleset was compared field by field with the approved
   configuration:
   - name, target, enforcement, and conditions;
   - bypass actors;
   - all four rules and every pull request parameter;
   - all nine checks with their app ID.

   Everything matched. The live ruleset also contains GitHub metadata (IDs, timestamps, links), an
   empty `required_reviewers`, and the default described above.
2. **Effective rules.** `rules/branches/main` returns exactly the four rules, all from ruleset
   29259389.
3. **Check names.** All nine required contexts reported on `main` from app 15368. A check name that
   never reports would block every merge.
4. **No overlap.** The ruleset list contains only this ruleset, and classic branch protection on
   `main` returns 404.
5. **No bypass.** Rule insights showed no rule evaluations or bypasses since activation.

The raw API responses are kept outside the repository.

## Drift verification

Run this after any repository settings change, before a release, and whenever the CI job matrix
changes. It needs only read access. Use Bash; PowerShell mangles the quoting.

```bash
R=repos/mehaksharma1996/conversational-multi-agent-bi
gh api $R/rulesets --jq '[.[] | "\(.id):\(.name):\(.enforcement)"]'
gh api $R/rules/branches/main --jq '[.[] | "\(.type):\(.ruleset_id)"] | sort'
gh api $R/rulesets/29259389 --jq '{name, target, enforcement,
  ref_include: .conditions.ref_name.include, ref_exclude: .conditions.ref_name.exclude,
  bypass: [.bypass_actors[] | [.actor_type, .actor_id, .bypass_mode] | map(tostring) | join(":")],
  rules: [.rules[].type],
  pull_request: (.rules[] | select(.type == "pull_request") | .parameters | {
    required_approving_review_count, required_review_thread_resolution, allowed_merge_methods,
    dismiss_stale_reviews_on_push, require_code_owner_review, require_last_push_approval,
    require_extra_approval_for_unattributed_changes}),
  checks: (.rules[] | select(.type == "required_status_checks") | .parameters | {
    strict: .strict_required_status_checks_policy, do_not_enforce_on_create,
    contexts: [.required_status_checks[] | "\(.context)@\(.integration_id)"]})}'
```

Expected output, in order (the third command's JSON is shown formatted; `gh` prints it on one line
with keys sorted):

```text
["29259389:main-protection:active"]
["deletion:29259389","non_fast_forward:29259389","pull_request:29259389","required_status_checks:29259389"]
```

```json
{
  "bypass": ["RepositoryRole:5:pull_request"],
  "checks": {
    "contexts": [
      "frontend@15368",
      "quality (ubuntu-latest, 3.12)@15368",
      "quality (ubuntu-latest, 3.14)@15368",
      "quality (windows-latest, 3.12)@15368",
      "quality (windows-latest, 3.14)@15368",
      "pgvector@15368",
      "containers@15368",
      "streamlit-dev@15368",
      "security@15368"
    ],
    "do_not_enforce_on_create": false,
    "strict": true
  },
  "enforcement": "active",
  "name": "main-protection",
  "pull_request": {
    "allowed_merge_methods": ["merge"],
    "dismiss_stale_reviews_on_push": false,
    "require_code_owner_review": false,
    "require_extra_approval_for_unattributed_changes": true,
    "require_last_push_approval": false,
    "required_approving_review_count": 0,
    "required_review_thread_resolution": true
  },
  "ref_exclude": [],
  "ref_include": ["~DEFAULT_BRANCH"],
  "rules": ["deletion", "non_fast_forward", "pull_request", "required_status_checks"],
  "target": "branch"
}
```

Also confirm that each required context still appears on a recent `main` commit. A renamed job or
matrix entry never reports, and then every merge waits forever:

```bash
gh api "$R/commits/main/check-runs?per_page=100" --jq '[.check_runs[].name] | unique'
```

Any difference is drift. Report it to the owner; do not "fix" the ruleset without approval.

## Changing the ruleset

- Changes need the owner's explicit approval each time, and are made with
  `gh api -X PUT repos/mehaksharma1996/conversational-multi-agent-bi/rulesets/29259389 --input <file>`.
  Never create a second ruleset, and never disable this one to merge.
- **CI coupling.** The four `quality` names come from the OS × Python matrix in
  `.github/workflows/ci.yml`. A pull request that renames a required job or changes that matrix must
  include the matching ruleset change in its plan. Otherwise `main` waits on a check that never
  runs.
- If the ruleset itself blocks recovery, the owner may correct it with the PUT above. As a last
  resort, set `"enforcement": "disabled"` for the shortest possible time, then restore it. Record
  both changes on the related pull request, and update this page.

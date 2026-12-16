# LangGraph SDK streaming advisory review

Keep [#259](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/259)
open. Both reviewed revisions pin a LangGraph runtime in the advisory range. The SDK pins
include the upstream correction, and the source review found no application call to the
affected streaming path. This assessment gives no blanket exemption for the dependency
combination. Existing scanner and release gates still apply.

## Package applicability and source exposure

The [GitHub advisory for CVE-2026-118667](https://github.com/advisories/GHSA-3fx2-cqw9-xr3c)
lists `langgraph` from 1.2.3 up to but excluding 1.2.14 and `langgraph-sdk` from 0.4.0 up
to but excluding 0.4.6. Both `requirements.lock` and `requirements-streamlit.lock` agree
at each reviewed revision.

| Revision | langgraph | langgraph-sdk |
|---|---|---|
| Main `3a442694617b91bba0a056479164a2d1adcc95da` | 1.2.12, in range | 0.4.6, first patched SDK |
| SEC-2 `b37c57f17589ff1cc2db5ec5c9160519d9019e95` | 1.2.12, in range | 0.4.16, above the fix floor |

Upstream explicitly describes RemoteGraph v3 exposure as conditional on use of an affected
SDK and untrusted streaming identifiers. LangGraph 1.2.14 raises the SDK minimum to 0.4.6.
The [upstream patch](https://github.com/langchain-ai/langgraph/commit/d89c7e100ec6fc1512544d23b0a7c5169699ef3e)
changes the synchronous and asynchronous Python SDK stream modules and adds a test. Inspection
of the local 0.4.6 installation confirmed both modules call `_quote_path_param` for thread and
assistant identifiers. The 0.4.16 finding is based on its lock version and upstream range.

At both revisions the following tracked-source search returned no matches (exit 1).

```sh
git grep -n -E 'langgraph_sdk|RemoteGraph|langgraph\.pregel\.remote|langgraph-sdk|langgraph\.sdk' <revision> -- '*.py' '*.tsx' '*.ts' '*.js'
```

The application uses in-process graphs. Under `src/orchestration/`,
`investigation_checkpoint.py` reads graph snapshots with a strict in-memory saver.
`investigation_execution.py` and `langgraph_orchestrator.py` resume local interrupts.
Static inspection cannot establish what every downstream deployment imports or runs.
Reassess if a remote client, streaming integration or dependency pin changes.

## Prior 1.2.14 regression results

The [original scratch-run report](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/259#issuecomment-7682999023)
records a Windows Python 3.14.3 environment built from the lock plus development tools.
Only LangGraph changed to 1.2.14 with `--no-deps`. SDK 0.4.16, checkpoint 4.2.0 and
prebuilt 1.1.0 remained pinned. The report records a clean `pip check`, **3,072 graph-related
tests passed, zero failed**, and passing offline evaluation gates with the frozen baseline
unchanged. This review did not rerun those checks. The report gives no exact source commit
for the scratch run.

Treat a runtime upgrade as a separate owner decision outside SEC-2. Before integrating it,
verify wheel provenance, repeat the checks on Python 3.12 and Linux, and explicitly check
answered interrupts in `get_state` snapshots and approval resume behavior. The earlier
Windows result covers only the cases exercised there.

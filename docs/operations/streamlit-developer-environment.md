# Optional Streamlit developer environment

Streamlit is the developer-only compatibility UI kept by
[ADR 0011](../adr/0011-streamlit-disposition.md). React/FastAPI is the product. Since 2026-10-20
Streamlit has its own environment, separate from production:

| | Production (`requirements.txt`, `requirements.lock`) | Streamlit developer environment (`requirements-streamlit.txt`, `requirements-streamlit.lock`) |
|---|---|---|
| Contains | The API, analytics, retrieval, reporting, MCP, and dev tools | The production set plus Streamlit and the packages only it needs (`altair`, `itsdangerous`, `pyarrow`, `pydeck`, `watchdog`) |
| Pillow | 13.0.0 (patched) | 13.0.0 (patched); Streamlit 1.68.0 accepts `pillow<14` |
| Image | `Dockerfile.api` (`conversational-bi/api:local`), which fails its build if Streamlit is importable | `Dockerfile.streamlit` (`conversational-bi/streamlit:local`), `streamlit` Compose profile only |
| Scanned by the CI `security` job | Yes (`pip-audit --strict`) | No; audited by hand when the lock changes (below) |

## Exposure (read before using it)

**Pillow.** Until 2026-12-13 this lock kept Pillow 12.3.0, because Streamlit 1.65.0 required
`pillow<13`. On 2026-12-11 `pip-audit` reported 42 distinct advisories against 12.3.0, each fixed
only in 13.0.0 ([#255](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/255)).
Streamlit 1.68.0 accepts `pillow<14`, and the lock now pins Streamlit 1.68.0 and Pillow 13.0.0, the
same Pillow as production.

**Where Pillow is reached.** Uploaded Excel files: openpyxl opens every image embedded in a
chartsheet with Pillow, even in the read-only mode pandas uses.
`tests/test_excel_chartsheet_images.py` reproduces this with a synthetic workbook and fails in any
environment whose Pillow is older than 13; CI's `streamlit-dev` job runs it in this environment.

**Audit of this lock (2026-12-13).** `pip-audit --strict` against `requirements-streamlit.lock` (PyPI
and OSV sources) reports no Pillow or Streamlit advisory. It reports the same findings as the
production lock, which this environment includes: the chromadb advisories excepted in the CI
`security` job, orjson 3.12.0 ([#243](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/243);
the Streamlit charts serialize through the standard-library JSON engine, `src/ui/plotly_charts.py`),
and, from OSV only, CVE-2026-118667 in langgraph 1.2.12 (fixed in 1.2.14). Re-run the audit when the
lock changes; no CI job does it for this lock.

**Use the environment only:**

- for trusted local development, on loopback (the Compose profile binds `127.0.0.1` only);
- with files you trust, never with spreadsheets, images or documents from untrusted sources;
- never with confidential production data, and never in production. This environment is outside
  the scanning and hardening production receives, even with Pillow patched;
- never installed into the main virtual environment or the API image.

To audit the lock from a separate virtual environment:

```powershell
python -m pip install pip-audit
python -m pip_audit --requirement requirements-streamlit.lock --no-deps --disable-pip --strict
```

## Install and run (local)

Use a separate virtual environment, so its Pillow pin never touches the production environment:

```powershell
python -m venv .venv-streamlit
.venv-streamlit\Scripts\Activate.ps1
python -m pip install -r requirements-streamlit.lock
python -m pip check
python -m streamlit run app.py --server.address=127.0.0.1
```

Run its UI tests from that environment (in the production environment they are skipped):

```powershell
python -m scripts.run_pytest --target tests/test_app.py --target tests/test_chat_panel.py --target tests/test_upload_panel.py --target tests/test_streamlit_chart_serialization.py --target tests/test_excel_chartsheet_images.py
```

## Run (container)

```powershell
docker compose --profile streamlit up -d --wait streamlit   # http://127.0.0.1:8501
```

CI's `streamlit-dev` job installs this lock, runs `pip check` and the UI tests, and the `containers`
job builds and starts the profile.

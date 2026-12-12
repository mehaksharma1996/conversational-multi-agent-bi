# Optional Streamlit developer environment

Streamlit is the developer-only compatibility UI kept by
[ADR 0011](../adr/0011-streamlit-disposition.md). React/FastAPI is the product. Since 2026-10-20
Streamlit has its own environment, separate from production:

| | Production (`requirements.txt`, `requirements.lock`) | Streamlit developer environment (`requirements-streamlit.txt`, `requirements-streamlit.lock`) |
|---|---|---|
| Contains | The API, analytics, retrieval, reporting, MCP, and dev tools | The production set plus Streamlit and the packages only it needs (`altair`, `httptools`, `itsdangerous`, `pyarrow`, `pydeck`, `toml`, `watchdog`) |
| Pillow | 13.0.0 (patched) | 12.3.0, with 42 known advisories ([#255](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/255)) |
| Image | `Dockerfile.api` (`conversational-bi/api:local`), which fails its build if Streamlit is importable | `Dockerfile.streamlit` (`conversational-bi/streamlit:local`), `streamlit` Compose profile only |
| Scanned by the CI `security` job | Yes (`pip-audit --strict`) | No; see below |
| Scanned by Trivy | Yes (`api` image) | No; the image is built and started, but not scanned |

## Known exposure (read before using it)

**This environment is not vulnerability-free.**

- **Advisories.** On 2026-12-11, `pip-audit` reported 42 distinct advisories against Pillow
  12.3.0 (102 IDs including aliases). Each is fixed only in Pillow 13.0.0. The full list, the
  sources and the scanner coverage are in
  [#255](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/255).
- **Why this page said nine.** An earlier version, written 2026-10-20, listed nine. The others were
  published later, and no CI job audits this lock, so nothing flagged them. Re-check #255, or run
  `pip-audit` on `requirements-streamlit.lock`, rather than relying on a count written here.
- **The lock is not patched yet.** When this page was first written, every released Streamlit
  required `pillow<13`. Streamlit 1.68.0 (2026-12-01) accepts `pillow<14`, so a patched lock is now
  possible. Upgrading is a separate, reviewed dependency change. Until it lands, the lock stays on
  Streamlit 1.65.0 and Pillow 12.3.0.

**Where Pillow is reached** (from reading the code; not reproduced):

- **Uploaded Excel files.** openpyxl opens images embedded in chartsheets with Pillow, even in the
  read-only mode pandas uses. An untrusted `.xlsx` can therefore reach Pillow's image parsing.
- **PDF reports.** ReportLab reads chart images that the app generates itself.
- **Uploaded PDFs.** pypdf extracts text only.

**Use the environment only:**

- for trusted local development, on loopback (the Compose profile binds `127.0.0.1` only);
- with files you trust, never with spreadsheets, images or documents from untrusted sources;
- never with confidential production data, and never in production. This environment is outside
  the scanning and hardening production receives, even once Pillow is patched;
- never installed into the main virtual environment or the API image.

When the lock moves to a Streamlit release that accepts Pillow 13 or later, regenerate
`requirements-streamlit.lock`, re-run the checks below and audit the new lock. Remove this exposure
section only when that audit is clean.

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
python -m scripts.run_pytest --target tests/test_app.py --target tests/test_chat_panel.py --target tests/test_upload_panel.py
```

## Run (container)

```powershell
docker compose --profile streamlit up -d --wait streamlit   # http://127.0.0.1:8501
```

CI's `streamlit-dev` job installs this lock, runs `pip check` and the UI tests, and the `containers`
job builds and starts the profile.

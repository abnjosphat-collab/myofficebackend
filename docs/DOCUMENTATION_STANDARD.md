# Backend documentation standard

The common documentation policy (Markdown as the single narrative format,
source comments as contract truth, generated reference as disposable,
CI-enforced or it rots) is canonical in the **frontend** repository:
[docs/DOCUMENTATION_STANDARD.md](https://github.com/abnjosphat-collab/myofficefrontend/blob/main/docs/DOCUMENTATION_STANDARD.md)
(frontend repo path: `docs/DOCUMENTATION_STANDARD.md`). Read that first;
this page is the backend supplement.

## Backend supplement

| Layer | Source of truth | How it is validated |
|---|---|---|
| Repository instructions | `AGENTS.md` | First-read constraints and documentation links |
| Architecture and domain rules | Markdown in `docs/` | Strict Sphinx build in CI (below) |
| Python contracts | PEP 257 Google-style docstrings | IDE help and Sphinx autodoc |
| HTTP contracts | FastAPI models and route metadata | OpenAPI, Swagger UI, ReDoc |
| Generated reference | Sphinx + autodoc + Napoleon + MyST | Searchable Python and Markdown documentation |

Markdown remains the narrative source format. Sphinx consumes it through
MyST, so the project does not need parallel `.rst` copies.

- **Strict build (CI-enforced):** `python -m sphinx -b html -W -n --keep-going docs docs/_build/html`
  runs in the `docs` CI job on Python 3.12. Warnings and unresolved
  references fail the build. Every page under `docs/` must be in the
  `index.md` toctree (living pages under Engineering, dated evidence under
  Historical evidence) or the build fails on orphans.
- **Install sequentially:** `pip install -r requirements.txt` then
  `pip install -r requirements-docs.txt`. Resolving both files in one pip
  invocation fails on conflicting `markdown-it-py` pins
  (ResolutionImpossible); sequential installs are the supported path.
- **Docstrings:** document exported modules, classes, functions,
  dependencies and route helpers when callers need business invariants,
  record ownership, transaction boundaries, side effects, or failure modes.
  Cross-references must resolve: cite `fastapi.HTTPException` fully
  qualified; shared-helper type variables are stubbed in `api.md`.
- **No credentials needed:** the build imports the app for autodoc; the
  Supabase/Redis clients degrade to warnings without env vars, exactly as
  in the test job.

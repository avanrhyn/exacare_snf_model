# exacare SNF account graph

A prototype of the skilled nursing data model and enrichment pipeline for exacare ai. It maps every facility to
the operator that buys for it, cross checks the paid source against public CMS data, scores each operator for
fit and intent, and turns ownership and leadership changes into signals routed to the right rep.

**[Live prototype: exacare-snf-graph.pages.dev](https://exacare-snf-graph.pages.dev)**

## Read first

- [GTM engineering strategy](docs/strategy.md): the four initiatives I'd focus on in the first six months, and why
- [Data model and pipeline design](docs/design-writeup.md): entities, enrichment, refresh and cleaning, and signals

## Run it locally

Needs Python 3.9+.

```bash
pip install -r requirements.txt
python pipeline/pipeline.py          # runs every stage in about a second
python -m http.server -d web 8000    # then open http://localhost:8000
```

The pipeline saves every table to `out/snf.db`. CRM ready files land in `out/`, and the explorer reads
`web/data/app.json` (it has to be served, not opened as a file). Add `--live` to pull the current CMS file
instead of the saved snapshot, and run `pytest pipeline/tests` for the tests.

## What's in the repo

| Path | What it is |
|---|---|
| `pipeline/pipeline.py` | The whole pipeline: ingest, clean, resolve, enrich, score, signals, publish |
| `pipeline/tests/` | Unit tests for the matching rules, plus checks on the full run |
| `data/paid_source/` | Sample extract provided for the assignment |
| `data/cms/` | CMS Provider Information snapshot (October 2026 release) |
| `out/` | CRM ready operators and facilities, signals, data quality log, enrichment queue |
| `web/` | Static explorer, deployed on Cloudflare Pages |
| `docs/` | Strategy and design writeup |

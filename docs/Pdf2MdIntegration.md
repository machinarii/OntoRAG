# External pdf2md reference

OntoRAG references [machinarii/pdf2md](https://github.com/machinarii/pdf2md)
through `PDF2MD_REPO_PATH`. It includes only the adapter: no converter source,
Git submodule, or pinned upstream commit is included in OntoRAG. Updates belong
to the separate converter checkout and do not require an OntoRAG commit.

## Setup

Clone outside the OntoRAG repository and configure its location:

```bash
git clone --branch main https://github.com/machinarii/pdf2md /opt/pdf2md
export PDF2MD_REPO_PATH=/opt/pdf2md
# From OntoRAG:
uv sync --extra pdf2md
```

The extra installs PyMuPDF and OCRmyPDF; PyMuPDF's AGPL licensing still applies.
Scanned PDFs need Tesseract and Ghostscript. Legacy office documents need
LibreOffice. Wheels, source distributions and source checkouts all use this same
external-path configuration. Missing or invalid paths make the engine unavailable
and produce setup instructions during routing validation. No automatic network
fetch or self-update runs during ingestion.

For containers, mount the independently maintained checkout and set
`PDF2MD_REPO_PATH` to its container path. Set it in the environment of every
worker that performs conversion.

## Updating the converter

```bash
git -C /opt/pdf2md pull --ff-only origin main
PDF2MD_REPO_PATH=/opt/pdf2md ./scripts/test.sh tests/parser/pdf2md
```

This explicit update avoids a stale OntoRAG-owned snapshot while retaining
operator control over deployed code. Review upstream changes and run the adapter
tests before restarting conversion workers. CI fetches current upstream `main`
into the runner's temporary directory, prints its commit ID, and tests against it.
An upstream breaking change can therefore fail CI instead of silently leaving the
integration pinned to old code. Dependency versions remain governed by OntoRAG's
lockfile; changes to upstream dependencies may require an adapter/dependency update.

## Adapter behavior

OntoRAG keeps text census, OCR backups, parser routing, `.textpack` creation and
native Markdown parsing. `convert.py` launches the external CLI in a separate
process using OntoRAG's Python interpreter. OCR remains managed by OntoRAG and
figure descriptions remain with its VLM role. Conversion has a 600-second timeout
and surfaces upstream errors as document failures.

The small `_worker.py` shim sets the figure rendering default from
`PDF2MD_FIGURE_DPI` (upstream has no corresponding CLI flag), then invokes
upstream's `main()`. This adjustment only affects that conversion process.
The manifest records the upstream-reported version and repository URL. Existing
bundles with matching source hashes remain reusable and retain their original
provenance; updating the external converter does not force reprocessing.

The September 2 intake design and implementation plan describe the original
vendored design. The later pinned-submodule setup is also superseded by this
external-only reference. Older repository guidance mentioning submodule setup
should use the setup above instead.

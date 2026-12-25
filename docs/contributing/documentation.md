# MkDocs Documentation Setup

This project uses **MkDocs with Material theme** for ReadTheDocs documentation.

## 🔒 What is published

Only `docs/` is published. Internal engineering material (plans, policies, investigations, the
archive) lives in the root `project/` directory, outside `docs_dir`, so MkDocs never sees it.

Every page under `docs/` is in the `nav` of `mkdocs.yml`.
`validation.nav.omitted_files: warn` makes the strict build fail on any other page, so an
internal page added under `docs/` by mistake fails CI instead of being published.

## 📦 Local Development

### Install dependencies

```bash
# Using pip
pip install -r docs/requirements.txt

# Or, as CI does, without installing anything into the project environment
uvx --with-requirements docs/requirements.txt mkdocs build --strict
```

### Build documentation

```bash
# Build static site
mkdocs build

# Serve locally (with hot reload)
mkdocs serve
# Visit: http://127.0.0.1:8000
```

### Validate build

```bash
# Build with strict mode (fails on warnings)
mkdocs build --strict

# Check no archive content leaked
grep -r "archive" site/ | grep -v "GLACIER_DEEP_ARCHIVE"
```

## 🚀 ReadTheDocs Setup

1. **Connect Repository**
   - Go to https://readthedocs.org/dashboard/
   - Click "Import a Project"
   - Select `brunolnetto/sagaz`

2. **Configuration**
   - ReadTheDocs will automatically detect `.readthedocs.yml`
   - Build will use `mkdocs.yml` configuration
   - Python 3.12 is used, with `docs/requirements.txt`; the build fails on warnings
     (`fail_on_warning: true`), as the strict build in CI does

3. **Build & Deploy**
   - Push changes to `main` branch
   - ReadTheDocs will auto-build and deploy
   - Documentation will be available at: https://sagaz.readthedocs.io

## ✔️ What CI checks

The `Lint & Format` job of `.github/workflows/quality-gates.yml` runs, on every pull
request:

- `scripts/check_doc_links.py`: every relative link in `README.md`, `docs/`, `project/`
  (except `project/archive/`) and the templates' READMEs under
  `sagaz/deployment/resources/` points to a file that exists;
- `mkdocs build --strict`, with `docs/requirements.txt`: the build Read the Docs runs;
- `scripts/check_feature_matrix.py`: every test the feature matrix and the execution
  guarantees cite exists;
- `scripts/check_release_docs.py`: the feature matrix, the roadmap and the release plan
  name the version in `pyproject.toml`;
- `scripts/check_doc_imports.py`: every `from sagaz... import ...` in `README.md` and
  `docs/` imports.

The unit tests under `tests/unit/docs/` run the tour and example scripts and compare their
output (below).

## ✍️ A tour page, or an example

The pages under `docs/library/tour/` and `docs/library/examples/` show code that runs. The code is a
file, included in the page with its recorded output, and `tests/unit/docs/` runs it:

1. Write the script in `docs/library/tour/code/<name>.py` (or `docs/library/examples/code/`). It must
   run with `python <file>` alone, need no database or broker, and print the same thing
   every time.
2. Record its output: `python docs/library/tour/code/<name>.py > docs/library/tour/code/<name>.out`.
3. Include both in the page:

    ````markdown
    ```python title="<name>.py"
    ;--8<-- "docs/library/tour/code/<name>.py"
    ```

    ```text
    ;--8<-- "docs/library/tour/code/<name>.out"
    ```
    ````

4. Add the page to `nav:` in `mkdocs.yml`, and run `uv run pytest tests/unit/docs`.

Keep a tour script to about twenty lines and one idea. A scenario that combines several
features belongs in `docs/library/examples/`. `docs/library/examples/shipped.md` lists the examples of
`sagaz/examples/`; the test fails when one is added without a row there.

## 📝 Adding New Documentation

1. Create markdown file in the `docs/` domain it belongs to (see below)
2. Add entry to `mkdocs.yml` under `nav:` section
3. Build locally to test: `mkdocs serve`
4. Commit and push

All new features must be documented as part of the same PR (no docs-later pattern).

### Example

```yaml
# In mkdocs.yml
nav:
  - Library:
    - My New Guide: library/my-new-guide.md
```

## 🔄 Migration to Sphinx (Future)

When ready to migrate to Sphinx:

1. Install Sphinx: `pip install sphinx sphinx-rtd-theme`
2. Run: `sphinx-quickstart docs`
3. Convert navigation from `mkdocs.yml` to `conf.py`
4. Update `.readthedocs.yml` to use Sphinx instead of MkDocs
5. Convert markdown extensions to Sphinx equivalents

## 📚 Documentation Structure

A page has one responsibility, and its domain says which:

| Directory | What belongs there |
|-----------|--------------------|
| `docs/library/` | How to do something with Sagaz: the tour, examples, guides to orchestration, choreography, messaging, state and integrations |
| `docs/concepts/` | What the ideas are (a saga, compensation, a pivot, choreography), independent of the API |
| `docs/infrastructure/` | Topology and provisioning: which services a deployment needs and how to deploy them |
| `docs/operations/` | Running and diagnosing a deployment: alerting, observability, analytics, runbooks, performance |
| `docs/architecture/` | How Sagaz is built and why: overview, components, data flow, decisions and ADRs |
| `docs/reference/` | Normative tables: what is exposed, configured or guaranteed |
| `docs/contributing/` | How to work on the repository: branches and commits, testing, documentation |
| `docs/releases/` | The changelog, the roadmap and migration guides |
| `project/` (repository root) | Internal engineering material, not published: plans, policies, investigations, maintenance records, and `project/archive/` for superseded or delivered material |

### Who reads what

| I am a... | Start Here | Then Read |
|-----------|-----------|-----------|
| **New User** | [Quickstart](../library/quickstart.md) | [Configuration](../library/configuration.md) |
| **Developer** | [Architecture](../architecture/overview.md) | [Messaging](../library/messaging/consumer-inbox.md) |
| **Operator** | [Kubernetes Guide](../infrastructure/deployment/kubernetes.md) | [Alerting](../operations/alerting.md) |
| **Architect** | [ADR Index](../architecture/adr/README.md) | [Roadmap](../releases/roadmap.md) |

### File naming

- Lowercase with hyphens, descriptive but concise: `dead-letter-queue.md`, `kubernetes.md`.
- ADRs: `adr-NNN-descriptive-name.md`, where `NNN` is a three-digit number, for example
  `adr-011-cdc-support.md`.

### Adding new ADRs

1. Create file: `docs/architecture/adr/adr-NNN-title.md`
2. Use the ADR template (see [ADR README](../architecture/adr/README.md))
3. Update the ADR index in `architecture/adr/README.md`, and add the page to `nav:`
4. Reference it from the [roadmap](../releases/roadmap.md) if planned for a milestone

### Documentation standards

- **Headers:** one H1 (`#`) per file for the title, H2 (`##`) for major sections, H3
  (`###`) for subsections; H4+ rarely.
- **Code blocks:** always specify the language.
- **Links:** relative paths between pages under `docs/`. A link to a file outside `docs/`
  is an absolute GitHub URL (`https://github.com/brunolnetto/sagaz/blob/develop/...`).

## ✅ What's excluded

- `project/` (repository root) - internal engineering material, outside `docs_dir`

# project/

Internal engineering material for Sagaz: plans, policies, investigations and history. It is **not
published**: the documentation site is built from `docs/` only, and this directory is outside it.

What a user of Sagaz needs belongs in `docs/`, which is canonical. Link to it from here instead of
copying it.

| Directory | Holds |
|---|---|
| `planning/` | The release plan (kept in step with `docs/releases/roadmap.md` by `scripts/check_release_docs.py`) and backlogs |
| `governance/` | Policies (issue and PR rules, enforced by `.github/workflows/gitflow-compliance.yml`) and recorded decisions |
| `engineering/` | How the repository is run: branch protection (applied by `scripts/setup-branch-protection.sh`), and implementation histories such as the observability signals epic |
| `maintenance/` | Records of maintenance work, such as the documentation migration map |
| `archive/` | Superseded or delivered material, kept as written: old docs, CDC design drafts, implementation plans, reports |

Accepted architecture decisions stay in `docs/architecture/adr/`. A proposal that is not accepted
yet may live here until it is.

`scripts/check_doc_links.py` checks the links of every page here except `archive/`.

# Agent Handoff Notes (run3_analyzer_bootstrap)

Purpose: keep this repo self-contained and preserve context across sessions.

Read `README.md` and `docs/TODO.md` before making substantial changes.

Daily log conventions:
- Append dated chapters at the end using header `===== <Mon DD YYYY> | <Title> =====`.
- Keep notes concise and reference repo-relative paths.

## Repo snapshot

- Goal: standalone wrapper repo for `run3_llp_analyzer` compile/run/compare workflows.
- Root entrypoints:
  - `scripts/compile_run3.sh`
  - `scripts/run_run3.sh`
  - `scripts/run_run3_background.sh`
  - `scripts/full_stack.sh`
- Local Python helper:
  - `ntuple2hist/`
- Ignored heavy outputs:
  - `logs/`
  - `artifacts/`
  - `CMSSW_*`
  - `*.root`

## Working rules

- Do not reintroduce dependencies on `../mds-ml` or other sibling repositories.
- Keep defaults configurable through environment variables.
- Update `README.md` when script behavior or defaults change.

===== Apr 14 2026 | Repo extraction from mds-ml =====
Summary:
- Moved `run3_analyzer_scripts` out of `mds-ml` into its own sibling repo under `/home/users/aaportel/projects/run3_analyzer_scripts`.
- Rebased the shell entrypoints on this repo root instead of the former parent checkout.
- Vendored `ntuple2hist/histogram_all.py` so `full_stack.sh` no longer reaches back into `mds-ml`.
- Removed the stale default external baseline histogram JSON path from `full_stack.sh`; baseline input now comes from `FULL_STACK_GROUND_TRUTH_ROOT` or `FULL_STACK_BASELINE_HIST_JSON`.

Artifacts:
- `scripts/compile_run3.sh`
- `scripts/run_run3.sh`
- `scripts/run_run3_background.sh`
- `scripts/full_stack.sh`
- `ntuple2hist/histogram_all.py`
- `README.md`
- `docs/STYLE_GUIDE.md`
- `docs/TODO.md`
- `docs/AGENTS.md`

===== Apr 14 2026 | Repo renamed and layout normalized =====
Summary:
- Renamed the repo directory from `run3_analyzer_scripts` to `run3_analyzer_bootstrap`.
- Moved shell entrypoints into `scripts/`.
- Moved non-README repo markdown files into `docs/`.

Artifacts:
- `README.md`
- `scripts/compile_run3.sh`
- `scripts/run_run3.sh`
- `scripts/run_run3_background.sh`
- `scripts/full_stack.sh`
- `docs/STYLE_GUIDE.md`
- `docs/TODO.md`
- `docs/AGENTS.md`

===== Apr 14 2026 | Full ntuple2hist moved in =====
Summary:
- Merged the remaining `mds-ml/ntuple2hist` contents into this repo.
- Added `ntuple2hist/histogram_all_regions.py` and the example output bundles.
- Resolved the only content conflict in `ntuple2hist/README.md` by keeping the fuller original usage docs and preserving the bootstrap-local setup instructions.

Artifacts:
- `ntuple2hist/README.md`
- `ntuple2hist/histogram_all.py`
- `ntuple2hist/histogram_all_regions.py`
- `ntuple2hist/DY-hists/`
- `ntuple2hist/ggH-hists/`

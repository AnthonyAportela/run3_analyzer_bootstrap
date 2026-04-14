# run3_analyzer_bootstrap

Standalone helper repo for building `run3_llp_analyzer`, running single-file smoke tests, and comparing analyzer output histograms against a fixed baseline.

This repo is independent from `mds-ml`. It keeps its own shell entrypoints, its own vendored histogram helper under `ntuple2hist/`, and its own local `CMSSW_*` area under this repo root.

## Layout

- `scripts/`: shell entrypoints for analyzer bootstrap, smoke runs, and comparison flow.
- `scripts/compile_run3.sh`: create or reuse a local CMSSW area and build the analyzer.
- `scripts/run_run3.sh`: run one signal file from a source list.
- `scripts/run_run3_background.sh`: run one background file from a source list.
- `scripts/full_stack.sh`: compile -> run -> histogram -> compare flow.
- `docs/`: repo metadata and working docs (`AGENTS.md`, `STYLE_GUIDE.md`, `TODO.md`).
- `ntuple2hist/`: full histogram helper suite used by `scripts/full_stack.sh`, including `histogram_all.py`, `histogram_all_regions.py`, and example output bundles.
- `logs/`: stdout/stderr/warning logs from the shell entrypoints.
- `artifacts/`: default location for `full_stack.sh` comparison outputs.

## Quick start

Build the analyzer:

```bash
bash scripts/compile_run3.sh
```

Run one signal file:

```bash
bash scripts/run_run3.sh
```

Run one background file:

```bash
bash scripts/run_run3_background.sh
```

Run the compile/run/compare stack:

```bash
bash scripts/full_stack.sh
```

`scripts/full_stack.sh` needs either:

- a baseline ROOT file at `CMSSW_14_1_0_pre4/src/run3_llp_analyzer/ground_truth.root`, or
- `FULL_STACK_GROUND_TRUTH_ROOT=/absolute/or/repo-relative/path/to/ground_truth.root`, or
- `FULL_STACK_BASELINE_HIST_JSON=/absolute/or/repo-relative/path/to/4_hist_data.json`

## Key environment variables

- `RUN3_CMSSW_VERSION`: CMSSW release directory name. Default: `CMSSW_14_1_0_pre4`
- `RUN3_ANALYZER_DIRNAME`: checkout name inside `CMSSW_*/src`. Default: `run3_llp_analyzer`
- `RUN3_ANALYZER_REPO_URL`: analyzer git remote used by `scripts/compile_run3.sh`
- `RUN3_ANALYZER_BRANCH`: analyzer branch used by `scripts/compile_run3.sh`. Default: `main_redux`
- `RUN3_SOURCE_LIST_FILE`: source list file for `scripts/run_run3.sh` or `scripts/run_run3_background.sh`
- `RUN3_OUTPUT_FILE`: analyzer output ROOT filename or absolute path
- `RUN3_OPTION_NUMBER`: analyzer option number passed through RazorRun
- `RUN3_FORCE_NATIVE=1`: skip the CMSSW container relaunch in `scripts/compile_run3.sh`
- `FULL_STACK_OUTPUT_DIR`: output directory for before/after histogram artifacts
- `FULL_STACK_SAVE_PNG`: `0/1`, `true/false`, `yes/no`, or `on/off`

## Histogram helper setup

`scripts/full_stack.sh` calls `ntuple2hist/histogram_all.py`. If `ntuple2hist/.venv/bin/python` exists, it uses that interpreter first.
The full histogram tooling docs live in `ntuple2hist/README.md`.

```bash
cd ntuple2hist
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

## Notes

- Shell entrypoint logs go under `logs/`.
- Large runtime outputs are ignored by git (`CMSSW_*`, `artifacts/`, `.root`, logs).
- Non-README repo markdown files live under `docs/`.
- The repo was initialized locally with `git init`; add a remote when you are ready to publish it.

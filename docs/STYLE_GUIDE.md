# run3_analyzer_bootstrap Style Guide

## Core rules

- Keep this repo self-contained. Do not add path dependencies on sibling repositories.
- Keep all repo-managed paths relative to this repo root unless a script is explicitly operating inside the analyzer checkout.
- Parameterize machine-specific paths, branch names, and filenames with environment variables instead of editing scripts per host.
- Keep heavy runtime output under `logs/`, `artifacts/`, or `CMSSW_*`, not mixed with tracked source files.

## Shell scripts

- Use `bash` with `set -euo pipefail`.
- Resolve paths once near the top of the script and reuse those variables.
- Prefer explicit environment variables such as `RUN3_CMSSW_VERSION` and `RUN3_ANALYZER_BRANCH` over hard-coded alternatives.
- Keep terminal status output concise; send noisy build output to log files when possible.
- When changing a script default, update `README.md` in the same change.
- Keep shell entrypoints under `scripts/`.

## Python helper code

- Use `pathlib.Path`, type hints, and small functions with single responsibilities.
- Keep command-line behavior documented in `ntuple2hist/README.md`.
- Add dependencies to `ntuple2hist/requirements.txt` when imports change.

## Documentation

- Update `README.md` when entrypoints, defaults, or repo layout changes.
- Append dated handoff notes to `docs/AGENTS.md` using `===== Mon DD YYYY | Title =====`.
- Keep `docs/TODO.md` aligned with actual gaps rather than aspirational backlog.

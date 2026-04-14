# TODO

## Near term

- [ ] Add a preflight script that checks CVMFS, `cmsrel`, `scramv1`, git auth, and ROOT runtime availability before compile/run steps.
- [ ] Add `shellcheck` cleanup for the shell entrypoints and document the expected version.
- [ ] Add a smoke-test script that runs `bash -n` over all shell entrypoints and validates required local files.

## Workflow

- [ ] Add Condor-oriented list chunking and job wrapper scripts for analyzer batch runs.
- [ ] Add a helper for snapshotting baseline ROOT outputs before rebuilds.
- [ ] Make analyzer output naming and storage conventions explicit across signal and background runs.

## Histogram helper

- [ ] Pin and test the Python dependency set in `ntuple2hist/requirements.txt`.
- [ ] Decide whether the example output bundles under `ntuple2hist/*-hists/` should stay in this repo or be regenerated on demand.
- [ ] Add a short fixture-based check for histogram payload comparison logic.

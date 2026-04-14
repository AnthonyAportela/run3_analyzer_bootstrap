# ntuple2hist

Histogram tooling moved from `mds-ml` into `run3_analyzer_bootstrap`.

Small ROOT->histogram helper.
Use a local virtualenv.

## Purpose

- quickly inspect branches and identify the subset that stays useful
- generate comparison-ready histogram artifacts from analyzer outputs

The scripts choose binning and y-scale heuristically and emit machine-readable metadata for follow-up inspection.

## In-place pip environment

From this repo root:

```bash
cd ntuple2hist
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

## `histogram_all.py`

Run the script on one ROOT file:

```bash
python histogram_all.py analyzer_output_mdsnano.root --tree MuonSystem --output-dir hist_outputs
```

Default branch is `cscRechitsDetId` unless you override with `--branches`.

Run on a whole signal-region directory:

```bash
python histogram_all.py /ceph/cms/store/group/mds-ml/raw/ggH/SIGNAL_REGION_NAME \
  --tree MuonSystem \
  --output-dir hist_outputs_ggH_signal_region \
  --workers 128 \
  --step-size "200 MB"
```

Run on multiple inputs at once:

```bash
python histogram_all.py \
  /ceph/cms/store/group/mds-ml/raw/Gun/SIGNAL_REGION_NAME \
  /ceph/cms/store/group/mds-ml/raw/QCD/SIGNAL_REGION_NAME \
  --tree MuonSystem \
  --output-dir hist_outputs_mix \
  --workers 128
```

Keep branch selection limited:

```bash
python histogram_all.py /ceph/cms/store/group/mds-ml/raw/ggH/SIGNAL_REGION_NAME \
  --tree MuonSystem \
  --output-dir hist_outputs_subset \
  --branches cscRechitClusterSize cscRechitClusterTime dtRechitClusterSize \
  --workers 64
```

Skip per-branch PNG files:

```bash
python histogram_all.py analyzer_output_mdsnano.root --tree MuonSystem --output-dir hist_outputs --no-png
```

Quick debug run on only the first N files:

```bash
python histogram_all.py /ceph/cms/store/group/mds-ml/raw/ggH/SIGNAL_REGION_NAME \
  --tree MuonSystem \
  --output-dir hist_outputs_debug \
  --max-files 5 \
  --workers 8
```

Run a bin-aligned before/after comparison:

```bash
python histogram_all.py before.root --tree MuonSystem --output-dir before_out --branches Flag_all nJets
python histogram_all.py after.root --tree MuonSystem --output-dir after_out --branches Flag_all nJets \
  --bins-from-json before_out/4_hist_data.json \
  --compare-json before_out/4_hist_data.json \
  --compare-csv compare.csv \
  --compare-summary compare.txt
```

Outputs include:

- `2_metadata.csv`
- `3_histograms.pdf`
- `4_hist_data.json`
- optional PNGs for each branch
- optional comparison outputs: `5_hist_compare.csv`, `6_hist_compare_summary.txt`

Performance knobs:

- `--workers`: file-chunk workers inside a run
- `--step-size`: uproot iterate step size, default `100 MB`
- `--max-sample-values`: per-branch sample cap, default `200000`
- `--no-recursive`: disable nested directory scan

## `histogram_all_regions.py`

Run everything under `raw/{Gun,QCD,ggH}` with live progress:

```bash
python histogram_all_regions.py \
  --raw-root /ceph/cms/store/group/mds-ml/raw \
  --output-root /ceph/cms/store/group/mds-ml/hists/all_regions \
  --tree ntuples/llp \
  --available-workers 256 \
  --step-size "200 MB" \
  --no-png
```

This also defaults to branch `cscRechitsDetId` unless overridden with `--branches`.
By default it bootstraps bins per region from one ROOT file and reuses those bins for the full run.
Region and worker splitting is automatic by default.

Optional fixed split:

```bash
python histogram_all_regions.py \
  --raw-root /ceph/cms/store/group/mds-ml/raw \
  --output-root /ceph/cms/store/group/mds-ml/hists/all_regions_fixed \
  --tree ntuples/llp \
  --max-concurrent-regions 4 \
  --workers-per-region 32
```

Profile only:

```bash
python histogram_all_regions.py \
  --raw-root /ceph/cms/store/group/mds-ml/raw \
  --output-root /ceph/cms/store/group/mds-ml/hists/all_regions_profile \
  --profile-only
```

Run everything but only selected branches:

```bash
python histogram_all_regions.py \
  --raw-root /ceph/cms/store/group/mds-ml/raw \
  --output-root /ceph/cms/store/group/mds-ml/hists/all_regions_subset \
  --branches cscRechitClusterSize cscRechitClusterTime dtRechitClusterSize
```

Batch splitting knobs:

- `--available-workers`: total worker budget
- `--max-concurrent-regions`: `0` means auto
- `--workers-per-region`: `0` means auto

Batch runner logs per region:

- `0_run.log`
- `0_bootstrap_stdout.log`
- `0_bootstrap_stderr.log`
- `1_stdout.log`
- `2_stderr.log`

Batch profiling artifacts:

- `0_region_profile.csv`
- `0_file_profile.csv`

The `.venv` directory is already gitignored; keep the environment inside this folder for repeatable runs.

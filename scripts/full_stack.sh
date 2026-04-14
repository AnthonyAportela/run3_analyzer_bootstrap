#!/usr/bin/env bash
set -euo pipefail

# If someone invokes this with `sh full_stack.sh`, immediately re-exec in bash.
if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${script_dir}/.." && pwd)"
run3_scripts_dir="${repo_root}/scripts"
cmssw_version="${RUN3_CMSSW_VERSION:-CMSSW_14_1_0_pre4}"
analyzer_dirname="${RUN3_ANALYZER_DIRNAME:-run3_llp_analyzer}"
cmssw_src="${repo_root}/${cmssw_version}/src"
analyzer_dir="${RUN3_ANALYZER_DIR:-${cmssw_src}/${analyzer_dirname}}"

resolve_repo_path() {
  local path="$1"
  if [[ "${path}" = /* ]]; then
    printf '%s\n' "${path}"
  else
    printf '%s\n' "${repo_root}/${path}"
  fi
}

resolve_analyzer_path() {
  local path="$1"
  if [[ "${path}" = /* ]]; then
    printf '%s\n' "${path}"
  else
    printf '%s\n' "${analyzer_dir}/${path}"
  fi
}

analysis_tree="${FULL_STACK_TREE:-MuonSystem}"
run3_output_file="${RUN3_OUTPUT_FILE:-ggH_test_MH-125_MS-15_ctauS-0p1.root}"
after_root="$(resolve_analyzer_path "${run3_output_file}")"

default_ground_truth_root="$(dirname "${after_root}")/ground_truth.root"
ground_truth_root="$(resolve_analyzer_path "${FULL_STACK_GROUND_TRUTH_ROOT:-${default_ground_truth_root}}")"

timestamp="$(date +%Y%m%d_%H%M%S)"
stack_root="$(resolve_repo_path "${FULL_STACK_OUTPUT_DIR:-artifacts/full_stack_${timestamp}}")"
before_dir="${stack_root}/before"
after_dir="${stack_root}/after"
before_hist_json="${before_dir}/4_hist_data.json"
compare_csv="${stack_root}/5_hist_compare.csv"
compare_summary="${stack_root}/6_hist_compare_summary.txt"
similarity_threshold="${FULL_STACK_SIMILARITY_THRESHOLD:-0.99}"
compare_top_n="${FULL_STACK_COMPARE_TOP_N:-10}"
save_png="${FULL_STACK_SAVE_PNG:-0}"
baseline_hist_json_override="${FULL_STACK_BASELINE_HIST_JSON:-}"

hist_python="${repo_root}/ntuple2hist/.venv/bin/python"
if [[ ! -x "${hist_python}" ]]; then
  hist_python="python3"
fi
hist_script="${repo_root}/ntuple2hist/histogram_all.py"
hist_png_args=()
case "${save_png,,}" in
  1|true|yes|on)
    ;;
  0|false|no|off|"")
    hist_png_args+=(--no-png)
    ;;
  *)
    echo "[full_stack][ERROR] Invalid FULL_STACK_SAVE_PNG='${save_png}' (use 0/1, true/false, yes/no, on/off)" >&2
    exit 1
    ;;
esac

if [[ ! -f "${hist_script}" ]]; then
  echo "[full_stack][ERROR] Missing histogram script: ${hist_script}" >&2
  exit 1
fi
mkdir -p "${before_dir}" "${after_dir}"

if [[ -n "${baseline_hist_json_override}" ]]; then
  before_hist_json="$(resolve_repo_path "${baseline_hist_json_override}")"
  if [[ ! -f "${before_hist_json}" ]]; then
    echo "[full_stack][ERROR] Missing baseline histogram JSON override: ${before_hist_json}" >&2
    exit 1
  fi
  echo "[full_stack] 1) Reuse baseline histogram JSON -> ${before_hist_json}"
else
  if [[ ! -f "${ground_truth_root}" ]]; then
    echo "[full_stack][ERROR] Missing immutable baseline ROOT file: ${ground_truth_root}" >&2
    exit 1
  fi
  if [[ "${ground_truth_root}" == "${after_root}" ]]; then
    echo "[full_stack][ERROR] ground_truth_root must differ from analyzer output path" >&2
    exit 1
  fi

  echo "[full_stack] 1) Histogram immutable baseline ROOT -> ${before_dir}"
  "${hist_python}" "${hist_script}" "${ground_truth_root}" "${hist_png_args[@]}" --tree "${analysis_tree}" --output-dir "${before_dir}"

  if [[ ! -f "${before_hist_json}" ]]; then
    echo "[full_stack][ERROR] Missing baseline histogram payload: ${before_hist_json}" >&2
    exit 1
  fi
fi

echo "[full_stack] 2) Compile analyzer"
bash "${run3_scripts_dir}/compile_run3.sh"

echo "[full_stack] 3) Run analyzer"
bash "${run3_scripts_dir}/run_run3.sh"

if [[ ! -f "${after_root}" ]]; then
  echo "[full_stack][ERROR] Missing post-run ROOT file: ${after_root}" >&2
  exit 1
fi

echo "[full_stack] 4) Histogram post-run ROOT -> ${after_dir}"
"${hist_python}" "${hist_script}" "${after_root}" \
  "${hist_png_args[@]}" \
  --tree "${analysis_tree}" \
  --output-dir "${after_dir}" \
  --bins-from-json "${before_hist_json}" \
  --compare-json "${before_hist_json}" \
  --compare-csv "${compare_csv}" \
  --compare-summary "${compare_summary}" \
  --similarity-threshold "${similarity_threshold}" \
  --top-n "${compare_top_n}"

echo "[full_stack] 5) Histogram comparison readout"
if [[ -f "${compare_summary}" ]]; then
  cat "${compare_summary}"
else
  echo "[full_stack][WARN] Comparison summary was not produced: ${compare_summary}" >&2
fi

if [[ ! -f "${compare_csv}" ]]; then
  echo "[full_stack][ERROR] Missing comparison CSV: ${compare_csv}" >&2
  exit 1
fi

branch_mismatch_count="$(awk -F, 'NR>1 && ($2=="missing_reference" || $2=="missing_current"){c++} END{print c+0}' "${compare_csv}")"
bin_mismatch_count="$(awk -F, 'NR>1 && $2=="bin_mismatch"{c++} END{print c+0}' "${compare_csv}")"
invalid_payload_count="$(awk -F, 'NR>1 && $2=="invalid_payload"{c++} END{print c+0}' "${compare_csv}")"

if (( branch_mismatch_count > 0 )); then
  echo "[full_stack][ERROR] Branch set mismatch detected between ground truth and new output (${branch_mismatch_count} branches)." >&2
  awk -F, 'NR>1 && ($2=="missing_reference" || $2=="missing_current"){printf("[full_stack][ERROR]   %s (%s)\n",$1,$2)}' "${compare_csv}" >&2
  exit 1
fi

if (( bin_mismatch_count > 0 || invalid_payload_count > 0 )); then
  echo "[full_stack][ERROR] Histogram comparison payload mismatch detected (bin_mismatch=${bin_mismatch_count}, invalid_payload=${invalid_payload_count})." >&2
  awk -F, 'NR>1 && ($2=="bin_mismatch" || $2=="invalid_payload"){printf("[full_stack][ERROR]   %s (%s)\n",$1,$2)}' "${compare_csv}" >&2
  exit 1
fi

echo "[full_stack] Done"
if [[ -n "${baseline_hist_json_override}" ]]; then
  echo "[full_stack] Ground truth ROOT:   (skipped; using FULL_STACK_BASELINE_HIST_JSON)"
else
  echo "[full_stack] Ground truth ROOT:   ${ground_truth_root}"
fi
echo "[full_stack] Baseline hist JSON: ${before_hist_json}"
echo "[full_stack] New analyzer ROOT:   ${after_root}"
echo "[full_stack] Before histograms: ${before_dir}"
echo "[full_stack] After histograms:  ${after_dir}"
echo "[full_stack] Comparison CSV:   ${compare_csv}"
echo "[full_stack] Comparison text:  ${compare_summary}"

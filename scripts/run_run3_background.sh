#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
script_name="$(basename "${BASH_SOURCE[0]}")"
repo_root="$(cd "${script_dir}/.." && pwd)"
script_relpath="scripts/${script_name}"
log_dir="${repo_root}/logs"
mkdir -p "${log_dir}"
if [ -z "${RUN3RUNNER_IN_CONTAINER:-}" ]; then
  if grep -q 'platform:el8' /etc/os-release 2>/dev/null; then
    exec /cvmfs/cms.cern.ch/common/cmssw-el9 --command-to-run \
      "bash -lc \"export RUN3RUNNER_IN_CONTAINER=1; cd \\\"${repo_root}\\\"; bash \\\"${script_relpath}\\\"\""
  fi
fi

out_log="${log_dir}/run_run3_background.out"
err_log="${log_dir}/run_run3_background.err"
: >"${out_log}"
: >"${err_log}"

exec > >(tee -a "${out_log}") 2> >(tee -a "${err_log}" >&2)

set +u
source /cvmfs/cms.cern.ch/cmsset_default.sh
set -u
export SCRAM_ARCH=el9_amd64_gcc12

cmssw_version="${RUN3_CMSSW_VERSION:-CMSSW_14_1_0_pre4}"
analyzer_dirname="${RUN3_ANALYZER_DIRNAME:-run3_llp_analyzer}"
cmssw_src="${repo_root}/${cmssw_version}/src"
analyzer_dir="${RUN3_ANALYZER_DIR:-${cmssw_src}/${analyzer_dirname}}"

resolve_analyzer_path() {
  local path="$1"
  if [[ "${path}" = /* ]]; then
    printf '%s\n' "${path}"
  else
    printf '%s\n' "${analyzer_dir}/${path}"
  fi
}

default_source_list="lists/MDSNano/v2/MC_Summer24/DYto2Mu_Bin-MLL-50to120_TuneCP5_13p6TeV_powheg-pythia8.txt"
source_list_file="$(resolve_analyzer_path "${RUN3_SOURCE_LIST_FILE:-${default_source_list}}")"
list_file="$(mktemp /tmp/run3_background_first_line_list.XXXXXX.txt)"
output_file="${RUN3_OUTPUT_FILE:-DYto2Mu_test_MLL-50to120.root}"
analysis_name="llp_MuonSystem_CA_mdsnano"
analysis_tag="${RUN3_ANALYSIS_TAG:-Summer24}"
# Background samples do not carry MH/MS/ctauS tags, so keep signalScan disabled.
option_number="${RUN3_OPTION_NUMBER:-0}"
bin_path="${analyzer_dir}/bin/Run${analysis_name}"

cleanup() {
  rm -f "${list_file}"
}
trap cleanup EXIT

if [ ! -x "${bin_path}" ]; then
  echo "Missing ${bin_path}. Compile first (compile_run3.sh)." 1>&2
  exit 1
fi

if [ ! -f "${source_list_file}" ]; then
  echo "Missing source list file: ${source_list_file}" 1>&2
  exit 1
fi

head -n 1 "${source_list_file}" > "${list_file}"
if [ ! -s "${list_file}" ]; then
  echo "Source list file is empty: ${source_list_file}" 1>&2
  exit 1
fi
echo "Testing with source file: $(cat "${list_file}")"
echo "RazorRun option number: ${option_number}"

cd "${cmssw_src}"
eval "$(scramv1 runtime -sh)"
source /cvmfs/cms.cern.ch/el9_amd64_gcc12/lcg/root/6.30.07-024df6516c17fd2edef848a927a788f1/bin/thisroot.sh

cd "${analyzer_dir}"


# RazorRun passes options to Run${analysis_name}:
# -d/--isData, -f=/--outputFile=, -n=/--optionNumber=, -l=/--optionLabel=
bash RazorRun "${list_file}" "${analysis_name}" -d="no" -f="${output_file}" -l="${analysis_tag}" -n="${option_number}"

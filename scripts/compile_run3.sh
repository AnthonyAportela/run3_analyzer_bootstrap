#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
script_name="$(basename "${BASH_SOURCE[0]}")"
repo_root="$(cd "${script_dir}/.." && pwd)"
script_relpath="scripts/${script_name}"
log_dir="${repo_root}/logs"
mkdir -p "${log_dir}"
container_launcher="/cvmfs/cms.cern.ch/common/cmssw-el9"
if [ -z "${RUN3RUNNER_IN_CONTAINER:-}" ]; then
  if [ "${RUN3_FORCE_NATIVE:-0}" = "1" ]; then
    echo "[INFO] RUN3_FORCE_NATIVE=1; running natively on host."
  else
    if [ ! -x "${container_launcher}" ]; then
      echo "[ERROR] Missing container launcher: ${container_launcher}" >&2
      echo "[ERROR] Set RUN3_FORCE_NATIVE=1 to skip container relaunch." >&2
      exit 1
    fi
    echo "[INFO] Relaunching inside el9 CMSSW container..."
    exec "${container_launcher}" --command-to-run \
      "bash -lc \"export RUN3RUNNER_IN_CONTAINER=1; cd \\\"${repo_root}\\\"; bash \\\"${script_relpath}\\\"\""
  fi
fi

out_log="${log_dir}/compile_run3.out"
wrn_log="${log_dir}/compile_run3.wrn"
err_log="${log_dir}/compile_run3.err"
stderr_tmp="$(mktemp "${log_dir}/compile_run3.stderr.XXXXXX")"

: >"${out_log}"
: >"${wrn_log}"
: >"${err_log}"

split_stderr_logs() {
  if [ -s "${stderr_tmp}" ]; then
    grep -i 'warning' "${stderr_tmp}" > "${wrn_log}" || true
    grep -iv 'warning' "${stderr_tmp}" > "${err_log}" || true
  else
    : >"${wrn_log}"
    : >"${err_log}"
  fi
}

finalize_logs() {
  local status=$?
  split_stderr_logs
  rm -f "${stderr_tmp}"
  return "${status}"
}

trap 'finalize_logs' EXIT

exec 3>&1
exec 1>>"${out_log}" \
  2> >(tee -a "${stderr_tmp}" >> "${out_log}")

step() {
  local stamp line
  stamp="$(date +'%F %T')"
  line="[$stamp] $1"
  printf '%s\n' "${line}" >> "${out_log}"
  if [ -w /dev/tty ]; then
    printf '%s\n' "${line}" > /dev/tty
  else
    printf '%s\n' "${line}" >&3
  fi
}

step "Initializing CMSSW environment"

set +u
source /cvmfs/cms.cern.ch/cmsset_default.sh
set -u
export SCRAM_ARCH=el9_amd64_gcc12

cmssw_version="${RUN3_CMSSW_VERSION:-CMSSW_14_1_0_pre4}"
cmssw_src="${repo_root}/${cmssw_version}/src"
analyzer_dirname="${RUN3_ANALYZER_DIRNAME:-run3_llp_analyzer}"
analyzer_repo_url="${RUN3_ANALYZER_REPO_URL:-git@github.com:cms-lpc-llp/run3_llp_analyzer.git}"
analyzer_branch="${RUN3_ANALYZER_BRANCH:-main_redux}"

if [ ! -d "${cmssw_src}" ]; then
  step "Creating ${cmssw_version}"
  cd "${repo_root}"
  cmsrel "${cmssw_version}"
fi
cd "${cmssw_src}"

step "Activating runtime and ROOT"
eval "$(scramv1 runtime -sh)"
source /cvmfs/cms.cern.ch/el9_amd64_gcc12/lcg/root/6.30.07-024df6516c17fd2edef848a927a788f1/bin/thisroot.sh

if [ -d "${analyzer_dirname}" ] && [ ! -d "${analyzer_dirname}/.git" ]; then
  echo "[ERROR] ${analyzer_dirname} exists but is not a git checkout (.git missing)." >&2
  echo "[ERROR] Remove or rename ${analyzer_dirname}, then rerun ${script_name}." >&2
  exit 1
fi

if [ ! -d "${analyzer_dirname}" ]; then
  step "Cloning ${analyzer_dirname} on branch ${analyzer_branch}"
  git clone --branch "${analyzer_branch}" "${analyzer_repo_url}" "${analyzer_dirname}"
  cd "${analyzer_dirname}"
else
  cd "${analyzer_dirname}"
  if git show-ref --verify --quiet "refs/heads/${analyzer_branch}"; then
    step "Checking out existing local branch ${analyzer_branch}"
    git checkout "${analyzer_branch}"
  else
    step "Creating local branch ${analyzer_branch} from origin/${analyzer_branch}"
    git checkout -b "${analyzer_branch}" "origin/${analyzer_branch}"
  fi
  step "Using existing local clone (no pull)"
fi

step "Running make clean"
make clean

# parallel build (dependency ordering is handled in the analyzer Makefile)
if command -v nproc >/dev/null 2>&1; then
  default_jobs="$(nproc)"
else
  default_jobs=8
fi
jobs="${RUN3_MAKE_JOBS:-${default_jobs}}"

case "${jobs}" in
  ''|*[!0-9]*)
    echo "[ERROR] RUN3_MAKE_JOBS must be a positive integer (got '${jobs}')." >&2
    exit 1
    ;;
  0)
    echo "[ERROR] RUN3_MAKE_JOBS must be greater than zero." >&2
    exit 1
    ;;
esac

step "Compiling/linking with make -s -j${jobs} all"
step "Progress tracked in ${out_log}"
if make -s -j"${jobs}" all; then
  step "Build succeeded"
  exit 0
else
  step "Build failed; see ${err_log} and ${wrn_log}"
  exit 1
fi

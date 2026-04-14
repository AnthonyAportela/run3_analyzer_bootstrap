"""
Batch runner for ntuple2hist over all sample/signal-region directories.

Discovers signal-region directories under raw sample roots (e.g. raw/Gun, raw/QCD, raw/ggH),
then invokes histogram_all.py for each region.
"""

import argparse
import csv
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Dict, List, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed


DEFAULT_RAW_ROOT = "/ceph/cms/store/group/mds-ml/raw"
DEFAULT_SAMPLES = ["Gun", "QCD", "ggH"]
DEFAULT_STEP_SIZE = "100 MB"
DEFAULT_MAX_SAMPLE_VALUES = 200000
DEFAULT_BRANCHES = ["cscRechitsDetId"]
DEFAULT_HIST_JSON = "4_hist_data.json"


def build_progress_line(
    completed: int, total: int, n_ok: int, n_failed: int, start_time: float
) -> str:
    total = max(1, int(total))
    ratio = min(1.0, max(0.0, float(completed) / float(total)))
    width = 40
    filled = int(round(width * ratio))
    bar = "#" * filled + "-" * (width - filled)
    elapsed = max(0.0, time.time() - start_time)
    rate = float(completed) / elapsed if elapsed > 0.0 else 0.0
    if rate > 0.0:
        eta = float(total - completed) / rate
    else:
        eta = float("inf")
    eta_str = "{:.1f}s".format(eta) if math.isfinite(eta) else "--"
    return "[{}] {}/{} ok={} failed={} elapsed={:.1f}s eta={}".format(
        bar, completed, total, n_ok, n_failed, elapsed, eta_str
    )


def task_file_count(task: Dict[str, str]) -> int:
    try:
        return max(1, int(task.get("file_count", "1") or 1))
    except (TypeError, ValueError):
        return 1


def task_total_size(task: Dict[str, str]) -> int:
    try:
        size = int(task.get("total_size_bytes", "0") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return task_file_count(task)
    return size


def choose_region_limit(
    tasks: List[Dict[str, str]], available_workers: int, requested_limit: int
) -> int:
    """Auto-pick concurrent regions using worker budget and file-count scale."""
    n_tasks = len(tasks)
    if n_tasks <= 0:
        return 0
    available_workers = max(1, int(available_workers))
    if requested_limit > 0:
        return max(1, min(int(requested_limit), n_tasks, available_workers))

    file_counts = [task_file_count(task) for task in tasks]
    size_weights = [task_total_size(task) for task in tasks]
    median_files = int(statistics.median(file_counts)) if file_counts else 1
    median_weight = int(statistics.median(size_weights)) if size_weights else 1
    # If regions are large, prefer fewer concurrent regions with more workers each.
    size_scale = 1 if median_weight <= 0 else max(1, int(round(math.log10(median_weight))))
    target_workers_per_region = max(1, min(16, max(median_files // 8, size_scale)))
    region_limit = max(1, available_workers // target_workers_per_region)
    return max(1, min(region_limit, n_tasks, available_workers))


def allocate_workers_for_wave(
    wave_tasks: List[Dict[str, str]], available_workers: int, fixed_workers: int
) -> List[int]:
    """Allocate per-region workers for one concurrent wave."""
    available_workers = max(1, int(available_workers))
    if not wave_tasks:
        return []

    capacities = [task_file_count(task) for task in wave_tasks]
    weights = [task_total_size(task) for task in wave_tasks]
    n = len(wave_tasks)
    if n > available_workers:
        raise ValueError(
            "wave size {} exceeds available workers {}".format(n, available_workers)
        )

    if fixed_workers > 0:
        alloc = [max(1, min(cap, int(fixed_workers))) for cap in capacities]
    else:
        total_weight = float(sum(weights))
        alloc = []
        for cap, w in zip(capacities, weights):
            if total_weight <= 0:
                guess = 1
            else:
                guess = int(math.floor(available_workers * (float(w) / total_weight)))
            alloc.append(max(1, min(cap, guess)))

    # Ensure total allocation does not exceed budget.
    total_alloc = sum(alloc)
    while total_alloc > available_workers:
        # Reduce the currently largest allocation where possible.
        idx = max(range(len(alloc)), key=lambda i: alloc[i])
        if alloc[idx] <= 1:
            break
        alloc[idx] -= 1
        total_alloc -= 1

    # Distribute leftover to regions with remaining file capacity.
    leftover = max(0, available_workers - total_alloc)
    while leftover > 0:
        candidates = [i for i, (a, cap) in enumerate(zip(alloc, capacities)) if a < cap]
        if not candidates:
            break
        # Prefer largest regions first.
        idx = max(candidates, key=lambda i: capacities[i] - alloc[i])
        alloc[idx] += 1
        leftover -= 1

    return alloc


def build_task_waves(
    tasks: List[Dict[str, str]], region_limit: int
) -> List[List[Dict[str, str]]]:
    """Group tasks into concurrent waves, heavy regions first."""
    if region_limit <= 0:
        return []
    sorted_tasks = sorted(tasks, key=lambda t: task_total_size(t), reverse=True)
    return [
        sorted_tasks[i : i + region_limit] for i in range(0, len(sorted_tasks), region_limit)
    ]


def has_root_file(path: Path) -> bool:
    for _ in path.rglob("*.root"):
        return True
    return False


def discover_regions(sample_dir: Path) -> List[Path]:
    """Return signal-region directories for a sample root."""
    if not sample_dir.exists():
        return []
    if not sample_dir.is_dir():
        return []

    regions: List[Path] = []
    children = sorted([p for p in sample_dir.iterdir() if p.is_dir()])
    for child in children:
        if has_root_file(child):
            regions.append(child)

    # Fallback: if no child region dirs, treat sample root itself as one region.
    if not regions and has_root_file(sample_dir):
        regions.append(sample_dir)

    return regions


def sanitize_region_name(sample_dir: Path, region_dir: Path) -> str:
    if region_dir == sample_dir:
        return "all"
    return region_dir.name


def build_tasks(
    raw_root: Path,
    samples: List[str],
    region_pattern: str,
    max_regions: int,
    output_root: Path,
) -> List[Dict[str, str]]:
    tasks: List[Dict[str, str]] = []

    for sample in samples:
        sample_dir = raw_root / sample
        regions = discover_regions(sample_dir)
        if region_pattern:
            regions = [r for r in regions if r.match(region_pattern)]

        for region in regions:
            region_name = sanitize_region_name(sample_dir, region)
            outdir = output_root / sample / region_name
            tasks.append(
                {
                    "sample": sample,
                    "region": region_name,
                    "region_dir": str(region),
                    "output_dir": str(outdir),
                }
            )

    tasks.sort(key=lambda x: (x["sample"], x["region"]))
    if max_regions > 0:
        tasks = tasks[:max_regions]
    return tasks


def list_region_root_files(region_dir: Path) -> List[Path]:
    return sorted(region_dir.rglob("*.root"))


def profile_region_files(tasks: List[Dict[str, str]]) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Populate tasks with file stats and return per-region / per-file profile rows."""
    region_rows: List[Dict[str, str]] = []
    file_rows: List[Dict[str, str]] = []

    for task in tasks:
        region_dir = Path(task["region_dir"])
        root_files = list_region_root_files(region_dir)
        sizes: List[int] = []
        first_file = str(root_files[0]) if root_files else ""
        missing_stat = 0

        for root_file in root_files:
            try:
                size_bytes = int(root_file.stat().st_size)
            except OSError:
                size_bytes = -1
                missing_stat += 1
            if size_bytes >= 0:
                sizes.append(size_bytes)
            file_rows.append(
                {
                    "sample": task["sample"],
                    "region": task["region"],
                    "file_path": str(root_file),
                    "size_bytes": str(size_bytes),
                }
            )

        if sizes:
            min_size = min(sizes)
            max_size = max(sizes)
            mean_size = int(sum(sizes) / len(sizes))
            median_size = int(statistics.median(sizes))
            total_size = int(sum(sizes))
        else:
            min_size = 0
            max_size = 0
            mean_size = 0
            median_size = 0
            total_size = 0

        task["first_file"] = first_file
        task["file_count"] = str(len(root_files))
        task["total_size_bytes"] = str(total_size)
        task["mean_file_size_bytes"] = str(mean_size)
        task["median_file_size_bytes"] = str(median_size)
        task["min_file_size_bytes"] = str(min_size)
        task["max_file_size_bytes"] = str(max_size)
        task["files_missing_stat"] = str(missing_stat)

        region_rows.append(
            {
                "sample": task["sample"],
                "region": task["region"],
                "region_dir": task["region_dir"],
                "file_count": str(len(root_files)),
                "total_size_bytes": str(total_size),
                "mean_file_size_bytes": str(mean_size),
                "median_file_size_bytes": str(median_size),
                "min_file_size_bytes": str(min_size),
                "max_file_size_bytes": str(max_size),
                "files_missing_stat": str(missing_stat),
                "first_file": first_file,
            }
        )

    return region_rows, file_rows


def write_csv(path: Path, fieldnames: List[str], rows: List[Dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def format_cmd(cmd: List[str]) -> str:
    return " ".join(cmd)


def run_region_task(
    task: Dict[str, str],
    histogram_script: Path,
    python_exe: str,
    tree: str,
    workers_per_region: int,
    step_size: str,
    max_sample_values: int,
    branches: List[str],
    no_png: bool,
    bootstrap_bins_from_first_file: bool,
    extra_args: List[str],
) -> Dict[str, str]:
    outdir = Path(task["output_dir"])
    outdir.mkdir(parents=True, exist_ok=True)
    log_path = outdir / "0_run.log"
    stdout_path = outdir / "1_stdout.log"
    stderr_path = outdir / "2_stderr.log"
    bootstrap_dir = outdir / "_bin_seed"
    bootstrap_stdout = outdir / "0_bootstrap_stdout.log"
    bootstrap_stderr = outdir / "0_bootstrap_stderr.log"
    bootstrap_json = bootstrap_dir / DEFAULT_HIST_JSON

    cmd = [
        python_exe,
        "-u",
        str(histogram_script),
        task["region_dir"],
        "--tree",
        tree,
        "--output-dir",
        str(outdir),
        "--workers",
        str(workers_per_region),
        "--step-size",
        step_size,
    ]
    if no_png:
        cmd.append("--no-png")
    if branches:
        cmd.append("--branches")
        cmd.extend(branches)
    cmd.extend(extra_args)

    t0 = time.time()
    bootstrap_exit_code = ""
    bootstrap_status = "skipped"

    with log_path.open("w") as run_file:
        run_file.write("[INFO] sample={}\n".format(task["sample"]))
        run_file.write("[INFO] region={}\n".format(task["region"]))
        run_file.write("[INFO] region_dir={}\n".format(task["region_dir"]))
        run_file.write("[INFO] output_dir={}\n".format(task["output_dir"]))
        run_file.write("[INFO] file_count={}\n".format(task.get("file_count", "")))
        run_file.write(
            "[INFO] total_size_bytes={}\n".format(task.get("total_size_bytes", ""))
        )
        run_file.write("[INFO] first_file={}\n".format(task.get("first_file", "")))
        run_file.write("[INFO] stdout_file={}\n".format(stdout_path))
        run_file.write("[INFO] stderr_file={}\n".format(stderr_path))
        run_file.write(
            "[INFO] bootstrap_bins_from_first_file={}\n".format(
                bool(bootstrap_bins_from_first_file)
            )
        )
        run_file.flush()

        if bootstrap_bins_from_first_file:
            first_file = task.get("first_file", "")
            if not first_file:
                return {
                    "sample": task["sample"],
                    "region": task["region"],
                    "region_dir": task["region_dir"],
                    "output_dir": task["output_dir"],
                    "assigned_workers": str(workers_per_region),
                    "status": "failed",
                    "exit_code": "NA",
                    "duration_s": "0.00",
                    "log_path": str(log_path),
                    "stdout_path": str(stdout_path),
                    "stderr_path": str(stderr_path),
                    "bootstrap_status": "failed",
                    "bootstrap_exit_code": "NA",
                    "bootstrap_json": str(bootstrap_json),
                    "first_file": "",
                    "file_count": str(task.get("file_count", "")),
                    "total_size_bytes": str(task.get("total_size_bytes", "")),
                }

            bootstrap_cmd = [
                python_exe,
                "-u",
                str(histogram_script),
                first_file,
                "--tree",
                tree,
                "--output-dir",
                str(bootstrap_dir),
                "--workers",
                "1",
                "--step-size",
                step_size,
                "--max-sample-values",
                str(max_sample_values),
                "--no-png",
            ]
            if branches:
                bootstrap_cmd.append("--branches")
                bootstrap_cmd.extend(branches)

            run_file.write("[INFO] bootstrap_stdout_file={}\n".format(bootstrap_stdout))
            run_file.write("[INFO] bootstrap_stderr_file={}\n".format(bootstrap_stderr))
            run_file.write("[INFO] bootstrap_cmd={}\n".format(format_cmd(bootstrap_cmd)))
            run_file.flush()

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            with bootstrap_stdout.open("w") as boot_out, bootstrap_stderr.open(
                "w"
            ) as boot_err:
                boot_proc = subprocess.Popen(
                    bootstrap_cmd,
                    stdout=boot_out,
                    stderr=boot_err,
                    cwd=str(histogram_script.parent),
                    env=env,
                )
                bootstrap_exit_code = str(boot_proc.wait())
            bootstrap_status = "ok" if bootstrap_exit_code == "0" else "failed"
            run_file.write(
                "[INFO] bootstrap_status={} bootstrap_exit_code={}\n".format(
                    bootstrap_status, bootstrap_exit_code
                )
            )
            run_file.flush()
            if bootstrap_status != "ok" or not bootstrap_json.exists():
                return {
                    "sample": task["sample"],
                    "region": task["region"],
                    "region_dir": task["region_dir"],
                    "output_dir": task["output_dir"],
                    "assigned_workers": str(workers_per_region),
                    "status": "failed",
                    "exit_code": bootstrap_exit_code or "NA",
                    "duration_s": "{:.2f}".format(time.time() - t0),
                    "log_path": str(log_path),
                    "stdout_path": str(stdout_path),
                    "stderr_path": str(stderr_path),
                    "bootstrap_status": bootstrap_status,
                    "bootstrap_exit_code": bootstrap_exit_code or "NA",
                    "bootstrap_json": str(bootstrap_json),
                    "first_file": str(first_file),
                    "file_count": str(task.get("file_count", "")),
                    "total_size_bytes": str(task.get("total_size_bytes", "")),
                }

            # Reuse fixed bins from the one-file bootstrap and skip full-run sampling.
            cmd.extend(["--bins-from-json", str(bootstrap_json)])

        if bootstrap_bins_from_first_file:
            cmd.extend(["--max-sample-values", "0"])
        else:
            cmd.extend(["--max-sample-values", str(max_sample_values)])

        run_file.write("[INFO] cmd={}\n".format(format_cmd(cmd)))
        run_file.flush()

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        with stdout_path.open("w") as out_file, stderr_path.open("w") as err_file:
            proc = subprocess.Popen(
                cmd,
                stdout=out_file,
                stderr=err_file,
                cwd=str(histogram_script.parent),
                env=env,
            )
            exit_code = proc.wait()
    dt = time.time() - t0

    status = "ok" if exit_code == 0 else "failed"
    return {
        "sample": task["sample"],
        "region": task["region"],
        "region_dir": task["region_dir"],
        "output_dir": task["output_dir"],
        "status": status,
        "exit_code": str(exit_code),
        "duration_s": "{:.2f}".format(dt),
        "assigned_workers": str(workers_per_region),
        "log_path": str(log_path),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "bootstrap_status": bootstrap_status,
        "bootstrap_exit_code": bootstrap_exit_code or "NA",
        "bootstrap_json": str(bootstrap_json),
        "first_file": str(task.get("first_file", "")),
        "file_count": str(task.get("file_count", "")),
        "total_size_bytes": str(task.get("total_size_bytes", "")),
    }


def write_summary(summary_path: Path, rows: List[Dict[str, str]]) -> None:
    fieldnames = [
        "sample",
        "region",
        "region_dir",
        "output_dir",
        "file_count",
        "total_size_bytes",
        "first_file",
        "assigned_workers",
        "status",
        "exit_code",
        "duration_s",
        "bootstrap_status",
        "bootstrap_exit_code",
        "bootstrap_json",
        "log_path",
        "stdout_path",
        "stderr_path",
    ]
    write_csv(summary_path, fieldnames, rows)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run histogram_all.py across all signal regions in raw/{Gun,QCD,ggH}."
    )
    parser.add_argument(
        "--raw-root",
        default=DEFAULT_RAW_ROOT,
        help="Raw dataset root directory (default: /ceph/cms/store/group/mds-ml/raw)",
    )
    parser.add_argument(
        "--samples",
        nargs="+",
        default=DEFAULT_SAMPLES,
        help="Sample subdirectories to scan (default: Gun QCD ggH)",
    )
    parser.add_argument(
        "--output-root",
        default="temp/hist_outputs_all_regions",
        help="Root output directory; per-sample/per-region folders are created under this path",
    )
    parser.add_argument(
        "--tree",
        default="MuonSystem",
        help="Tree name passed to histogram_all.py (default: MuonSystem)",
    )
    parser.add_argument(
        "--branches",
        nargs="+",
        default=DEFAULT_BRANCHES,
        help="Branch whitelist passed through to histogram_all.py (default: cscRechitsDetId)",
    )
    parser.add_argument(
        "--region-pattern",
        default="",
        help="Optional glob-style filter applied to discovered region directory names",
    )
    parser.add_argument(
        "--max-regions",
        type=int,
        default=0,
        help="If >0, process only the first N discovered regions",
    )
    parser.add_argument(
        "--max-concurrent-regions",
        type=int,
        default=0,
        help="If >0, cap regions processed in parallel; if 0, auto-split from workers+file counts",
    )
    parser.add_argument(
        "--available-workers",
        type=int,
        default=max(1, int(os.cpu_count() or 1)),
        help="Total worker budget used for auto splitting (default: nproc)",
    )
    parser.add_argument(
        "--workers-per-region",
        type=int,
        default=0,
        help="If >0, fixed file-chunk workers per region; if 0, auto-split per wave from file counts",
    )
    parser.add_argument(
        "--step-size",
        default=DEFAULT_STEP_SIZE,
        help="uproot iterate step_size passed to histogram_all.py (default: 100 MB)",
    )
    parser.add_argument(
        "--max-sample-values",
        type=int,
        default=DEFAULT_MAX_SAMPLE_VALUES,
        help="Per-branch sampling cap passed to histogram_all.py (default: 200000)",
    )
    parser.add_argument(
        "--no-png",
        action="store_true",
        help="Forward --no-png to histogram_all.py",
    )
    parser.add_argument(
        "--no-bootstrap-bins",
        action="store_true",
        help="Disable one-file bin bootstrap; otherwise each region bootstraps bins from its first ROOT file",
    )
    parser.add_argument(
        "--profile-only",
        action="store_true",
        help="Only profile region/file sizes and exit (no histogram jobs)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print discovered tasks and exit",
    )
    args, extra_args = parser.parse_known_args()

    if args.max_concurrent_regions < 0:
        raise SystemExit("--max-concurrent-regions must be >= 0")
    if args.available_workers < 1:
        raise SystemExit("--available-workers must be >= 1")
    if args.max_regions < 0:
        raise SystemExit("--max-regions must be >= 0")
    if args.workers_per_region < 0:
        raise SystemExit("--workers-per-region must be >= 0")
    if args.max_sample_values < 0:
        raise SystemExit("--max-sample-values must be >= 0")

    raw_root = Path(args.raw_root).expanduser()
    output_root = Path(args.output_root).expanduser()
    output_root.mkdir(parents=True, exist_ok=True)

    histogram_script = Path(__file__).resolve().parent / "histogram_all.py"
    if not histogram_script.exists():
        raise SystemExit("Cannot find histogram_all.py at {}".format(histogram_script))

    tasks = build_tasks(
        raw_root=raw_root,
        samples=args.samples,
        region_pattern=args.region_pattern,
        max_regions=args.max_regions,
        output_root=output_root,
    )
    if not tasks:
        raise SystemExit("No signal-region directories found to process")

    region_profile_rows, file_profile_rows = profile_region_files(tasks)
    region_profile_path = output_root / "0_region_profile.csv"
    file_profile_path = output_root / "0_file_profile.csv"
    write_csv(
        region_profile_path,
        [
            "sample",
            "region",
            "region_dir",
            "file_count",
            "total_size_bytes",
            "mean_file_size_bytes",
            "median_file_size_bytes",
            "min_file_size_bytes",
            "max_file_size_bytes",
            "files_missing_stat",
            "first_file",
        ],
        region_profile_rows,
    )
    write_csv(
        file_profile_path,
        ["sample", "region", "file_path", "size_bytes"],
        file_profile_rows,
    )

    tasks = [task for task in tasks if int(task.get("file_count", "0") or 0) > 0]
    if not tasks:
        raise SystemExit("No regions with readable ROOT files after profiling")

    available_workers = int(args.available_workers)
    region_limit = choose_region_limit(
        tasks=tasks,
        available_workers=available_workers,
        requested_limit=int(args.max_concurrent_regions),
    )
    waves = build_task_waves(tasks, region_limit=region_limit)

    print("[INFO] raw_root={}".format(raw_root))
    print("[INFO] samples={}".format(",".join(args.samples)))
    print("[INFO] tasks={}".format(len(tasks)))
    print("[INFO] available_workers={}".format(available_workers))
    print("[INFO] region_limit={}".format(region_limit))
    if args.workers_per_region > 0:
        print("[INFO] workers_per_region_mode=fixed ({})".format(args.workers_per_region))
    else:
        print("[INFO] workers_per_region_mode=auto (weighted by file_count per wave)")
    print("[INFO] bootstrap_bins_from_first_file={}".format(not args.no_bootstrap_bins))
    print("[INFO] region_profile_csv={}".format(region_profile_path))
    print("[INFO] file_profile_csv={}".format(file_profile_path))
    print("[INFO] extra_args={}".format(" ".join(extra_args) if extra_args else "<none>"))

    for idx, task in enumerate(tasks, start=1):
        print(
            "[TASK {}] sample={} region={} files={} total_bytes={} input={} output={}".format(
                idx,
                task["sample"],
                task["region"],
                task.get("file_count", "?"),
                task.get("total_size_bytes", "?"),
                task["region_dir"],
                task["output_dir"],
            )
        )

    if args.dry_run:
        print("[INFO] Dry run requested. Exiting without launching jobs.")
        return
    if args.profile_only:
        print("[INFO] Profile-only requested. Exiting without launching jobs.")
        return

    results: List[Dict[str, str]] = []
    t0 = time.time()
    branches = args.branches if args.branches else []
    task_indices = {task["region_dir"]: idx for idx, task in enumerate(tasks, start=1)}
    n_ok = 0
    n_failed = 0
    n_done = 0
    last_progress_len = 0

    progress_line = build_progress_line(
        completed=n_done, total=len(tasks), n_ok=n_ok, n_failed=n_failed, start_time=t0
    )
    sys.stdout.write(progress_line)
    sys.stdout.flush()
    last_progress_len = len(progress_line)

    with ThreadPoolExecutor(max_workers=region_limit) as pool:
        for wave_idx, wave_tasks in enumerate(waves, start=1):
            wave_workers = allocate_workers_for_wave(
                wave_tasks=wave_tasks,
                available_workers=available_workers,
                fixed_workers=int(args.workers_per_region),
            )
            allocation_str = ", ".join(
                "{}:{}".format(task["region"], workers)
                for task, workers in zip(wave_tasks, wave_workers)
            )
            sys.stdout.write(
                "\n[WAVE {}/{}] regions={} worker_budget={} allocations=[{}]\n".format(
                    wave_idx,
                    len(waves),
                    len(wave_tasks),
                    sum(wave_workers),
                    allocation_str,
                )
            )
            sys.stdout.flush()

            future_to_meta: Dict[object, Tuple[Dict[str, str], int]] = {}
            for task, assigned_workers in zip(wave_tasks, wave_workers):
                future = pool.submit(
                    run_region_task,
                    task,
                    histogram_script,
                    sys.executable,
                    args.tree,
                    int(assigned_workers),
                    args.step_size,
                    int(args.max_sample_values),
                    branches,
                    bool(args.no_png),
                    not bool(args.no_bootstrap_bins),
                    list(extra_args),
                )
                future_to_meta[future] = (task, int(assigned_workers))

            for future in as_completed(future_to_meta):
                task, assigned_workers = future_to_meta[future]
                idx = task_indices.get(task["region_dir"], -1)
                try:
                    result = future.result()
                except Exception as exc:
                    result = {
                        "sample": task["sample"],
                        "region": task["region"],
                        "region_dir": task["region_dir"],
                        "output_dir": task["output_dir"],
                        "file_count": str(task.get("file_count", "")),
                        "total_size_bytes": str(task.get("total_size_bytes", "")),
                        "first_file": str(task.get("first_file", "")),
                        "assigned_workers": str(assigned_workers),
                        "status": "failed",
                        "exit_code": "NA",
                        "duration_s": "0.00",
                        "bootstrap_status": "failed",
                        "bootstrap_exit_code": "NA",
                        "bootstrap_json": "",
                        "log_path": "",
                        "stdout_path": "",
                        "stderr_path": "",
                    }
                    sys.stdout.write(
                        "\n[WARN] task={} sample={} region={} failed: {}\n".format(
                            idx, task["sample"], task["region"], exc
                        )
                    )
                else:
                    if result["status"] != "ok":
                        sys.stdout.write(
                            "\n[WARN] task={} sample={} region={} failed with code {}. logs: {}, {}\n".format(
                                idx,
                                result["sample"],
                                result["region"],
                                result["exit_code"],
                                result["stdout_path"],
                                result["stderr_path"],
                            )
                        )
                results.append(result)
                n_done += 1
                if result["status"] == "ok":
                    n_ok += 1
                else:
                    n_failed += 1

                progress_line = build_progress_line(
                    completed=n_done,
                    total=len(tasks),
                    n_ok=n_ok,
                    n_failed=n_failed,
                    start_time=t0,
                )
                pad = max(0, last_progress_len - len(progress_line))
                sys.stdout.write("\r{}{}".format(progress_line, " " * pad))
                sys.stdout.flush()
                last_progress_len = len(progress_line)

    sys.stdout.write("\n")
    sys.stdout.flush()

    results.sort(key=lambda x: (x["sample"], x["region"]))
    summary_path = output_root / "0_batch_summary.csv"
    write_summary(summary_path, results)

    total_dt = time.time() - t0
    print("[INFO] Wrote summary: {}".format(summary_path))
    print(
        "[INFO] Completed {} regions in {:.2f}s (ok={}, failed={})".format(
            len(results), total_dt, n_ok, n_failed
        )
    )
    if n_failed > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

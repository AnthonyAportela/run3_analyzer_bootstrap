"""
Quick histogram maker for ROOT trees.

Given a ROOT file and tree, makes 1D histograms for branches and chooses
reasonable ranges/binning/log settings based on the data itself.
Also emits machine-readable histogram payloads to support bin-by-bin
comparisons between two runs.
"""

import argparse
import concurrent.futures
import csv
import heapq
import json
import math
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
import numpy as np
import uproot

RNG = np.random.default_rng()

DEFAULT_HIST_JSON = "4_hist_data.json"
DEFAULT_COMPARE_CSV = "5_hist_compare.csv"
DEFAULT_COMPARE_SUMMARY = "6_hist_compare_summary.txt"
EDGE_MATCH_ATOL = 1e-12
DEFAULT_STEP_SIZE = "100 MB"
DEFAULT_MAX_SAMPLE_VALUES = 200000
DEFAULT_BRANCHES = ["cscRechitsDetId"]
CHUNK_TASK_MULTIPLIER = 4


def flatten_branch(tree: uproot.behaviors.TBranch.TBranch, name: str) -> np.ndarray:
    """Load a branch and flatten any jagged content to 1D numpy, dropping non-finite."""
    arr = tree[name].array(library="ak")
    # awkward is an uproot dependency; flatten handles jagged/regular equally
    try:
        import awkward as ak  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - should be present via uproot
        raise RuntimeError("awkward is required (dependency of uproot)") from exc

    flat = ak.flatten(arr, axis=None)
    np_array = ak.to_numpy(flat, allow_missing=True)
    np_array = np_array[np.isfinite(np_array)]
    # Normalize booleans to integers to avoid matplotlib warnings.
    if np_array.dtype == np.bool_:
        np_array = np_array.astype(np.uint8)
    return np_array


def flatten_awk_array(array) -> np.ndarray:
    """Flatten awkward arrays to finite 1D numpy values."""
    try:
        import awkward as ak  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - should be present via uproot
        raise RuntimeError("awkward is required (dependency of uproot)") from exc

    flat = ak.flatten(array, axis=None)
    np_array = ak.to_numpy(flat, allow_missing=True)
    np_array = np.asarray(np_array)
    if np_array.dtype == np.bool_:
        np_array = np_array.astype(np.uint8)
    try:
        finite = np.isfinite(np_array)
    except TypeError as exc:
        raise ValueError("branch values are non-numeric") from exc
    return np_array[finite]


def collect_root_files(
    inputs: List[str], recursive: bool = True, max_files: Optional[int] = None
) -> List[Path]:
    """Collect root files from input files/directories."""
    files: List[Path] = []
    seen = set()

    for raw_path in inputs:
        path = Path(raw_path).expanduser()
        if not path.exists():
            raise SystemExit(f"Input path does not exist: {raw_path}")

        if path.is_file():
            if path.suffix.lower() == ".root":
                key = str(path)
                if key not in seen:
                    seen.add(key)
                    files.append(path)
            continue

        iterator = path.rglob("*.root") if recursive else path.glob("*.root")
        for root_path in iterator:
            key = str(root_path)
            if key in seen:
                continue
            seen.add(key)
            files.append(root_path)

    files.sort()
    if max_files is not None:
        files = files[: max(0, int(max_files))]
    return files


def resolve_branches_from_inputs(
    root_files: List[Path], tree_name: str, requested: Optional[List[str]]
) -> Tuple[List[str], List[str], Path]:
    """Find first file containing the tree and resolve branch selection."""
    for root_file in root_files:
        with uproot.open(root_file) as handle:
            if tree_name not in handle:
                continue
            tree = handle[tree_name]
            branches, missing = choose_branches(tree, requested)
            return branches, missing, root_file
    raise SystemExit(
        "Tree '{}' was not found in any of the {} input files".format(
            tree_name, len(root_files)
        )
    )


def choose_range(data: np.ndarray) -> Tuple[float, float]:
    """Choose min/max using central quantiles to avoid extreme sentinels."""
    if data.size == 0:
        return 0.0, 1.0

    # Use broader central window to drop rare sentinels while keeping shape.
    q_low, q_high = np.percentile(data, [0.5, 99.5])
    span = q_high - q_low

    if span == 0:
        # Constant or nearly constant.
        return float(q_low - 0.5), float(q_high + 0.5)

    return float(q_low - 0.05 * span), float(q_high + 0.05 * span)


def freedman_diaconis_width(data: np.ndarray) -> float:
    """Freedman-Diaconis bin width with a fallback."""
    n = data.size
    if n < 2:
        return 1.0
    q1, q3 = np.percentile(data, [25, 75])
    iqr = q3 - q1
    if iqr <= 0:
        return 1.0
    width = 2 * iqr / (n ** (1 / 3))
    if width <= 0 or math.isnan(width) or math.isinf(width):
        return 1.0
    return float(width)


def choose_bins(data: np.ndarray, x_min: float, x_max: float) -> Iterable[float]:
    """Build uniform bin edges (no log bins)."""
    if data.size == 0:
        return np.linspace(0.0, 1.0, 6)

    integer_like = np.allclose(data, np.round(data))

    width = freedman_diaconis_width(data)
    n_bins = max(5, min(200, int(math.ceil((x_max - x_min) / width))))

    if integer_like:
        # Target an integer bin width close to the heuristic uniform width.
        width_target = (x_max - x_min) / n_bins if n_bins > 0 else 1.0
        width_int = max(1, int(round(width_target)))

        # Centers on integers; edges at +/- width_int/2.
        center_start = math.floor(x_min)
        center_end = math.ceil(x_max)
        centers = np.arange(center_start, center_end + width_int, width_int)
        if centers.size == 0:
            centers = np.array([0])
        edges = np.concatenate(
            ([centers[0] - 0.5 * width_int], centers + 0.5 * width_int)
        )
        return edges

    return np.linspace(x_min, x_max, n_bins + 1)


def prefer_log_y(counts: np.ndarray) -> bool:
    """Heuristic: enable log y if there's a long tail or dominant peak."""
    if counts.size == 0:
        return False
    finite = counts[np.isfinite(counts)]
    if finite.size == 0:
        return False

    max_count = finite.max()
    if max_count <= 0:
        return False

    mean_count = finite.mean()

    # If the second-largest bin is tiny vs the largest, use log.
    if finite.size > 1:
        sorted_counts = np.sort(finite)
        second_max = sorted_counts[-2]
        if second_max > 0 and (second_max / max_count) < 0.05:
            return True

    # Existing tail heuristic.
    return mean_count > 0 and (max_count / mean_count) > 50


def choose_branches(
    tree: uproot.behaviors.TTree.TTree, requested: Optional[List[str]]
) -> Tuple[List[str], List[str]]:
    """Return selected branch list and missing names (if requested is set)."""
    available = list(tree.keys())
    if not requested:
        return available, []

    available_set = set(available)
    selected = [name for name in requested if name in available_set]
    missing = [name for name in requested if name not in available_set]
    return selected, missing


def compute_histogram(
    data: np.ndarray, forced_edges: Optional[np.ndarray] = None
) -> Tuple[np.ndarray, np.ndarray, float, float, int, int]:
    """Compute histogram counts/edges and explicit under/overflow counts."""
    if forced_edges is not None:
        edges = np.asarray(forced_edges, dtype=np.float64)
        if edges.ndim != 1 or edges.size < 2:
            raise ValueError("forced bin edges must be a 1D array with >=2 values")
        if np.any(np.diff(edges) <= 0):
            raise ValueError("forced bin edges must be strictly increasing")
        x_min, x_max = float(edges[0]), float(edges[-1])
    else:
        x_min, x_max = choose_range(data)
        if not np.isfinite(x_min) or not np.isfinite(x_max) or x_min >= x_max:
            if data.size == 0:
                x_min, x_max = 0.0, 1.0
            else:
                x_min, x_max = float(np.nanmin(data)), float(np.nanmax(data))
                if x_min == x_max:
                    x_min -= 0.5
                    x_max += 0.5
        edges = np.asarray(choose_bins(data, x_min, x_max), dtype=np.float64)

    counts, edges = np.histogram(data, bins=edges)
    if data.size == 0:
        underflow = 0
        overflow = 0
    else:
        underflow = int(np.sum(data < edges[0]))
        overflow = int(np.sum(data > edges[-1]))
    return counts.astype(np.int64), edges, x_min, x_max, underflow, overflow


def make_hist(
    tree: uproot.behaviors.TTree.TTree,
    branch: str,
    outdir: Path,
    pdf_writer: Optional[PdfPages],
    metadata_writer,
    forced_edges: Optional[np.ndarray] = None,
    save_png: bool = True,
) -> Dict[str, object]:
    """Produce one branch histogram + metadata row + serialized machine payload."""
    data = flatten_branch(tree, branch)
    data = data.astype(np.float64, copy=False)

    if data.size > 0:
        unique_vals = np.unique(data)
        sample_size = min(10, data.size)
        sample = RNG.choice(data, size=sample_size, replace=False)
        sample_str = ", ".join(f"{v:.4g}" for v in sample)
        print(f"[SAMPLE] {branch}: {sample_str}")
    else:
        unique_vals = np.array([])
        sample_str = "<empty>"
        print(f"[SAMPLE] {branch}: <empty>")

    useless = unique_vals.size <= 1
    counts, edges, x_min, x_max, underflow, overflow = compute_histogram(
        data, forced_edges=forced_edges
    )
    y_log = prefer_log_y(counts)

    mask = counts > 0
    nonempty_bins = int(mask.sum())
    total_bins = len(edges) - 1

    if data.size > 0:
        fig, ax = plt.subplots(figsize=(6, 4))
        lefts = edges[:-1][mask]
        widths = np.diff(edges)[mask]
        ax.bar(
            lefts,
            counts[mask],
            width=widths,
            align="edge",
            alpha=0.7,
            edgecolor="k",
            linewidth=0.8,
        )

        if useless:
            ax.text(
                0.5,
                0.5,
                "USELESS",
                transform=ax.transAxes,
                ha="center",
                va="center",
                rotation=45,
                color="red",
                fontsize=36,
                fontweight="bold",
                alpha=0.35,
            )

        ax.set_xlabel(branch)
        ax.set_ylabel("Entries")
        ax.set_xlim(edges[0], edges[-1])
        if y_log:
            ax.set_yscale("log")
        ax.grid(True, which="both", ls=":", alpha=0.5)
        fig.tight_layout()

        outdir.mkdir(parents=True, exist_ok=True)
        if save_png:
            outfile = outdir / f"{branch}.png"
            fig.savefig(outfile, dpi=150)
        if pdf_writer is not None:
            pdf_writer.savefig(fig)
        plt.close(fig)

    if metadata_writer is not None:
        metadata_writer.writerow(
            [
                branch,
                f"{x_min:.4g}",
                f"{x_max:.4g}",
                total_bins,
                nonempty_bins,
                int(data.size),
                underflow,
                overflow,
                False,
                y_log,
                useless,
                f"({sample_str})",
            ]
        )

    return {
        "entries": int(data.size),
        "x_min": float(edges[0]),
        "x_max": float(edges[-1]),
        "bins_total": int(total_bins),
        "bins_filled": int(nonempty_bins),
        "underflow": int(underflow),
        "overflow": int(overflow),
        "y_log": bool(y_log),
        "useless": bool(useless),
        "counts": [int(v) for v in counts.tolist()],
        "edges": [float(v) for v in edges.tolist()],
    }


def render_hist_from_payload(
    branch: str,
    hist_info: Dict[str, object],
    outdir: Path,
    pdf_writer: Optional[PdfPages],
    save_png: bool = True,
) -> None:
    """Render histogram figure from serialized branch payload info."""
    entries = int(hist_info.get("entries", 0) or 0)
    counts = np.asarray(hist_info.get("counts", []), dtype=np.int64)
    edges = np.asarray(hist_info.get("edges", []), dtype=np.float64)
    if entries <= 0 or counts.size == 0 or edges.size < 2:
        return

    mask = counts > 0
    y_log = bool(hist_info.get("y_log", False))
    useless = bool(hist_info.get("useless", False))

    fig, ax = plt.subplots(figsize=(6, 4))
    lefts = edges[:-1][mask]
    widths = np.diff(edges)[mask]
    ax.bar(
        lefts,
        counts[mask],
        width=widths,
        align="edge",
        alpha=0.7,
        edgecolor="k",
        linewidth=0.8,
    )

    if useless:
        ax.text(
            0.5,
            0.5,
            "USELESS",
            transform=ax.transAxes,
            ha="center",
            va="center",
            rotation=45,
            color="red",
            fontsize=36,
            fontweight="bold",
            alpha=0.35,
        )

    ax.set_xlabel(branch)
    ax.set_ylabel("Entries")
    ax.set_xlim(edges[0], edges[-1])
    if y_log:
        ax.set_yscale("log")
    ax.grid(True, which="both", ls=":", alpha=0.5)
    fig.tight_layout()

    outdir.mkdir(parents=True, exist_ok=True)
    if save_png:
        outfile = outdir / f"{branch}.png"
        fig.savefig(outfile, dpi=150)
    if pdf_writer is not None:
        pdf_writer.savefig(fig)
    plt.close(fig)


def write_metadata_row(metadata_writer, branch: str, hist_info: Dict[str, object]) -> None:
    """Write one metadata row from serialized branch payload info."""
    counts = np.asarray(hist_info.get("counts", []), dtype=np.int64)
    edges = np.asarray(hist_info.get("edges", []), dtype=np.float64)
    metadata_writer.writerow(
        [
            branch,
            f"{float(hist_info.get('x_min', edges[0] if edges.size else 0.0)):.4g}",
            f"{float(hist_info.get('x_max', edges[-1] if edges.size else 1.0)):.4g}",
            int(hist_info.get("bins_total", max(0, edges.size - 1)) or 0),
            int(hist_info.get("bins_filled", int(np.sum(counts > 0))) or 0),
            int(hist_info.get("entries", 0) or 0),
            int(hist_info.get("underflow", 0) or 0),
            int(hist_info.get("overflow", 0) or 0),
            False,
            bool(hist_info.get("y_log", False)),
            bool(hist_info.get("useless", True)),
            f"({hist_info.get('sample', '<empty>')})",
        ]
    )


def split_files_into_chunks(root_files: List[str], n_chunks: int) -> List[List[str]]:
    """Size-aware split to balance file work across workers."""
    n_chunks = max(1, int(n_chunks))
    if not root_files:
        return []

    file_sizes: List[Tuple[str, int]] = []
    for root_file in root_files:
        size = 0
        try:
            size = int(Path(root_file).stat().st_size)
        except OSError:
            size = 0
        file_sizes.append((root_file, size))

    # Largest Processing Time first: place largest file on currently lightest chunk.
    file_sizes.sort(key=lambda x: x[1], reverse=True)
    chunks: List[List[str]] = [[] for _ in range(n_chunks)]
    heap: List[Tuple[int, int]] = [(0, idx) for idx in range(n_chunks)]
    heapq.heapify(heap)

    for root_file, size in file_sizes:
        load, idx = heapq.heappop(heap)
        chunks[idx].append(root_file)
        heapq.heappush(heap, (load + max(0, int(size)), idx))

    return [chunk for chunk in chunks if chunk]


def _sample_file_chunk_task(args: Tuple[object, ...]) -> Dict[str, object]:
    """Worker: gather bounded samples for branch binning from one file chunk."""
    (
        file_chunk,
        tree_name,
        branches,
        step_size,
        sample_cap_per_branch,
        seed,
    ) = args
    tree_name = str(tree_name)
    branches = list(branches)
    file_chunk = list(file_chunk)
    sample_cap_per_branch = int(sample_cap_per_branch)
    rng = np.random.default_rng(int(seed))

    if len(file_chunk) > 1:
        rng.shuffle(file_chunk)

    samples: Dict[str, List[float]] = {branch: [] for branch in branches}
    file_errors: List[str] = []

    if sample_cap_per_branch <= 0 or not branches:
        return {"samples": samples, "file_errors": file_errors}

    for root_file in file_chunk:
        branch_done = all(len(samples[b]) >= sample_cap_per_branch for b in branches)
        if branch_done:
            break
        try:
            with uproot.open(root_file) as handle:
                if tree_name not in handle:
                    continue
                tree = handle[tree_name]
                available_set = set(tree.keys())
                active = [
                    b
                    for b in branches
                    if b in available_set and len(samples[b]) < sample_cap_per_branch
                ]
                if not active:
                    continue

                for batch in tree.iterate(
                    expressions=active, step_size=step_size, library="ak"
                ):
                    for branch in active:
                        remaining = sample_cap_per_branch - len(samples[branch])
                        if remaining <= 0:
                            continue
                        data = flatten_awk_array(batch[branch]).astype(
                            np.float64, copy=False
                        )
                        if data.size == 0:
                            continue

                        take = min(remaining, int(data.size))
                        if take == data.size:
                            sample_vals = data
                        else:
                            idx = rng.choice(data.size, size=take, replace=False)
                            sample_vals = data[idx]
                        samples[branch].extend(float(v) for v in sample_vals.tolist())
        except Exception as exc:
            file_errors.append("{}: {}".format(root_file, exc))

    return {"samples": samples, "file_errors": file_errors}


def _count_file_chunk_task(args: Tuple[object, ...]) -> Dict[str, object]:
    """Worker: compute partial histogram stats for one file chunk."""
    (
        file_chunk,
        tree_name,
        branches,
        edges_by_branch,
        step_size,
        seed,
    ) = args
    tree_name = str(tree_name)
    branches = list(branches)
    file_chunk = list(file_chunk)
    rng = np.random.default_rng(int(seed))

    if len(file_chunk) > 1:
        rng.shuffle(file_chunk)

    edges_np = {
        branch: np.asarray(edges_by_branch[branch], dtype=np.float64) for branch in branches
    }
    counts = {
        branch: np.zeros(max(0, len(edges_np[branch]) - 1), dtype=np.int64)
        for branch in branches
    }
    entries = {branch: 0 for branch in branches}
    underflow = {branch: 0 for branch in branches}
    overflow = {branch: 0 for branch in branches}
    missing_tree = {branch: 0 for branch in branches}
    missing_branch = {branch: 0 for branch in branches}
    has_distinct = {branch: False for branch in branches}
    unique_ref: Dict[str, Optional[float]] = {branch: None for branch in branches}
    samples: Dict[str, List[float]] = {branch: [] for branch in branches}
    file_errors: List[str] = []

    sample_cap_per_branch = 20

    for root_file in file_chunk:
        try:
            with uproot.open(root_file) as handle:
                if tree_name not in handle:
                    for branch in branches:
                        missing_tree[branch] += 1
                    continue

                tree = handle[tree_name]
                available_set = set(tree.keys())
                active = [branch for branch in branches if branch in available_set]

                for branch in branches:
                    if branch not in available_set:
                        missing_branch[branch] += 1

                if not active:
                    continue

                for batch in tree.iterate(
                    expressions=active, step_size=step_size, library="ak"
                ):
                    for branch in active:
                        data = flatten_awk_array(batch[branch]).astype(
                            np.float64, copy=False
                        )
                        if data.size == 0:
                            continue

                        entries[branch] += int(data.size)
                        edges = edges_np[branch]
                        underflow[branch] += int(np.sum(data < edges[0]))
                        overflow[branch] += int(np.sum(data > edges[-1]))
                        counts[branch] += np.histogram(data, bins=edges)[0].astype(
                            np.int64
                        )

                        ref = unique_ref[branch]
                        if ref is None:
                            ref = float(data[0])
                            unique_ref[branch] = ref
                        if not has_distinct[branch] and np.any(data != ref):
                            has_distinct[branch] = True

                        if len(samples[branch]) < sample_cap_per_branch:
                            remaining = sample_cap_per_branch - len(samples[branch])
                            take = min(remaining, int(data.size))
                            if take == data.size:
                                sample_vals = data
                            else:
                                idx = rng.choice(data.size, size=take, replace=False)
                                sample_vals = data[idx]
                            samples[branch].extend(
                                float(v) for v in sample_vals.tolist()
                            )
        except Exception as exc:
            file_errors.append("{}: {}".format(root_file, exc))

    return {
        "counts": {b: counts[b].tolist() for b in branches},
        "entries": entries,
        "underflow": underflow,
        "overflow": overflow,
        "missing_tree_files": missing_tree,
        "missing_branch_files": missing_branch,
        "has_distinct": has_distinct,
        "unique_ref": unique_ref,
        "samples": samples,
        "file_errors": file_errors,
    }


def process_branches_from_files(
    root_files: List[str],
    tree_name: str,
    branches: List[str],
    bin_overrides: Dict[str, np.ndarray],
    step_size: str,
    max_sample_values: int,
    workers: int,
) -> Dict[str, Dict[str, object]]:
    """Map/reduce histogram computation: parallel across file chunks, reduce per branch."""
    if not branches:
        return {}
    if not root_files:
        return {}

    workers = max(1, int(workers))
    workers = min(workers, len(root_files))
    chunk_tasks = min(
        len(root_files),
        max(workers, workers * CHUNK_TASK_MULTIPLIER),
    )
    file_chunks = split_files_into_chunks(root_files, chunk_tasks)
    chunk_sizes_mb: List[float] = []
    for chunk in file_chunks:
        total_bytes = 0
        for root_file in chunk:
            try:
                total_bytes += int(Path(root_file).stat().st_size)
            except OSError:
                continue
        chunk_sizes_mb.append(float(total_bytes) / (1024.0 * 1024.0))
    if chunk_sizes_mb:
        print(
            "[INFO] File chunks: tasks={} pool_workers={} min={:.1f}MB median={:.1f}MB max={:.1f}MB".format(
                len(file_chunks),
                workers,
                min(chunk_sizes_mb),
                float(np.median(np.asarray(chunk_sizes_mb, dtype=np.float64))),
                max(chunk_sizes_mb),
            )
        )

    # Phase 1: collect bounded samples (only for branches without forced bins).
    branches_auto = [branch for branch in branches if branch not in bin_overrides]
    samples_by_branch: Dict[str, List[float]] = {branch: [] for branch in branches_auto}
    sample_errors: List[str] = []

    if branches_auto and max_sample_values > 0:
        sample_cap_per_worker = max(
            1, int(math.ceil(float(max_sample_values) / float(len(file_chunks))))
        )
        sample_tasks: List[Tuple[object, ...]] = []
        for idx, chunk in enumerate(file_chunks):
            sample_tasks.append(
                (
                    tuple(chunk),
                    tree_name,
                    tuple(branches_auto),
                    step_size,
                    sample_cap_per_worker,
                    idx + 1,
                )
            )

        print(
            "[INFO] Sampling pass: {} chunk worker(s), {} auto-binned branch(es)".format(
                len(sample_tasks), len(branches_auto)
            )
        )

        if len(sample_tasks) == 1:
            sample_results = [_sample_file_chunk_task(sample_tasks[0])]
        else:
            sample_results = []
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(workers, len(sample_tasks))
            ) as executor:
                futures = [executor.submit(_sample_file_chunk_task, task) for task in sample_tasks]
                for idx, future in enumerate(concurrent.futures.as_completed(futures), start=1):
                    sample_results.append(future.result())
                    print(
                        "[INFO] Sampling chunk {}/{} complete".format(
                            idx, len(sample_tasks)
                        )
                    )

        for result in sample_results:
            for branch, values in result.get("samples", {}).items():
                if branch in samples_by_branch and values:
                    samples_by_branch[branch].extend(float(v) for v in values)
            sample_errors.extend(result.get("file_errors", []))

        # Global cap per branch.
        rng = np.random.default_rng(12345)
        for branch in branches_auto:
            values = samples_by_branch[branch]
            if len(values) > max_sample_values:
                idx = rng.choice(len(values), size=max_sample_values, replace=False)
                samples_by_branch[branch] = [values[int(i)] for i in idx]

    if sample_errors:
        print(
            "[WARN] Sampling encountered {} file read error(s). First: {}".format(
                len(sample_errors), sample_errors[0]
            )
        )

    edges_by_branch: Dict[str, np.ndarray] = {}
    for branch in branches:
        forced_edges = bin_overrides.get(branch)
        if forced_edges is not None:
            edges = np.asarray(forced_edges, dtype=np.float64)
            if edges.ndim != 1 or edges.size < 2:
                raise ValueError("forced bin edges must be a 1D array with >=2 values")
            if np.any(np.diff(edges) <= 0):
                raise ValueError("forced bin edges must be strictly increasing")
            edges_by_branch[branch] = edges
            continue

        sample = np.asarray(samples_by_branch.get(branch, []), dtype=np.float64)
        _, edges, _, _, _, _ = compute_histogram(sample, forced_edges=None)
        edges_by_branch[branch] = edges

    # Phase 2: count pass over all files using file-chunk workers.
    count_tasks: List[Tuple[object, ...]] = []
    edges_serializable = {
        branch: edges_by_branch[branch].astype(float).tolist() for branch in branches
    }
    for idx, chunk in enumerate(file_chunks):
        count_tasks.append(
            (
                tuple(chunk),
                tree_name,
                tuple(branches),
                edges_serializable,
                step_size,
                1000 + idx,
            )
        )

    print(
        "[INFO] Count pass: {} chunk worker(s) across {} file(s)".format(
            len(count_tasks), len(root_files)
        )
    )

    if len(count_tasks) == 1:
        count_results = [_count_file_chunk_task(count_tasks[0])]
    else:
        count_results = []
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(workers, len(count_tasks))
        ) as executor:
            futures = [executor.submit(_count_file_chunk_task, task) for task in count_tasks]
            for idx, future in enumerate(concurrent.futures.as_completed(futures), start=1):
                count_results.append(future.result())
                print(
                    "[INFO] Count chunk {}/{} complete".format(idx, len(count_tasks))
                )

    counts_acc = {
        branch: np.zeros(len(edges_by_branch[branch]) - 1, dtype=np.int64)
        for branch in branches
    }
    entries_acc = {branch: 0 for branch in branches}
    underflow_acc = {branch: 0 for branch in branches}
    overflow_acc = {branch: 0 for branch in branches}
    missing_tree_acc = {branch: 0 for branch in branches}
    missing_branch_acc = {branch: 0 for branch in branches}
    has_distinct_acc = {branch: False for branch in branches}
    unique_ref_acc: Dict[str, Set[float]] = {branch: set() for branch in branches}
    samples_acc: Dict[str, List[float]] = {branch: [] for branch in branches}
    count_errors: List[str] = []

    for result in count_results:
        for branch in branches:
            counts_acc[branch] += np.asarray(
                result["counts"].get(branch, []), dtype=np.int64
            )
            entries_acc[branch] += int(result["entries"].get(branch, 0))
            underflow_acc[branch] += int(result["underflow"].get(branch, 0))
            overflow_acc[branch] += int(result["overflow"].get(branch, 0))
            missing_tree_acc[branch] += int(result["missing_tree_files"].get(branch, 0))
            missing_branch_acc[branch] += int(
                result["missing_branch_files"].get(branch, 0)
            )
            has_distinct_acc[branch] = has_distinct_acc[branch] or bool(
                result["has_distinct"].get(branch, False)
            )
            unique_ref = result["unique_ref"].get(branch)
            if unique_ref is not None:
                unique_ref_acc[branch].add(float(unique_ref))

            sample_vals = result["samples"].get(branch, [])
            if sample_vals:
                samples_acc[branch].extend(float(v) for v in sample_vals)
                if len(samples_acc[branch]) > 200:
                    samples_acc[branch] = samples_acc[branch][:200]

        count_errors.extend(result.get("file_errors", []))

    if count_errors:
        print(
            "[WARN] Count pass encountered {} file read error(s). First: {}".format(
                len(count_errors), count_errors[0]
            )
        )

    branch_results: Dict[str, Dict[str, object]] = {}
    rng = np.random.default_rng(54321)
    for branch in branches:
        edges = edges_by_branch[branch]
        counts = counts_acc[branch]
        entries = int(entries_acc[branch])
        has_distinct = bool(has_distinct_acc[branch]) or len(unique_ref_acc[branch]) > 1
        useless = True if entries == 0 else (not has_distinct)
        y_log = prefer_log_y(counts)

        sample_values = np.asarray(samples_acc[branch], dtype=np.float64)
        if sample_values.size > 0:
            sample_size = min(10, sample_values.size)
            sample = rng.choice(sample_values, size=sample_size, replace=False)
            sample_str = ", ".join(f"{v:.4g}" for v in sample)
        else:
            sample_str = "<empty>"

        branch_results[branch] = {
            "entries": entries,
            "x_min": float(edges[0]),
            "x_max": float(edges[-1]),
            "bins_total": int(len(edges) - 1),
            "bins_filled": int(np.sum(counts > 0)),
            "underflow": int(underflow_acc[branch]),
            "overflow": int(overflow_acc[branch]),
            "y_log": bool(y_log),
            "useless": bool(useless),
            "counts": [int(v) for v in counts.tolist()],
            "edges": [float(v) for v in edges.tolist()],
            "sample": sample_str,
            "missing_tree_files": int(missing_tree_acc[branch]),
            "missing_branch_files": int(missing_branch_acc[branch]),
            "file_errors": count_errors[:20],
        }

    return branch_results


def write_hist_payload(path: Path, payload: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fp:
        json.dump(payload, fp, indent=2, sort_keys=True)


def load_hist_payload(path: Path) -> Dict[str, object]:
    with path.open() as fp:
        payload = json.load(fp)
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid histogram payload in {path}")
    if "branches" not in payload or not isinstance(payload["branches"], dict):
        raise ValueError(f"Histogram payload missing 'branches' map in {path}")
    return payload


def load_bin_overrides(path: Path) -> Dict[str, np.ndarray]:
    payload = load_hist_payload(path)
    overrides: Dict[str, np.ndarray] = {}
    branch_map = payload.get("branches", {})
    for name, info in branch_map.items():
        if not isinstance(info, dict):
            continue
        edges = info.get("edges")
        if not isinstance(edges, list) or len(edges) < 2:
            continue
        arr = np.asarray(edges, dtype=np.float64)
        if arr.ndim != 1 or arr.size < 2:
            continue
        if np.any(np.diff(arr) <= 0):
            continue
        overrides[str(name)] = arr
    return overrides


def edges_match(a: np.ndarray, b: np.ndarray) -> bool:
    if a.shape != b.shape:
        return False
    if a.size == 0 and b.size == 0:
        return True
    return bool(np.allclose(a, b, rtol=0.0, atol=EDGE_MATCH_ATOL))


def histogram_similarity(
    ref_counts: np.ndarray, cur_counts: np.ndarray
) -> Tuple[float, float, float, float]:
    """Return similarity metrics from normalized bin-by-bin deltas."""
    total_ref = float(ref_counts.sum())
    total_cur = float(cur_counts.sum())

    if total_ref <= 0 and total_cur <= 0:
        return 1.0, 0.0, 0.0, 0.0
    if total_ref <= 0 or total_cur <= 0:
        return 0.0, 1.0, 1.0, 1.0

    ref_pdf = ref_counts / total_ref
    cur_pdf = cur_counts / total_cur
    abs_delta = np.abs(ref_pdf - cur_pdf)
    tvd = 0.5 * float(abs_delta.sum())  # total variation distance in [0, 1]
    similarity = 1.0 - tvd
    max_delta = float(abs_delta.max()) if abs_delta.size > 0 else 0.0
    mean_delta = float(abs_delta.mean()) if abs_delta.size > 0 else 0.0
    return similarity, tvd, max_delta, mean_delta


def _row_template(branch: str) -> Dict[str, object]:
    return {
        "branch": branch,
        "status": "",
        "note": "",
        "bins": None,
        "entries_reference": None,
        "entries_current": None,
        "entry_delta": None,
        "underflow_reference": None,
        "underflow_current": None,
        "overflow_reference": None,
        "overflow_current": None,
        "similarity": None,
        "tvd": None,
        "max_abs_bin_delta": None,
        "mean_abs_bin_delta": None,
        "below_threshold": None,
    }


def compare_hist_payloads(
    reference_payload: Dict[str, object],
    current_payload: Dict[str, object],
    threshold: float,
) -> List[Dict[str, object]]:
    reference_branches = reference_payload.get("branches", {})
    current_branches = current_payload.get("branches", {})
    branch_names = sorted(set(reference_branches.keys()) | set(current_branches.keys()))

    rows: List[Dict[str, object]] = []
    for branch in branch_names:
        row = _row_template(branch)
        ref_info = reference_branches.get(branch)
        cur_info = current_branches.get(branch)

        if ref_info is None:
            row["status"] = "missing_reference"
            row["note"] = "Branch not found in reference payload"
            rows.append(row)
            continue
        if cur_info is None:
            row["status"] = "missing_current"
            row["note"] = "Branch not found in current payload"
            rows.append(row)
            continue
        if not isinstance(ref_info, dict) or not isinstance(cur_info, dict):
            row["status"] = "invalid_payload"
            row["note"] = "Malformed branch payload"
            rows.append(row)
            continue

        ref_counts = np.asarray(ref_info.get("counts", []), dtype=np.float64)
        cur_counts = np.asarray(cur_info.get("counts", []), dtype=np.float64)
        ref_edges = np.asarray(ref_info.get("edges", []), dtype=np.float64)
        cur_edges = np.asarray(cur_info.get("edges", []), dtype=np.float64)

        ref_entries = int(ref_info.get("entries", int(ref_counts.sum())))
        cur_entries = int(cur_info.get("entries", int(cur_counts.sum())))
        ref_underflow = float(ref_info.get("underflow", 0.0))
        cur_underflow = float(cur_info.get("underflow", 0.0))
        ref_overflow = float(ref_info.get("overflow", 0.0))
        cur_overflow = float(cur_info.get("overflow", 0.0))

        row["entries_reference"] = ref_entries
        row["entries_current"] = cur_entries
        row["entry_delta"] = cur_entries - ref_entries
        row["underflow_reference"] = int(ref_underflow)
        row["underflow_current"] = int(cur_underflow)
        row["overflow_reference"] = int(ref_overflow)
        row["overflow_current"] = int(cur_overflow)

        if ref_entries == 0 and cur_entries == 0:
            bins = max(ref_counts.size, cur_counts.size, 1)
            ref_counts = np.zeros(bins, dtype=np.float64)
            cur_counts = np.zeros(bins, dtype=np.float64)
            ref_underflow = 0.0
            cur_underflow = 0.0
            ref_overflow = 0.0
            cur_overflow = 0.0
            row["note"] = "both_empty"
        elif ref_entries == 0:
            bins = max(cur_counts.size, int(cur_edges.size - 1), 1)
            ref_counts = np.zeros(bins, dtype=np.float64)
            if cur_counts.size == 0:
                cur_counts = np.zeros(bins, dtype=np.float64)
            ref_underflow = 0.0
            ref_overflow = 0.0
            row["note"] = "reference_empty"
        elif cur_entries == 0:
            bins = max(ref_counts.size, int(ref_edges.size - 1), 1)
            cur_counts = np.zeros(bins, dtype=np.float64)
            if ref_counts.size == 0:
                ref_counts = np.zeros(bins, dtype=np.float64)
            cur_underflow = 0.0
            cur_overflow = 0.0
            row["note"] = "current_empty"
        else:
            if not edges_match(ref_edges, cur_edges):
                row["status"] = "bin_mismatch"
                row["note"] = "Bin edges differ. Re-run current with --bins-from-json."
                rows.append(row)
                continue

        if ref_counts.size != cur_counts.size:
            row["status"] = "bin_mismatch"
            row["note"] = "Bin count differs"
            rows.append(row)
            continue

        row["bins"] = int(ref_counts.size)
        ref_vector = np.concatenate(([ref_underflow], ref_counts, [ref_overflow]))
        cur_vector = np.concatenate(([cur_underflow], cur_counts, [cur_overflow]))
        similarity, tvd, max_delta, mean_delta = histogram_similarity(
            ref_vector, cur_vector
        )

        row["status"] = "ok"
        row["similarity"] = similarity
        row["tvd"] = tvd
        row["max_abs_bin_delta"] = max_delta
        row["mean_abs_bin_delta"] = mean_delta
        row["below_threshold"] = similarity < threshold
        rows.append(row)

    return rows


def build_compare_summary(
    rows: List[Dict[str, object]],
    threshold: float,
    top_n: int,
    reference_label: str,
    current_label: str,
) -> List[str]:
    ok_rows = [r for r in rows if r.get("status") == "ok"]
    missing_reference = [r["branch"] for r in rows if r.get("status") == "missing_reference"]
    missing_current = [r["branch"] for r in rows if r.get("status") == "missing_current"]
    bin_mismatch = [r["branch"] for r in rows if r.get("status") == "bin_mismatch"]
    invalid_payload = [r["branch"] for r in rows if r.get("status") == "invalid_payload"]

    lines: List[str] = []
    lines.append("Histogram comparison summary")
    lines.append("reference: {}".format(reference_label))
    lines.append("current:   {}".format(current_label))
    lines.append("branches in union: {}".format(len(rows)))
    lines.append("branches compared: {}".format(len(ok_rows)))
    lines.append("missing in reference: {}".format(len(missing_reference)))
    lines.append("missing in current: {}".format(len(missing_current)))
    lines.append("bin mismatches: {}".format(len(bin_mismatch)))
    lines.append("invalid payload entries: {}".format(len(invalid_payload)))

    if ok_rows:
        similarities = np.asarray([float(r["similarity"]) for r in ok_rows], dtype=np.float64)
        mean_similarity = float(np.mean(similarities))
        weights = np.asarray(
            [
                max(
                    float(r.get("entries_reference", 0) or 0),
                    float(r.get("entries_current", 0) or 0),
                )
                for r in ok_rows
            ],
            dtype=np.float64,
        )
        if np.sum(weights) > 0:
            weighted_similarity = float(np.average(similarities, weights=weights))
        else:
            weighted_similarity = mean_similarity
        below = [r for r in ok_rows if bool(r.get("below_threshold"))]

        lines.append("mean similarity: {:.6f}".format(mean_similarity))
        lines.append("weighted similarity: {:.6f}".format(weighted_similarity))
        lines.append(
            "below threshold ({:.4f}): {}".format(float(threshold), len(below))
        )
        lines.append("")
        lines.append("Worst branches (lowest similarity):")
        for row in sorted(ok_rows, key=lambda x: float(x["similarity"]))[:top_n]:
            lines.append(
                "  {} | sim={:.6f} | tvd={:.6f} | entries {} -> {} | under/over {}:{} -> {}:{}".format(
                    row["branch"],
                    float(row["similarity"]),
                    float(row["tvd"]),
                    int(row.get("entries_reference", 0) or 0),
                    int(row.get("entries_current", 0) or 0),
                    int(row.get("underflow_reference", 0) or 0),
                    int(row.get("overflow_reference", 0) or 0),
                    int(row.get("underflow_current", 0) or 0),
                    int(row.get("overflow_current", 0) or 0),
                )
            )
    else:
        lines.append("No branches were comparable.")

    if missing_reference:
        lines.append("")
        lines.append("Missing in reference: {}".format(", ".join(missing_reference)))
    if missing_current:
        lines.append("")
        lines.append("Missing in current: {}".format(", ".join(missing_current)))
    if bin_mismatch:
        lines.append("")
        lines.append("Bin mismatches: {}".format(", ".join(bin_mismatch)))
    if invalid_payload:
        lines.append("")
        lines.append("Invalid payload entries: {}".format(", ".join(invalid_payload)))

    return lines


def write_comparison_csv(path: Path, rows: List[Dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "branch",
        "status",
        "note",
        "bins",
        "entries_reference",
        "entries_current",
        "entry_delta",
        "underflow_reference",
        "underflow_current",
        "overflow_reference",
        "overflow_current",
        "similarity",
        "tvd",
        "max_abs_bin_delta",
        "mean_abs_bin_delta",
        "below_threshold",
    ]
    ordered_rows = sorted(
        rows,
        key=lambda r: (
            0 if r.get("status") == "ok" else 1,
            float(r.get("similarity", 1.0) or 1.0),
            r.get("branch", ""),
        ),
    )
    with path.open("w", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=fieldnames)
        writer.writeheader()
        for row in ordered_rows:
            writer.writerow(row)


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-histogram branches in a ROOT tree.")
    parser.add_argument(
        "root_inputs",
        nargs="+",
        help="Input ROOT file(s) and/or directories (directories are scanned for .root files)",
    )
    parser.add_argument(
        "--tree",
        default="MuonSystem",
        help="Tree name to read (default: MuonSystem)",
    )
    parser.add_argument(
        "--output-dir",
        default="temp/hist_outputs",
        help="Directory to store plots and metadata (default: temp/hist_outputs)",
    )
    parser.add_argument(
        "--branches",
        nargs="+",
        default=DEFAULT_BRANCHES,
        help="List of branch names to process (default: cscRechitsDetId)",
    )
    parser.add_argument(
        "--hist-json",
        help="Path for machine-readable histogram payload (default: <output-dir>/4_hist_data.json)",
    )
    parser.add_argument(
        "--bins-from-json",
        help="Use bin edges from a previous histogram payload JSON",
    )
    parser.add_argument(
        "--compare-json",
        help="Reference histogram payload JSON to compare against",
    )
    parser.add_argument(
        "--compare-csv",
        help="Output CSV path for comparison metrics (default: <output-dir>/5_hist_compare.csv)",
    )
    parser.add_argument(
        "--compare-summary",
        help="Output text path for comparison summary (default: <output-dir>/6_hist_compare_summary.txt)",
    )
    parser.add_argument(
        "--similarity-threshold",
        type=float,
        default=0.99,
        help="Mark branches below this similarity in reports (default: 0.99)",
    )
    parser.add_argument(
        "--top-n",
        type=int,
        default=10,
        help="Worst branches to list in summary (default: 10)",
    )
    parser.add_argument(
        "--no-png",
        action="store_true",
        help="Do not write per-branch PNG files (still writes metadata/PDF/JSON)",
    )
    parser.add_argument(
        "--no-recursive",
        action="store_true",
        help="When an input is a directory, only scan that directory (no nested subdirs)",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        help="Optional cap on number of discovered ROOT files",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, int(os.cpu_count() or 1)),
        help="Parallel worker processes across file chunks (default: nproc)",
    )
    parser.add_argument(
        "--step-size",
        default=DEFAULT_STEP_SIZE,
        help="uproot iterate step_size for branch streaming (default: 100 MB)",
    )
    parser.add_argument(
        "--max-sample-values",
        type=int,
        default=DEFAULT_MAX_SAMPLE_VALUES,
        help="Per-branch sample cap used for automatic binning (default: 200000)",
    )
    args = parser.parse_args()

    if args.similarity_threshold < 0.0 or args.similarity_threshold > 1.0:
        raise SystemExit("--similarity-threshold must be in [0, 1]")
    if args.top_n < 1:
        raise SystemExit("--top-n must be >= 1")
    if args.workers < 1:
        raise SystemExit("--workers must be >= 1")
    if args.max_sample_values < 0:
        raise SystemExit("--max-sample-values must be >= 0")
    if args.max_files is not None and args.max_files < 1:
        raise SystemExit("--max-files must be >= 1 when set")

    root_files = collect_root_files(
        inputs=args.root_inputs,
        recursive=not args.no_recursive,
        max_files=args.max_files,
    )
    if not root_files:
        raise SystemExit("No .root files were found in the provided input paths")

    outdir = Path(args.output_dir)
    outdir.mkdir(parents=True, exist_ok=True)

    pdf_path = outdir / "3_histograms.pdf"
    metadata_path = outdir / "2_metadata.csv"
    hist_json_path = Path(args.hist_json) if args.hist_json else (outdir / DEFAULT_HIST_JSON)

    print(
        "[INFO] Discovered {} ROOT files from {} input path(s)".format(
            len(root_files), len(args.root_inputs)
        )
    )

    bin_overrides: Dict[str, np.ndarray] = {}
    if args.bins_from_json:
        bin_overrides = load_bin_overrides(Path(args.bins_from_json))
        print(
            "[INFO] Loaded bin overrides for {} branches from {}".format(
                len(bin_overrides), args.bins_from_json
            )
        )

    branches, missing, reference_file = resolve_branches_from_inputs(
        root_files=root_files, tree_name=args.tree, requested=args.branches
    )
    if missing:
        print(f"[WARN] Missing requested branches: {', '.join(missing)}")
    if not branches:
        raise SystemExit("No branches were selected for processing")
    print(
        "[INFO] Using {} branches from reference file {}".format(
            len(branches), reference_file
        )
    )

    worker_count = min(int(args.workers), len(root_files))
    print(
        "[INFO] Starting file-chunk processing with {} worker(s), step_size={}, sample cap={}".format(
            worker_count, args.step_size, args.max_sample_values
        )
    )

    branch_results = process_branches_from_files(
        root_files=[str(p) for p in root_files],
        tree_name=args.tree,
        branches=branches,
        bin_overrides=bin_overrides,
        step_size=args.step_size,
        max_sample_values=int(args.max_sample_values),
        workers=worker_count,
    )

    payload: Dict[str, object] = {
        "root_inputs": [str(Path(p).expanduser()) for p in args.root_inputs],
        "root_files": [str(p) for p in root_files],
        "tree": args.tree,
        "branches": {},
    }
    if len(root_files) == 1:
        payload["root_file"] = str(root_files[0])

    with metadata_path.open("w", newline="") as meta_file:
        metadata_writer = csv.writer(meta_file)
        metadata_writer.writerow(
            [
                "branch",
                "x_min",
                "x_max",
                "bins_total",
                "bins_filled",
                "entries",
                "underflow",
                "overflow",
                "x_log",
                "y_log",
                "useless",
                "sample",
            ]
        )

        with PdfPages(pdf_path) as pdf:
            for name in branches:
                result = branch_results.get(name)
                if result is None:
                    print(f"[WARN] Missing worker result for {name}")
                    continue
                if "error" in result:
                    print(f"[WARN] Failed {name}: {result['error']}")
                    continue

                if result.get("sample", "<empty>") == "<empty>":
                    print(f"[SAMPLE] {name}: <empty>")
                else:
                    print(f"[SAMPLE] {name}: {result.get('sample')}")

                file_errors = result.get("file_errors")
                if isinstance(file_errors, list) and len(file_errors) > 0:
                    print(
                        "[WARN] {}: {} file read error(s). First: {}".format(
                            name, len(file_errors), file_errors[0]
                        )
                    )

                result["forced_bins"] = bool(bin_overrides.get(name) is not None)
                payload["branches"][name] = result
                write_metadata_row(metadata_writer, name, result)
                render_hist_from_payload(
                    name, result, outdir, pdf_writer=pdf, save_png=not args.no_png
                )

    write_hist_payload(hist_json_path, payload)
    print(f"[INFO] Wrote histogram payload: {hist_json_path}")

    if args.compare_json:
        reference_path = Path(args.compare_json)
        reference_payload = load_hist_payload(reference_path)
        rows = compare_hist_payloads(
            reference_payload=reference_payload,
            current_payload=payload,
            threshold=float(args.similarity_threshold),
        )
        compare_csv_path = (
            Path(args.compare_csv) if args.compare_csv else (outdir / DEFAULT_COMPARE_CSV)
        )
        compare_summary_path = (
            Path(args.compare_summary)
            if args.compare_summary
            else (outdir / DEFAULT_COMPARE_SUMMARY)
        )

        write_comparison_csv(compare_csv_path, rows)
        summary_lines = build_compare_summary(
            rows=rows,
            threshold=float(args.similarity_threshold),
            top_n=int(args.top_n),
            reference_label=str(reference_path),
            current_label=str(hist_json_path),
        )
        compare_summary_path.parent.mkdir(parents=True, exist_ok=True)
        compare_summary_path.write_text("\n".join(summary_lines) + "\n")

        print(f"[INFO] Wrote histogram comparison CSV: {compare_csv_path}")
        print(f"[INFO] Wrote histogram comparison summary: {compare_summary_path}")
        for line in summary_lines:
            print(f"[COMPARE] {line}")


if __name__ == "__main__":
    main()

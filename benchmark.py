#!/usr/bin/env python3
"""
Reproducible Git LFS vs native Git clone modes benchmark.

Builds two identical 40-commit repositories served over Smart HTTP + Git LFS Batch API:
  - `plain.git`: 180 source files across `src/backend`, `src/frontend`, `docs` + 8 binary assets
    of 4 MiB each (32 MiB at HEAD), rotated 8 times across the 40 commits (256 MiB total historical
    incompressible binary blobs).
  - `lfs.git`: exact same 40-commit history, with `assets/*.bin` tracked by Git LFS from commit 1.

Part 1 — Measures 7 HTTP clone strategies (4 runs each, median of last 3):
  1. Full `git clone` (plain Git, no LFS)
  2. `git clone` with Git LFS enabled (`git lfs install`)
  3. `GIT_LFS_SKIP_SMUDGE=1 git clone` (LFS pointer-only CI checkout)
  4. Native blobless partial clone: `git clone --filter=blob:none` (plain Git, no LFS)
  4b. Native size-limited partial clone: `git clone --filter=blob:limit=1m` (history of files under 1 MiB stays local)
  5. Native shallow clone: `git clone --depth 1` (plain Git, no LFS)
  6. Native blobless + sparse checkout: `git clone --filter=blob:none --sparse` + `sparse-checkout set src/backend`

After each clone it also runs `git blame` on a file that changed in all 40 commits and
`git log -p -- src/backend`, and counts the HTTP requests those history reads trigger.

Part 2 — Verifies 3 operational & billing traps:
  T1. Double-disk tax: a 32 MiB LFS working tree occupies 64 MiB locally (.git/lfs/objects + checkout).
  T2. 1-byte / 64-byte structured binary edit across 6 commits: Git packfile delta compression (`git gc`)
      vs Git LFS full-copy storage (6 full copies = 60 MiB).
  T3. "Tracked too late" trap: committing a 20 MiB binary in commit 1 and adding `git lfs track` in
      commit 2 leaves all 20 MiB inside `.git/objects` forever (downloaded even with `SKIP_SMUDGE=1`),
      while `git lfs migrate import --everything` rewrites 100% of historical commit SHAs.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import statistics
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

from git_http_lfs_server import start_server

PORT = 18080
BASE_URL = f"http://127.0.0.1:{PORT}"
MIB = 1024 * 1024


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess:
    merged_env = os.environ.copy()
    merged_env.update(
        {
            "GIT_AUTHOR_NAME": "Bench Author",
            "GIT_AUTHOR_EMAIL": "bench@example.com",
            "GIT_COMMITTER_NAME": "Bench Author",
            "GIT_COMMITTER_EMAIL": "bench@example.com",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    if env:
        merged_env.update(env)
    proc = subprocess.run(cmd, cwd=cwd, env=merged_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command {cmd} failed ({proc.returncode}):\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
    return proc


def dir_bytes(root: Path, exclude: set[str] | None = None) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        if exclude and Path(dirpath) == root:
            dirnames[:] = [d for d in dirnames if d not in exclude]
        for f in filenames:
            fp = Path(dirpath) / f
            if not fp.is_symlink():
                total += fp.stat().st_size
    return total


def deterministic_incompressible_bytes(seed_tag: str, size_bytes: int) -> bytes:
    # Deterministic PRNG stream (incompressible like pre-compressed .webp/.zip/.safetensors blobs)
    rng = random.Random(seed_tag)
    return rng.randbytes(size_bytes)


def init_bare_repo(git_root: Path, name: str) -> Path:
    bare = git_root / name
    run(["git", "init", "--bare", "--initial-branch=main", str(bare)])
    run(["git", "config", "http.receivepack", "true"], cwd=bare)
    run(["git", "config", "uploadpack.allowFilter", "true"], cwd=bare)
    run(["git", "config", "uploadpack.allowAnySHA1InWant", "true"], cwd=bare)
    return bare


def populate_history(work: Path, remote_url: str, use_lfs: bool) -> None:
    run(["git", "init", "--initial-branch=main", str(work)])
    run(["git", "remote", "add", "origin", remote_url], cwd=work)
    if use_lfs:
        run(["git", "lfs", "install", "--local"], cwd=work)
        (work / ".gitattributes").write_text("assets/*.bin filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
        run(["git", "add", ".gitattributes"], cwd=work)

    for sub in ("src/backend", "src/frontend", "docs", "assets"):
        (work / sub).mkdir(parents=True, exist_ok=True)

    # Initial 180 source files (~1.2 MiB of realistic source text)
    for i in range(60):
        (work / f"src/backend/service_{i:02d}.py").write_text(
            "\n".join(f"def handler_{i}_{line}(x: int) -> int:\n    return (x * {i + 3}) + {line}" for line in range(120)) + "\n",
            encoding="utf-8",
        )
        (work / f"src/frontend/view_{i:02d}.ts").write_text(
            "\n".join(f"export const metric_{i}_{line} = (v: number) => v * {line + 1};" for line in range(120)) + "\n",
            encoding="utf-8",
        )
        (work / f"docs/adr_{i:02d}.md").write_text(
            f"# Architecture Note {i}\n\n" + ("Decision context and trade-offs for service module.\n" * 80),
            encoding="utf-8",
        )

    bin_revision = 0
    for commit_idx in range(1, 41):
        # Update 8 binary files of 4 MiB each (= 32 MiB) on commits 1, 6, 11, 16, 21, 26, 31, 36 (8 distinct sets = 256 MiB total!)
        if (commit_idx - 1) % 5 == 0:
            bin_revision += 1
            for b in range(8):
                blob = deterministic_incompressible_bytes(f"rev-{bin_revision}-bin-{b}", 4 * MIB)
                (work / f"assets/model_shard_{b:02d}.bin").write_bytes(blob)

        # Modify a few source files on every commit so git blame & log have rich history
        target_py = work / f"src/backend/service_{commit_idx % 60:02d}.py"
        target_py.write_text(target_py.read_text(encoding="utf-8") + f"\n# rev {commit_idx}\n", encoding="utf-8")
        # One file changes in every commit, so `git blame` on it needs 40 historical blobs
        core_py = work / "src/backend/core.py"
        with core_py.open("a", encoding="utf-8") as fh:
            fh.write(f"SETTING_{commit_idx} = {commit_idx * 7}\n")

        dt = f"2026-11-{(commit_idx % 28) + 1:02d}T10:{commit_idx % 60:02d}:00Z"
        run(["git", "add", "-A"], cwd=work)
        run(
            ["git", "commit", "-m", f"Commit {commit_idx}: update service and assets"],
            cwd=work,
            env={"GIT_AUTHOR_DATE": dt, "GIT_COMMITTER_DATE": dt},
        )

    run(["git", "push", "-u", "origin", "main"], cwd=work)


def reset_http_stats() -> None:
    req = urllib.request.Request(f"{BASE_URL}/_reset_stats", data=b"{}", method="POST")
    urllib.request.urlopen(req).read()


def get_http_stats() -> dict[str, int]:
    return json.loads(urllib.request.urlopen(f"{BASE_URL}/_stats").read().decode("utf-8"))


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def measure_clone_mode(tmp_base: Path, label: str, clone_fn, expect_full_assets: bool = True, sparse_only_backend: bool = False) -> dict[str, object]:
    durations_ms: list[float] = []
    last_stats: dict[str, int] = {}
    git_dir_b = 0
    lfs_cache_b = 0
    worktree_b = 0
    blame_ok = False
    offline_old_checkout_ok = False
    asset0_bytes = 0
    history: dict[str, object] = {}

    for run_idx in range(4):
        dest = tmp_base / f"clone_{label}_{run_idx}"
        if dest.exists():
            shutil.rmtree(dest)
        reset_http_stats()
        t0 = time.perf_counter()
        clone_fn(dest)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        durations_ms.append(dt_ms)

        if run_idx == 2:
            # History reads while the server is still reachable: what do they fetch on demand?
            reset_http_stats()
            t1 = time.perf_counter()
            blame_res = run(["git", "blame", "src/backend/core.py"], cwd=dest, check=False)
            blame_ms = (time.perf_counter() - t1) * 1000.0
            blame_stats = get_http_stats()
            reset_http_stats()
            t1 = time.perf_counter()
            log_res = run(["git", "log", "-p", "--", "src/backend"], cwd=dest, check=False)
            log_ms = (time.perf_counter() - t1) * 1000.0
            log_stats = get_http_stats()
            history = {
                "blame_core_py_ms": round(blame_ms, 1),
                "blame_core_py_http_requests": blame_stats["total_http_requests"],
                "blame_core_py_network_kib": round(blame_stats["total_response_bytes"] / 1024, 1),
                "log_p_src_backend_ms": round(log_ms, 1),
                "log_p_src_backend_http_requests": log_stats["total_http_requests"],
                "log_p_src_backend_network_kib": round(log_stats["total_response_bytes"] / 1024, 1),
                "log_p_ok": log_res.returncode == 0,
            }

        if run_idx == 3:
            last_stats = get_http_stats()
            git_dir_b = dir_bytes(dest / ".git")
            lfs_dir = dest / ".git" / "lfs"
            lfs_cache_b = dir_bytes(lfs_dir) if lfs_dir.exists() else 0
            worktree_b = dir_bytes(dest, exclude={".git"})

            asset0 = dest / "assets" / "model_shard_00.bin"
            asset0_bytes = asset0.stat().st_size if asset0.exists() else 0
            if expect_full_assets and not sparse_only_backend:
                assert asset0_bytes == 4 * MIB, f"Expected 4 MiB binary in {label}, got {asset0_bytes}"

            # Check whether full 40-commit history is available for git blame / git rev-list --count HEAD
            rev_count = int(run(["git", "rev-list", "--count", "HEAD"], cwd=dest).stdout.strip())
            blame_res = run(["git", "blame", "src/backend/core.py"], cwd=dest, check=False)
            blame_ok = (rev_count == 40) and (blame_res.returncode == 0)

            # Check offline checkout of historical commit HEAD~20 (simulate offline by breaking remote URL!)
            run(["git", "remote", "set-url", "origin", "http://127.0.0.1:1/offline.git"], cwd=dest)
            co = run(["git", "checkout", "HEAD~20"], cwd=dest, check=False)
            old_asset_size = (dest / "assets" / "model_shard_00.bin").stat().st_size if (dest / "assets" / "model_shard_00.bin").exists() else 0
            offline_old_checkout_ok = (co.returncode == 0) and (old_asset_size == 4 * MIB or sparse_only_backend)
        shutil.rmtree(dest, ignore_errors=True)

    return {
        "median_ms": round(statistics.median(durations_ms[1:]), 1),
        "all_runs_ms": [round(x, 1) for x in durations_ms],
        "network_mib": round(last_stats["total_response_bytes"] / MIB, 2),
        "network_kib": round(last_stats["total_response_bytes"] / 1024, 1),
        "git_pack_mib": round(last_stats["git_response_bytes"] / MIB, 2),
        "lfs_download_mib": round(last_stats["lfs_response_bytes"] / MIB, 2),
        "http_requests": last_stats["total_http_requests"],
        "dot_git_mib": round(git_dir_b / MIB, 2),
        "dot_git_lfs_cache_mib": round(lfs_cache_b / MIB, 2),
        "working_tree_mib": round(worktree_b / MIB, 2),
        "total_disk_mib": round((git_dir_b + worktree_b) / MIB, 2),
        "head_binary_bytes": asset0_bytes,
        "full_40_commit_blame": blame_ok,
        "history_reads_after_clone": history,
        "offline_checkout_head_minus_20": offline_old_checkout_ok,
    }


def run_operational_traps(tmp_base: Path, git_root: Path, lfs_root: Path) -> dict[str, object]:
    traps: dict[str, object] = {}

    # Trap T2: 64-byte header/row edit across 6 revisions of a 10 MiB structured binary
    # Compare server storage in standard Git (after `git gc`) vs Git LFS!
    base_10m = deterministic_incompressible_bytes("structured-fixture-base", 10 * MIB)
    plain_delta_bare = init_bare_repo(git_root, "delta_plain.git")
    lfs_delta_bare = init_bare_repo(git_root, "delta_lfs.git")

    for use_lfs, rname in ((False, "delta_plain.git"), (True, "delta_lfs.git")):
        w = tmp_base / f"work_{rname}"
        run(["git", "init", "--initial-branch=main", str(w)])
        run(["git", "remote", "add", "origin", f"{BASE_URL}/{rname}"], cwd=w)
        if use_lfs:
            run(["git", "lfs", "install", "--local"], cwd=w)
            (w / ".gitattributes").write_text("*.fixture filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
            run(["git", "add", ".gitattributes"], cwd=w)

        buf = bytearray(base_10m)
        for rev in range(1, 7):
            # Modify 64 bytes at offset rev * 4096
            patch = f"REVISION-{rev:04d}-HEADER-UPDATE-PAYLOAD-64B".encode("utf-8").ljust(64, b"X")
            buf[rev * 4096 : rev * 4096 + 64] = patch
            (w / "dataset.fixture").write_bytes(bytes(buf))
            run(["git", "add", "dataset.fixture"], cwd=w)
            run(["git", "commit", "-m", f"Fixture revision {rev}"], cwd=w)
        run(["git", "push", "-u", "origin", "main"], cwd=w)
        shutil.rmtree(w)

    run(["git", "gc", "--aggressive", "--prune=now"], cwd=plain_delta_bare)
    plain_server_mib = round(dir_bytes(plain_delta_bare) / MIB, 2)
    lfs_server_objects_mib = round(dir_bytes(lfs_root / "delta_lfs.git") / MIB, 2)
    traps["T2_small_edit_on_10mib_binary_6_revisions"] = {
        "plain_git_gc_server_mib": plain_server_mib,
        "git_lfs_server_storage_mib": lfs_server_objects_mib,
        "lfs_storage_multiplier": round(lfs_server_objects_mib / plain_server_mib, 2),
    }

    # Trap T3: Committing a 20 MiB binary BEFORE running `git lfs track`!
    late_bare = init_bare_repo(git_root, "tracked_late.git")
    w_late = tmp_base / "work_late"
    run(["git", "init", "--initial-branch=main", str(w_late)])
    run(["git", "remote", "add", "origin", f"{BASE_URL}/tracked_late.git"], cwd=w_late)
    run(["git", "lfs", "install", "--local"], cwd=w_late)

    # Commit 1: Developer forgets `git lfs track` and commits 20 MiB file
    (w_late / "weights.bin").write_bytes(deterministic_incompressible_bytes("oops-20m", 20 * MIB))
    run(["git", "add", "weights.bin"], cwd=w_late)
    run(["git", "commit", "-m", "Add weights.bin"], cwd=w_late)
    c1_before = run(["git", "rev-parse", "HEAD"], cwd=w_late).stdout.strip()

    # Commit 2: Developer realizes mistake, runs `git lfs track "*.bin"` and modifies file
    run(["git", "lfs", "track", "*.bin"], cwd=w_late)
    (w_late / "weights.bin").write_bytes(deterministic_incompressible_bytes("oops-20m-v2", 20 * MIB))
    run(["git", "add", ".gitattributes", "weights.bin"], cwd=w_late)
    run(["git", "commit", "-m", "Track *.bin with LFS"], cwd=w_late)
    c2_before = run(["git", "rev-parse", "HEAD"], cwd=w_late).stdout.strip()
    run(["git", "push", "-u", "origin", "main"], cwd=w_late)

    # Now clone with GIT_LFS_SKIP_SMUDGE=1: commit 1's 20 MiB blob STILL downloads in the Git pack!
    c_late = tmp_base / "clone_late_check"
    reset_http_stats()
    run(["git", "clone", f"{BASE_URL}/tracked_late.git", str(c_late)], env={"GIT_LFS_SKIP_SMUDGE": "1"})
    late_skip_smudge_stats = get_http_stats()

    # Now run `git lfs migrate import --everything --include="*.bin"` and check SHA rewrite!
    run(["git", "lfs", "migrate", "import", "--everything", "--include=*.bin", "--yes"], cwd=w_late)
    revs_after = run(["git", "rev-list", "--reverse", "HEAD"], cwd=w_late).stdout.strip().splitlines()
    c1_after, c2_after = revs_after[0], revs_after[1]

    traps["T3_tracked_after_first_commit"] = {
        "skip_smudge_clone_pack_mib_before_migrate": round(late_skip_smudge_stats["git_response_bytes"] / MIB, 2),
        "commit1_sha_changed_after_migrate": c1_before != c1_after,
        "commit2_sha_changed_after_migrate": c2_before != c2_after,
    }
    shutil.rmtree(w_late, ignore_errors=True)
    shutil.rmtree(c_late, ignore_errors=True)
    return traps


def main() -> None:
    git_ver = run(["git", "--version"]).stdout.strip()
    lfs_ver = run(["git", "lfs", "version"]).stdout.strip().split()[0]

    with tempfile.TemporaryDirectory(prefix="git-lfs-bench-") as td:
        base = Path(td)
        git_root = base / "git_repos"
        lfs_root = base / "lfs_objects"
        git_root.mkdir()
        lfs_root.mkdir()

        srv, _ = start_server(git_root, lfs_root, PORT)
        try:
            plain_bare = init_bare_repo(git_root, "plain.git")
            lfs_bare = init_bare_repo(git_root, "lfs.git")

            populate_history(base / "seed_plain", f"{BASE_URL}/plain.git", use_lfs=False)
            populate_history(base / "seed_lfs", f"{BASE_URL}/lfs.git", use_lfs=True)
            run(["git", "gc"], cwd=plain_bare)
            run(["git", "gc"], cwd=lfs_bare)

            # Verify HEAD binary SHA-256 is byte-for-byte identical between plain and LFS seed repos!
            h_plain = sha256_file(base / "seed_plain" / "assets" / "model_shard_00.bin")
            h_lfs = sha256_file(base / "seed_lfs" / "assets" / "model_shard_00.bin")
            assert h_plain == h_lfs, "Seed repositories diverged!"
            shutil.rmtree(base / "seed_plain")
            shutil.rmtree(base / "seed_lfs")

            modes = {
                "1_full_git_clone": measure_clone_mode(
                    base,
                    "full",
                    lambda d: run(["git", "clone", f"{BASE_URL}/plain.git", str(d)]),
                ),
                "2_git_lfs_clone": measure_clone_mode(
                    base,
                    "lfs",
                    lambda d: (
                        run(["git", "lfs", "install", "--skip-repo"]),
                        run(["git", "clone", f"{BASE_URL}/lfs.git", str(d)]),
                    ),
                ),
                "3_git_lfs_skip_smudge_pointers": measure_clone_mode(
                    base,
                    "lfs_nosmudge",
                    lambda d: run(
                        ["git", "clone", f"{BASE_URL}/lfs.git", str(d)],
                        env={"GIT_LFS_SKIP_SMUDGE": "1"},
                    ),
                    expect_full_assets=False,
                ),
                "4_blobless_partial_clone": measure_clone_mode(
                    base,
                    "blobless",
                    lambda d: run(["git", "clone", "--filter=blob:none", f"{BASE_URL}/plain.git", str(d)]),
                ),
                "4b_blob_limit_1m_partial_clone": measure_clone_mode(
                    base,
                    "bloblimit",
                    lambda d: run(["git", "clone", "--filter=blob:limit=1m", f"{BASE_URL}/plain.git", str(d)]),
                ),
                "5_shallow_clone_depth_1": measure_clone_mode(
                    base,
                    "shallow",
                    lambda d: run(["git", "clone", "--depth", "1", f"{BASE_URL}/plain.git", str(d)]),
                ),
                "6_blobless_sparse_backend_only": measure_clone_mode(
                    base,
                    "sparse",
                    lambda d: (
                        run(["git", "clone", "--filter=blob:none", "--sparse", f"{BASE_URL}/plain.git", str(d)]),
                        run(["git", "sparse-checkout", "set", "src/backend"], cwd=d),
                    ),
                    expect_full_assets=False,
                    sparse_only_backend=True,
                ),
            }

            traps = run_operational_traps(base, git_root, lfs_root)
            traps["T1_lfs_double_disk_at_head"] = {
                "working_tree_mib": modes["2_git_lfs_clone"]["working_tree_mib"],
                "dot_git_lfs_cache_mib": modes["2_git_lfs_clone"]["dot_git_lfs_cache_mib"],
                "lfs_total_disk_mib": modes["2_git_lfs_clone"]["total_disk_mib"],
                "blobless_total_disk_mib": modes["4_blobless_partial_clone"]["total_disk_mib"],
            }

            report = {
                "versions": {"git": git_ver, "git_lfs": lfs_ver},
                "server_footprint_mib": {
                    "plain_bare_git_mib": round(dir_bytes(plain_bare) / MIB, 2),
                    "lfs_bare_git_mib": round(dir_bytes(lfs_bare) / MIB, 2),
                    "lfs_object_store_mib": round(dir_bytes(lfs_root / "lfs.git") / MIB, 2),
                },
                "clone_modes": modes,
                "traps": traps,
            }
            print("=== GIT LFS VS NATIVE GIT CLONE MODES BENCHMARK ===")
            print(json.dumps(report, indent=2))
        finally:
            srv.shutdown()


if __name__ == "__main__":
    main()

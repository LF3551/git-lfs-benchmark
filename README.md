# git-lfs-benchmark

Scripts for the article [Git LFS vs Partial, Shallow and Sparse Clones: Seven Clone Modes Measured](https://www.alekseialeinikov.com/en/blog/topics/programming/git-lfs-vs-partial-shallow-sparse-clone-tested)
([German version](https://www.alekseialeinikov.com/de/blog/topics/programming/git-lfs-vs-partial-shallow-sparse-clone-test)).

Reproducible Docker benchmark comparing `git-lfs` against native Git clone strategies (`--filter=blob:none` blobless partial clone, `--filter=blob:limit=1m` size-limited partial clone, `--depth 1` shallow clone, `--sparse` checkout, and `GIT_LFS_SKIP_SMUDGE=1`) over a real Smart HTTP + Git LFS Batch API server with exact byte and HTTP request accounting.

## What is tested

| Script | What it verifies |
| --- | --- |
| `git_http_lfs_server.py` | Pure-stdlib Smart HTTP server wrapping `git-http-backend` (Protocol v2, partial-clone `--filter` enabled) and implementing the Git LFS Batch API (`POST /info/lfs/objects/batch` + `PUT`/`GET` object storage) with exact per-clone byte and request counters. |
| `benchmark.py` | **Part 1:** Builds two identical 40-commit repositories (`181` source files across `src/backend`, `src/frontend`, `docs` + `8 × 4 MiB = 32 MiB` incompressible binaries at `HEAD`, rotated 8 times = `256 MiB` historical binaries) with and without Git LFS, then measures 7 clone modes (4 runs each, median of last 3): full `git clone`, `git clone` with `git-lfs`, `GIT_LFS_SKIP_SMUDGE=1`, `git clone --filter=blob:none`, `git clone --filter=blob:limit=1m`, `git clone --depth 1`, and `git clone --filter=blob:none --sparse` (`src/backend` only). Verifies network MiB, `.git` + `.git/lfs` + working-tree disk MiB, and offline historical checkout (`HEAD~20`). After each clone it runs `git blame` on a file that changed in all 40 commits and `git log -p -- src/backend`, and counts the HTTP requests those history reads trigger. **Part 2:** Verifies 3 operational traps: the `.git/lfs` + working-tree double copy on disk, 64-byte edits across 6 commits of a `10 MiB` binary (`git gc` delta compression vs 6 full LFS copies), and committing a `20 MiB` binary before running `git lfs track` (pack leak under `GIT_LFS_SKIP_SMUDGE=1` + 100% commit SHA rewrite under `git lfs migrate import --everything`). |

## Versions

Alpine Linux `3.25` (`alpine:3.25`), Git `2.56.1`, Git LFS `3.8.1`, Python 3 (stdlib only).

## Run

Requires Docker with Docker Compose.

```bash
docker compose run --rm bench
docker compose down -v
```

## Limits

Single-container loopback runs verify exact HTTP payload bytes, HTTP request counts, `.git` / `.git/lfs` / working-tree disk footprints, delta-compression ratios, and history/blame semantics; absolute wall-clock milliseconds reflect local container loopback rather than wide-area internet latency.

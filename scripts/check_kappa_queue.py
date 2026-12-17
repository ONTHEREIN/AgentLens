#!/usr/bin/env python3
"""Build and verify the kappa evidence bundle for queue q12150212131.

The bundle is a byte-faithful copy of the 30 source trace rows, one per queue
item, with a provenance field added.  It exists because a single replay run can
never contain 30 distinct trace keys (a 12-case run has at most 12 rows), so
"all queue keys appear in the freeze run" is impossible by construction.

Usage (from the repository root):
    python scripts/check_kappa_queue.py build \
        --queue reviews/queues.json --queue-id q12150212131 \
        --runs results --bundle reviews/kappa_traces.jsonl \
        --report /tmp/kappa_check.json \
        --sealed-ids <path/to/sealed-case-ids.txt> \
        --freeze-run 20261215-0204-4a4f

    python scripts/check_kappa_queue.py verify \
        --queue reviews/queues.json --queue-id q12150212131 \
        --runs results --bundle reviews/kappa_traces.jsonl \
        --report /tmp/kappa_check.json \
        --sealed-ids <path/to/sealed-case-ids.txt> \
        --freeze-run 20261215-0204-4a4f

`build` writes the bundle and checks it; `verify` re-checks an existing bundle
without writing.  Both exit non-zero on any failed assertion.

Checks:
 1. each queue trace_key is found exactly once in its own source run's
    traces.jsonl; provenance records (source_run, line_no, source_line_sha256);
 2. every bundle row reproduces the queue key from sha256(case_id, answer,
    spans), stripped of timing fields -- 30/30 must self-verify;
 3. every bundle row's original fields are deep-equal to the source line;
 4. the bundle and the sealed set share no case_id; a missing sealed id list
    prints "skipped" and is recorded as skipped, never as a pass;
 5. `verify` asserts the bundle's sha256 against the committed `.sha256` file
    before comparing with the freeze run, so it checks the committed bundle,
    not one regenerated that day;
 6. report how many queue keys the freeze run contains, splitting "case
    missing" (no row of that case at all) from "key changed" (the case has a
    row but its trace_key differs), and list both.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentlens.audit import trace_key  # noqa: E402


def load_queue(path: Path, queue_id: str) -> list[dict]:
    queues = json.loads(path.read_text(encoding="utf-8"))
    matches = [queue for queue in queues if queue.get("id") == queue_id]
    if len(matches) != 1:
        # Never take the first of several: a duplicate id would produce a
        # plausible hash chain from the wrong object.
        raise SystemExit(f"expected exactly one queue {queue_id} in {path}, got {len(matches)}")
    return matches[0]["items"]


def find_row(run_dir: Path, key: str) -> tuple[int, dict, str]:
    """Return (1-based line_no, row, sha256 of the raw line) for the single match."""
    path = run_dir / "traces.jsonl"
    matches: list[tuple[int, dict, str]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, 1):
            raw = raw.rstrip("\n")
            row = json.loads(raw)
            if trace_key(row) == key:
                matches.append((line_no, row, hashlib.sha256(raw.encode("utf-8")).hexdigest()))
    if len(matches) != 1:
        raise SystemExit(f"{path}: {len(matches)} rows match key {key}, expected exactly 1")
    return matches[0]


def build_bundle(items: list[dict], runs: Path) -> list[dict]:
    bundle: list[dict] = []
    seen: set[str] = set()
    for item in items:
        key = item["trace_key"]
        if key in seen:
            raise SystemExit(f"duplicate queue key {key}")
        seen.add(key)
        line_no, row, line_sha = find_row(runs / item["run_id"], key)
        if row["case_id"] != item["case_id"]:
            raise SystemExit(f"{key}: queue case_id {item['case_id']} != source {row['case_id']}")
        bundle.append(
            {
                **row,
                "provenance": {
                    "source_run": item["run_id"],
                    "line_no": line_no,
                    "source_line_sha256": line_sha,
                },
            }
        )
    return bundle


def verify_bundle(bundle: list[dict], items: list[dict], runs: Path) -> list[dict]:
    """Recompute every key and re-read every source line; return per-row check rows."""
    by_key = {item["trace_key"]: item for item in items}
    checks = []
    for row in bundle:
        key = trace_key(row)
        item = by_key.get(key)
        if item is None:
            raise SystemExit(f"bundle row key {key} is not in the queue")
        prov = row.get("provenance") or {}
        source = runs / prov["source_run"] / "traces.jsonl"
        with source.open("r", encoding="utf-8") as fh:
            raw_lines = fh.read().splitlines()
        if not (1 <= prov["line_no"] <= len(raw_lines)):
            raise SystemExit(f"{key}: provenance line_no {prov['line_no']} out of range")
        raw = raw_lines[prov["line_no"] - 1]
        if hashlib.sha256(raw.encode("utf-8")).hexdigest() != prov["source_line_sha256"]:
            raise SystemExit(f"{key}: source line sha256 mismatch at {source}:{prov['line_no']}")
        src_row = json.loads(raw)
        original = {k: v for k, v in row.items() if k != "provenance"}
        if original != src_row:
            raise SystemExit(f"{key}: bundle row is not the source row (fields differ)")
        if key != item["trace_key"]:
            raise SystemExit(f"{key}: recomputed key != queue key")
        checks.append({"trace_key": key, "case_id": row["case_id"], "ok": True})
    missing = set(by_key) - {c["trace_key"] for c in checks}
    if missing:
        raise SystemExit(f"bundle misses {len(missing)} queue keys: {sorted(missing)[:5]}...")
    return checks


def sealed_check(bundle: list[dict], sealed_ids: Path | None) -> dict:
    """Return {"status": "checked", "ids": n, "intersection": 0} or a skipped record.

    A missing list is not a pass: the caller must print and record "skipped",
    never "0 intersection".
    """
    if sealed_ids is None or not sealed_ids.exists():
        reason = "file not found" if sealed_ids else "no --sealed-ids given"
        return {"status": "skipped", "reason": reason, "ids": None, "intersection": None}
    ids = {line.strip() for line in sealed_ids.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")}
    overlap = ids & {row["case_id"] for row in bundle}
    if overlap:
        raise SystemExit(f"bundle overlaps sealed set on {sorted(overlap)}")
    return {"status": "checked", "ids": len(ids), "intersection": 0}


def freeze_check(bundle: list[dict], runs: Path, run_id: str | None) -> dict:
    if not run_id:
        return {"run_id": None, "hit": None, "missing": None, "case_missing": None, "key_changed": None}
    path = runs / run_id / "traces.jsonl"
    if not path.exists():
        return {"run_id": run_id, "hit": None, "missing": None, "case_missing": None, "key_changed": None, "error": "run not found"}
    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            rows.append(json.loads(line))
    keys = {trace_key(row) for row in rows}
    freeze_cases = {(row["case_id"], row.get("turn", 0)) for row in rows}
    hits = 0
    case_missing: list[dict] = []
    key_changed: list[dict] = []
    for row in bundle:
        key = trace_key(row)
        if key in keys:
            hits += 1
        elif (row["case_id"], row.get("turn", 0)) in freeze_cases:
            key_changed.append({"trace_key": key, "case_id": row["case_id"], "turn": row.get("turn", 0), "run_id": row["provenance"]["source_run"]})
        else:
            case_missing.append({"trace_key": key, "case_id": row["case_id"], "turn": row.get("turn", 0), "run_id": row["provenance"]["source_run"]})
    return {
        "run_id": run_id,
        "rows": len(rows),
        "distinct_keys": len(keys),
        "hit": hits,
        "missing": len(case_missing) + len(key_changed),
        "case_missing": case_missing,
        "key_changed": key_changed,
    }



def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["build", "verify"])
    ap.add_argument("--queue", type=Path, required=True)
    ap.add_argument("--queue-id", required=True)
    ap.add_argument("--runs", type=Path, required=True)
    ap.add_argument("--bundle", type=Path, required=True)
    ap.add_argument("--report", type=Path, required=True)
    ap.add_argument("--bundle-sha256", type=Path,
                    help="file holding the committed bundle sha256 (default: <bundle>.sha256)")
    ap.add_argument("--sealed-ids", type=Path)
    ap.add_argument("--freeze-run")
    args = ap.parse_args()

    items = load_queue(args.queue, args.queue_id)
    sha_path = args.bundle_sha256 or Path(str(args.bundle) + ".sha256")
    if args.mode == "build":
        bundle = build_bundle(items, args.runs)
        with args.bundle.open("w", encoding="utf-8") as fh:
            for row in bundle:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"bundle written: {args.bundle} ({len(bundle)} rows)")
        actual_sha = hashlib.sha256(args.bundle.read_bytes()).hexdigest()
        with sha_path.open("w", encoding="utf-8") as fh:
            fh.write(f"{actual_sha}  {args.bundle.name}\n")
        print(f"bundle sha256 written: {sha_path} ({actual_sha})")
    else:
        # Hash first: verify must check the committed bundle, not a re-parse of
        # whatever bytes happen to be there that day.
        actual_sha = hashlib.sha256(args.bundle.read_bytes()).hexdigest()
        if not sha_path.exists():
            raise SystemExit(f"bundle sha256 file missing: {sha_path}; refusing to verify an unreferenced bundle")
        expected_sha = sha_path.read_text(encoding="utf-8").split()[0]
        if actual_sha != expected_sha:
            raise SystemExit(f"bundle sha256 mismatch: {actual_sha} != committed {expected_sha}")
        print(f"bundle sha256 matches committed value: {actual_sha}")
        bundle = [json.loads(line) for line in args.bundle.read_text(encoding="utf-8").splitlines() if line.strip()]

    checks = verify_bundle(bundle, items, args.runs)
    print(f"self-verify: {len(checks)}/{len(items)} passed")

    sealed = sealed_check(bundle, args.sealed_ids)
    if sealed["status"] == "checked":
        print(f"sealed check: checked {sealed['ids']} case ids, intersection {sealed['intersection']}")
    else:
        print(f"sealed check: skipped ({sealed['reason']})")

    freeze = freeze_check(bundle, args.runs, args.freeze_run)
    if freeze["hit"] is not None:
        print(f"freeze run {freeze['run_id']}: {freeze['rows']} rows, {freeze['distinct_keys']} distinct keys, "
              f"queue hit {freeze['hit']}/{len(items)}, missing {freeze['missing']} "
              f"(case missing {len(freeze['case_missing'])}, key changed {len(freeze['key_changed'])})")
    elif freeze.get("error"):
        print(f"freeze run {freeze['run_id']}: {freeze['error']}")

    dist = Counter(row["case_id"] for row in bundle)
    print(f"queue covers {len(dist)} cases with {len(bundle)} traces")
    for case_id, n in sorted(dist.items()):
        print(f"  {case_id}: {n}")

    report = {
        "queue_id": args.queue_id,
        "bundle": str(args.bundle),
        "bundle_sha256": actual_sha,
        "bundle_sha256_file": str(sha_path),
        "rows": len(bundle),
        "self_verify": f"{len(checks)}/{len(items)}",
        "sealed": sealed,
        "freeze": freeze,
        "distribution": dict(sorted(dist.items())),
        "cases_covered": len(dist),
    }
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"report written: {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

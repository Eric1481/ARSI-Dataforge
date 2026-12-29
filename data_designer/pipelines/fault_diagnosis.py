"""Freeze an AFD auto dataset as a native FD scenario release for a Gym adapter."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from data_designer.pipelines.envsynth import package
from data_designer.pipelines.envsynth.gym_contract import compute_fingerprint
from data_designer.pipelines.envsynth.serialization import json_bytes, jsonl_bytes


REF_ID = "ascend-fd-fault-library"
SCHEMA = "afd-raw-v1"
SPLITS = ("search_train", "validation", "holdout")
MIB = 1024 * 1024
FD_MAX_PACKAGE_SIZE_MB = 2048
FD_MAX_MEMBERS = 50_000
FD_MAX_MEMBER_BYTES = 64 * MIB
METADATA_MEMBERS = 3  # manifest.json, tasks.jsonl, audit/split_plan.json


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def split_tasks(cards, plan: Path | None, seed: int, smoke: bool):
    # AFD load_dataset enforces one row per incident group.
    ids = [card["id"] for card in cards]
    if smoke:
        return dict(search_train=ids, validation=[], holdout=[])
    if plan is not None:
        splits = json.loads(plan.read_text(encoding="utf-8-sig"))
        if not isinstance(splits, dict) or set(splits) != set(SPLITS):
            raise ValueError(f"Expected exactly these splits: {SPLITS}")
        if not all(
            isinstance(v, list) and v and all(isinstance(k, str) for k in v)
            for v in splits.values()
        ):
            raise ValueError("Each split must be a nonempty array of IDs")
        if sorted(k for v in splits.values() for k in v) != sorted(ids):
            raise ValueError("Split plan must cover every FD task exactly once")
        return splits
    if len(cards) < 3:
        raise ValueError(
            "Need at least three incidents for RSI, or use --smoke for loading only"
        )
    ordered = sorted(cards, key=lambda c: sha(json_bytes([seed, c["group_id"]])))
    keys = [c["id"] for c in ordered]
    n = max(1, round(len(keys) / 5))
    return dict(
        search_train=keys[: -2 * n], validation=keys[-2 * n : -n], holdout=keys[-n:]
    )


def check_size(label: str, size: int, limit: int):
    if size > limit:
        raise ValueError(
            f"{label} exceeds limit: {size} bytes ({size / MIB:.2f} MiB) "
            f"> {limit} bytes ({limit / MIB:.2f} MiB)"
        )


def read_evidence(root: Path, case, card, files, total, max_bytes):
    task_id = case["id"]
    if not re.fullmatch(r"Q[a-zA-Z0-9_-]+", task_id) or case.get("file") != task_id:
        raise ValueError(f"Expected a Q... directory matching task ID {task_id!r}")
    folder = root / task_id
    if (
        root.is_symlink()
        or folder.is_symlink()
        or not folder.is_dir()
        or folder.resolve() != root.resolve() / task_id
    ):
        raise ValueError(f"Invalid attachment directory for {task_id}")
    # Recompute AFD's directory digest over the exact bytes placed in the archive.
    digest = hashlib.sha256()
    paths = []
    for path in folder.rglob("*"):
        if path.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
            raise ValueError(f"Linked attachment: {path}")
        if path.is_dir():
            continue
        name = path.relative_to(folder).as_posix()
        if (
            not path.is_file()
            or not re.fullmatch(r"worker-\d+/.+", name)
            or "\\" in name
            or ":" in name
        ):
            raise ValueError(f"Unexpected attachment: {name!r}")
        if path.name.casefold() in {
            "diag_report.json",
            "evaluation.jsonl",
            "oracle.jsonl",
        }:
            raise ValueError(f"Private artifact in attachment: {name!r}")
        paths.append((name, path))
    if not paths:
        raise ValueError(f"No worker logs for {task_id}")
    for name, path in sorted(paths):
        size = path.stat().st_size
        member = f"evidence/{task_id}/{name}"
        count = len(files) + 1 + METADATA_MEMBERS
        if count > FD_MAX_MEMBERS:
            raise ValueError(
                f"ZIP member count at {member} exceeds limit: {count} > {FD_MAX_MEMBERS} "
                f"(including {METADATA_MEMBERS} metadata files)"
            )
        check_size(f"ZIP member size at {member}", size, FD_MAX_MEMBER_BYTES)
        check_size(f"ZIP uncompressed size at {member}", total + size, max_bytes)
        with path.open("rb") as stream:
            data = stream.read(size + 1)
        if len(data) != size:
            raise ValueError(f"Attachment size changed during packaging: {member}")
        total += len(data)
        encoded = name.encode()
        digest.update(
            len(encoded).to_bytes(8, "big") + encoded + hashlib.sha256(data).digest()
        )
        files[member] = data
    if (
        sha(json.dumps(case, sort_keys=True).encode() + digest.digest())
        != card["input_sha256"]
    ):
        raise ValueError(f"Attachment or question changed: {task_id}")
    return total, digest.hexdigest()


def build(
    dataset: Path,
    out: Path,
    *,
    load_dataset,
    plan=None,
    seed=42,
    smoke=False,
    max_package_size_mb: int = FD_MAX_PACKAGE_SIZE_MB,
):
    """Use the product's trusted load_dataset function to validate schema and scoring rules."""
    if max_package_size_mb <= 0:
        raise ValueError("--max-package-size-mb must be a positive integer in MiB")
    max_bytes = max_package_size_mb * MIB
    if out.exists() or out.resolve().is_relative_to(dataset.resolve()):
        raise ValueError("Choose a new release directory outside the source dataset")
    if plan and smoke:
        raise ValueError("Cannot combine a fixed split plan with --smoke")
    cases, indexed, meta = load_dataset(dataset)
    cards = [indexed[key] for key in cases]
    if not cards or any(
        c["source"] != "fd_fault_library" or c["input_mode"] != "raw" for c in cards
    ):
        raise ValueError("Provide a nonempty FD raw-only auto dataset")
    for card in cards:
        metrics = {
            rule["metric"] for rules in card["evaluation"].values() for rule in rules
        }
        if not any(
            m.endswith("_exact") or m in {"code_set_f1", "event_set_f1"}
            for m in metrics
        ):
            raise ValueError(f"No fields for fd_summary_exact: {card['id']}")
    splits = split_tasks(cards, plan, seed, smoke)
    files = {}
    tasks = []
    seen = set()
    total = 0
    for key, case in cases.items():
        total, digest = read_evidence(
            dataset / "public", case, indexed[key], files, total, max_bytes
        )
        if digest in seen:
            raise ValueError(f"Duplicate attachment content for {case['id']}")
        seen.add(digest)
        tasks.append(dict(task_id=case["id"], goal=case["question"], file=case["file"]))

    log_count = len(files)
    files["audit/split_plan.json"] = json_bytes(splits)
    files["tasks.jsonl"] = jsonl_bytes(tasks)
    # The shared fingerprint excludes tasks.jsonl. Bind questions and scoring
    # rules separately so a changed question or oracle invalidates Gym caches.
    fp = compute_fingerprint(REF_ID, 1, SCHEMA, files)
    oracle = jsonl_bytes(dict(task_id=c["id"], reference=c) for c in cards)
    pin = dict(tasks_sha256=sha(files["tasks.jsonl"]), oracle_sha256=sha(oracle))
    manifest = dict(
        ref_id=REF_ID,
        version=1,
        profile=SCHEMA,
        package_schema=SCHEMA,
        fingerprint=fp,
        tasks_sha256=pin["tasks_sha256"],
        input_root="evidence",
        verifier="afd-evaluation-v1",
        reward_metric="fd_summary_exact",
        smoke_only=smoke,
    )
    files["manifest.json"] = json_bytes(manifest)
    raw_bytes = sum(map(len, files.values()))
    check_size("ZIP uncompressed size including metadata", raw_bytes, max_bytes)
    archive = package.deterministic_zip_bytes(files)
    check_size("ZIP compressed size", len(archive), max_bytes)
    # Keep only hashes of the originals while the shared reader expands the ZIP.
    expected = {name: sha(data) for name, data in files.items()}
    del files
    files = package.read_env_package_zip_bytes(
        archive,
        max_members=FD_MAX_MEMBERS,
        max_member_bytes=FD_MAX_MEMBER_BYTES,
        max_uncompressed_bytes=max_bytes,
        max_compressed_bytes=max_bytes,
    )
    if {name: sha(data) for name, data in files.items()} != expected:
        raise ValueError("ZIP round trip failed")
    report = dict(
        status="structural-checks-only",
        tasks=len(tasks),
        log_files=log_count,
        log_bytes=total,
        uncompressed_bytes=raw_bytes,
        zip_bytes=len(archive),
        splits={k: len(v) for k, v in splits.items()},
        split_method="smoke" if smoke else "explicit" if plan else "group-sha256",
        seed=None if smoke or plan else seed,
    )
    card_text = (
        f"# {REF_ID}\n\n{SCHEMA}, {len(tasks)} raw FD tasks, {total} evidence bytes.\n\n"
        "Preview only. Source agreement metric: fd_summary_exact. "
        "No agent run, privacy review or semantic quality approval is implied. "
        "Keep the full release, holdout and oracle on the trusted host.\n"
    )
    bundle = package.EnvPackageBundle(
        manifest=manifest,
        files=files,
        tasks=tasks,
        anchors=[],
        content_fingerprint=fp,
        zip_bytes=archive,
        asset_sha256=sha(archive),
        sidecars={
            "oracle.jsonl": oracle,
            "oracle.pin.json": json_bytes(pin),
            "quality_report.json": json_bytes(report),
            "data_card.md": card_text.encode(),
        },
    )
    return package.write_release(
        str(out),
        bundle,
        extra_record={
            "dataset_version": sha(
                json_bytes([bundle.asset_sha256, pin["oracle_sha256"]])
            ),
            "oracle_sha256": pin["oracle_sha256"],
            "source": meta,
            "status": "preview",
            "quality": report,
        },
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--dataset", required=True, type=Path)
    cli.add_argument("--release-dir", required=True, type=Path)
    cli.add_argument(
        "--max-package-size-mb",
        type=int,
        default=FD_MAX_PACKAGE_SIZE_MB,
        help="FD ZIP limit in MiB, applied both before and after compression (default: %(default)s)",
    )
    cli.add_argument(
        "--afd-root",
        required=True,
        type=Path,
        help="Trusted ai-fault-diagnose checkout",
    )
    group = cli.add_mutually_exclusive_group()
    group.add_argument("--split-plan", type=Path)
    group.add_argument(
        "--smoke", action="store_true", help="All tasks in search_train, no promotion"
    )
    group.add_argument("--seed", type=int, default=42)
    args = cli.parse_args()
    root = args.afd_root.resolve()
    if not (root / "eval/run_evaluation.py").is_file():
        cli.error("--afd-root must be a trusted AFD source checkout")
    sys.path.insert(0, str(root))
    from eval.run_evaluation import load_dataset

    try:
        record = build(
            args.dataset,
            args.release_dir,
            load_dataset=load_dataset,
            plan=args.split_plan,
            seed=args.seed,
            smoke=args.smoke,
            max_package_size_mb=args.max_package_size_mb,
        )
    except (ValueError, OSError, KeyError, TypeError, package.EnvPackageError) as exc:
        cli.error(str(exc))
    print(json.dumps(record["quality"], indent=2))


if __name__ == "__main__":
    main()

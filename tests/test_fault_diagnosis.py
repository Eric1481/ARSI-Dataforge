"""Native FD packaging tests, independent of optional product checkouts."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from data_designer.pipelines.fault_diagnosis import build, package, sha, split_tasks


def fixture_dataset(root, count=5):
    cases, cards = {}, {}
    for i in range(count):
        key = f"Q{i}"
        case = {"id": key, "question": "请诊断故障", "file": key}
        name = b"worker-0/job/log.bin"
        path = root / "public" / key / name.decode()
        path.parent.mkdir(parents=True)
        data = bytes([i]) + b"\xff\r\n"
        path.write_bytes(data)
        log_digest = hashlib.sha256(
            len(name).to_bytes(8, "big") + name + hashlib.sha256(data).digest()
        )
        cases[key,] = case
        cards[key,] = dict(
            id=key,
            group_id=f"group-{i}",
            source="fd_fault_library",
            input_mode="raw",
            input=case,
            reference_answer="private-marker",
            evaluation={"root_device": [{"metric": "root_target_exact"}]},
            input_sha256=sha(
                json.dumps(case, sort_keys=True).encode() + log_digest.digest()
            ),
        )
    return cases, cards, {}


def test_native_release(tmp_path):
    src = tmp_path / "src"
    data = fixture_dataset(src)
    a, b = tmp_path / "a", tmp_path / "b"
    for out in (a, b):
        build(src, out, load_dataset=lambda _: data)
    for name in ("package.zip", "release.json", "oracle.pin.json", "oracle.jsonl"):
        assert (a / name).read_bytes() == (b / name).read_bytes()
    archive = (a / "package.zip").read_bytes()
    files = package.read_env_package_zip_bytes(archive)
    assert len(files) == 8
    assert not any(b"private-marker" in content for content in files.values())
    assert files["evidence/Q2/worker-0/job/log.bin"] == b"\x02\xff\r\n"
    splits = json.loads(files["audit/split_plan.json"])
    assert sorted(map(len, splits.values())) == [1, 1, 3]
    assert sorted(k for ids in splits.values() for k in ids) == [
        f"Q{i}" for i in range(5)
    ]
    oracle = (a / "oracle.jsonl").read_bytes()
    assert json.loads(oracle.splitlines()[2])["reference"] == data[1]["Q2",]
    assert json.loads((a / "oracle.pin.json").read_bytes()) == {
        "tasks_sha256": sha(files["tasks.jsonl"]),
        "oracle_sha256": sha(oracle),
    }
    assert json.loads((a / "release.json").read_bytes())["assetSha256"] == sha(archive)
    with pytest.raises(ValueError, match="new release directory"):
        build(src, a, load_dataset=lambda _: data)


def test_private_change_invalidates_identity(tmp_path):
    src = tmp_path / "src"
    data = fixture_dataset(src, 1)
    card = data[1]["Q0",]
    first = build(src, tmp_path / "a", smoke=True, load_dataset=lambda _: data)
    card["reference_answer"] = "updated-private-marker"
    second = build(src, tmp_path / "b", smoke=True, load_dataset=lambda _: data)
    assert first["assetSha256"] == second["assetSha256"]
    assert first["dataset_version"] != second["dataset_version"]
    card["evaluation"] = {"cause": [{"metric": "cause_agreement"}]}
    with pytest.raises(ValueError, match="No fields"):
        build(src, tmp_path / "c", smoke=True, load_dataset=lambda _: data)


def test_split_and_input_fail_closed(tmp_path):
    src = tmp_path / "src"
    data = fixture_dataset(src, 3)
    cards = list(data[1].values())
    plan = tmp_path / "plan.json"
    chosen = dict(search_train=["Q2"], validation=["Q1"], holdout=["Q0"])
    plan.write_text(json.dumps(chosen))
    assert split_tasks(cards, plan, 42, False) == chosen
    chosen["holdout"] = ["Q1"]
    plan.write_text(json.dumps(chosen))
    with pytest.raises(ValueError, match="exactly once"):
        split_tasks(cards, plan, 42, False)
    with pytest.raises(ValueError, match="three incidents"):
        split_tasks(cards[:1], None, 42, False)
    (src / "public/Q0/worker-0/job/log.bin").write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        build(src, tmp_path / "out", load_dataset=lambda _: data)
    assert not (tmp_path / "out").exists()


def test_product_auto_cli(tmp_path):
    """Use a real auto build if the trusted AFD checkout is available."""
    root = Path(__file__).resolve().parents[1]
    afd = Path(os.environ.get("AFD_ROOT", root.parent / "ai-fault-diagnose")).resolve()
    if not (afd / "eval/build_dataset.py").is_file():
        pytest.skip("Set AFD_ROOT to run the product integration test")
    src, out = tmp_path / "dataset", tmp_path / "out"
    subprocess.run(
        [
            sys.executable,
            "eval/build_dataset.py",
            "auto",
            "--fault-root",
            "eval/examples/fd",
            "--out",
            str(src),
        ],
        cwd=afd,
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "data_designer.pipelines.fault_diagnosis",
            "--afd-root",
            str(afd),
            "--dataset",
            str(src),
            "--release-dir",
            str(out),
            "--smoke",
        ],
        cwd=root,
        check=True,
    )
    files = package.read_env_package_zip_bytes((out / "package.zip").read_bytes())
    assert json.loads(files["manifest.json"])["smoke_only"]
    case = json.loads((src / "public/candidates.jsonl").read_bytes())
    row = json.loads(files["tasks.jsonl"])
    assert row == {
        "task_id": case["id"],
        "goal": case["question"],
        "file": case["file"],
    }
    assert json.loads((out / "oracle.jsonl").read_bytes())["reference"] == json.loads(
        (src / "private/evaluation.jsonl").read_bytes()
    )

import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

from PIL import Image

from atlabel import workflow
from atlabel.project import get_guideline, load_project

from helpers import box_object, rows, view_all


def run_cli(*args, expect=0, cwd=None):
    env = {**os.environ, "PYTHONUTF8": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "atlabel.cli", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, cwd=cwd,
    )
    if expect is not None:
        assert proc.returncode == expect, f"exit={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    return proc


def pick_images_for_splits(src: Path, seed: str, val_ratio: float, per_split: int = 2):
    train: list[str] = []
    val: list[str] = []
    n = 0
    while len(train) < per_split or len(val) < per_split:
        buf = io.BytesIO()
        color = ((n * 37) % 256, (n * 71) % 256, (n * 113) % 256)
        Image.new("RGB", (640, 480), color).save(buf, format="JPEG", quality=90)
        data = buf.getvalue()
        item_id = hashlib.sha256(data).hexdigest()[:16]
        bucket = int(hashlib.sha256(f"{seed}:item:{item_id}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        split = "val" if bucket < val_ratio else "train"
        if split == "val" and len(val) < per_split:
            val.append(f"val_{n}.jpg")
        elif split == "train" and len(train) < per_split:
            train.append(f"train_{n}.jpg")
        else:
            n += 1
            continue
        (src / f"{split}_{n}.jpg").write_bytes(data)
        n += 1
    return train, val


def test_cli_init_config_status_and_export_roundtrip(tmp_path):
    src = tmp_path / "images_src"
    src.mkdir()
    train_names, val_names = pick_images_for_splits(src, "atlabel-split-v1", 0.5)
    assert len(train_names) == 2 and len(val_names) == 2 and len(list(src.glob("*.jpg"))) == 4
    proj_dir = tmp_path / "cli_proj"

    init = run_cli("init", str(proj_dir), str(src), "--val-ratio", "0.5", "--name", "cli-demo")
    report = json.loads(init.stdout)
    assert report["ok"] is True and report["ingest"]["new_items"] == 4
    assert (proj_dir / "project.yaml").is_file()

    status = json.loads(run_cli("status", str(proj_dir)).stdout)
    assert status["ok"] is True and status["status"]["counts"]["queued"] == 4
    assert status["status"]["project"] == "cli-demo"

    cfg_show = json.loads(run_cli("config", "show", str(proj_dir)).stdout)
    assert cfg_show["config"]["split"]["val_ratio"] == 0.5

    run_cli("config", "set", str(proj_dir), "--rework-limit", "3", "--scan-mode", "fine", "--group-range", "RS:2215-2314")
    cfg_set = json.loads(run_cli("config", "show", str(proj_dir)).stdout)["config"]
    assert cfg_set["rework_limit"] == 3 and cfg_set["scan"]["mode"] == "fine"
    assert cfg_set["split"]["group_ranges"] == [{"group": "RS", "start": 2215, "end": 2314}]
    guide = get_guideline(load_project(proj_dir))
    assert guide["version"] == cfg_set["guideline_version"]
    assert "最多 3 轮自动返工" in guide["text"] and "最多 2 轮" not in guide["text"]
    assert guide["text"] == (proj_dir / "guideline.md").read_text(encoding="utf-8")
    bad_cfg = run_cli("config", "set", str(proj_dir), "--val-ratio", "1.5", expect=2)
    assert "CONFIG_INVALID" in bad_cfg.stderr

    hints_zip = tmp_path / "hints.zip"
    import zipfile

    with zipfile.ZipFile(hints_zip, "w") as zf:
        zf.writestr("readme.txt", "2215-2314 场地 RS\n2315-2508 场地 BS\n".encode("utf-8"))
    hints = json.loads(run_cli("split", "suggest", str(hints_zip)).stdout)
    assert [(h["group"], h["start"], h["end"]) for h in hints["hints"]] == [("场地 RS", 2215, 2314), ("场地 BS", 2315, 2508)]

    proj = load_project(proj_dir)
    for _ in range(4):
        claim = workflow.claim_items(proj, kind="first", limit=1)["claims"][0]
        item_id, claim_id = claim["item_id"], claim["claim_id"]
        view_all(proj, item_id, claim_id)
        obj = box_object(0.2, 0.2, 0.6, 0.6)
        workflow.preview_annotation(proj, item_id, claim_id, [obj])
        workflow.submit_annotation(proj, item_id, claim_id, 0, f"cli-{item_id}", [obj])
        workflow.review_item(proj, item_id, "accepted", reviewer="tester", expected_revision=1)

    stats = json.loads(run_cli("stats", str(proj_dir)).stdout)
    assert stats["items"]["by_status"]["accepted"] == 4
    assert stats["items"]["by_split"] == {"train": 2, "val": 2}

    exported = json.loads(run_cli("export", str(proj_dir), "--export-id", "cli_exp").stdout)
    assert exported["ok"] is True and exported["counts"]["exported_total"] == 4
    assert exported["counts"]["train"] == 2 and exported["counts"]["val"] == 2
    out_dir = proj.exports_dir / "cli_exp"
    assert (out_dir / "data.yaml").is_file()

    validated = json.loads(run_cli("validate-export", str(out_dir)).stdout)
    assert validated["ok"] is True

    yaml_path = out_dir / "data.yaml"
    yaml_path.write_text(yaml_path.read_text(encoding="utf-8").replace("nc: 21", "nc: 20"), encoding="utf-8")
    bad_validate = run_cli("validate-export", str(out_dir), expect=1)
    assert json.loads(bad_validate.stdout)["ok"] is False

    bad_export = run_cli("export", str(proj_dir), "--export-id", "../evil", expect=1)
    assert "EXPORT_INVALID" in bad_export.stderr
    dup_export = run_cli("export", str(proj_dir), "--export-id", "cli_exp", expect=1)
    assert "EXPORT_INVALID" in dup_export.stderr

    rows_export = rows(proj, "SELECT export_id, total FROM exports")
    assert rows_export == [{"export_id": "cli_exp", "total": 4}]


def test_cli_init_validation_failures_leave_no_project(tmp_path):
    src = tmp_path / "images_src"
    src.mkdir()
    Image.new("RGB", (640, 480), (1, 2, 3)).save(src / "one.jpg", format="JPEG", quality=90)

    bad_cfg = run_cli("init", str(tmp_path / "bad_proj"), str(src), "--val-ratio", "1.5", expect=2)
    assert "CONFIG_INVALID" in bad_cfg.stderr
    assert not (tmp_path / "bad_proj").exists()

    bad_range = run_cli("init", str(tmp_path / "bad_range"), str(src), "--group-range", "RS:abc-def", expect=2)
    assert "INVALID_ARGUMENT" in bad_range.stderr
    assert not (tmp_path / "bad_range").exists()

    dot_dir = tmp_path / "dot_proj"
    dot_dir.mkdir()
    init = run_cli("init", ".", str(src), cwd=str(dot_dir))
    report = json.loads(init.stdout)
    assert report["ok"] is True and report["ingest"]["new_items"] == 1
    assert (dot_dir / "project.yaml").is_file()
    cfg = json.loads(run_cli("config", "show", ".", cwd=str(dot_dir)).stdout)["config"]
    assert cfg["name"] == "dot_proj"


def test_cli_init_invalid_input_leaves_no_project(tmp_path):
    src = tmp_path / "images_src"
    src.mkdir()
    Image.new("RGB", (640, 480), (1, 2, 3)).save(src / "one.jpg", format="JPEG", quality=90)

    missing_proj = tmp_path / "missing_input_proj"
    missing = run_cli("init", str(missing_proj), str(tmp_path / "does_not_exist"), expect=1)
    assert "INPUT_INVALID" in missing.stderr
    assert not missing_proj.exists()

    bad_file = tmp_path / "notes.txt"
    bad_file.write_text("not an ingest input", encoding="utf-8")
    file_proj = tmp_path / "bad_file_proj"
    bad = run_cli("init", str(file_proj), str(bad_file), expect=1)
    assert "INPUT_INVALID" in bad.stderr
    assert not file_proj.exists()

    # 修正输入后同一目录可直接重试成功
    retry = run_cli("init", str(missing_proj), str(src))
    assert json.loads(retry.stdout)["ingest"]["new_items"] == 1
    assert (missing_proj / "project.yaml").is_file()


def test_validate_export_allow_empty_flag_defaults_to_false():
    from atlabel.cli import build_parser

    parser = build_parser()
    assert parser.parse_args(["validate-export", "some_dir"]).allow_empty is False
    assert parser.parse_args(["validate-export", "some_dir", "--allow-empty"]).allow_empty is True

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

PINNED_COMMIT = "9559111f36d01702ded3ec411cad31536109b5b3"


def _git_head(repo: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        )
        return out.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _load_verify(repo: Path):
    """Load verify_image_label_dual from the external armor-ulm checkout; never copies its source."""
    pkg_dir = repo / "ultralytics-ulm"
    if not (pkg_dir / "data" / "dataset.py").is_file():
        raise RuntimeError(f"{pkg_dir / 'data' / 'dataset.py'} not found; is this an armor-ulm checkout?")
    sys.path.insert(0, str(repo))
    sys.path.insert(0, str(pkg_dir))
    if importlib.util.find_spec("ultralytics") is None:
        # 仓库内包目录名为 ultralytics-ulm（带连字符，无法直接 import）：注册命名空间包指向该目录
        namespace = types.ModuleType("ultralytics")
        namespace.__path__ = [str(pkg_dir)]
        sys.modules["ultralytics"] = namespace
    from data.dataset import verify_image_label_dual  # type: ignore

    return verify_image_label_dual


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate an atlabel export with armor-ulm verify_image_label_dual")
    parser.add_argument("--armor-ulm", required=True, help="path to an armor-ulm git checkout at commit 9559111")
    parser.add_argument("--dataset", required=True, help="exported dataset directory containing data.yaml")
    args = parser.parse_args()
    repo = Path(args.armor_ulm).resolve()
    dataset = Path(args.dataset).resolve()
    head = _git_head(repo)
    if head is None or not head.startswith(PINNED_COMMIT[:7]):
        print(
            json.dumps(
                {"ok": False, "error": f"armor-ulm checkout must be at pinned commit {PINNED_COMMIT} (found {head})"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    if not (dataset / "data.yaml").is_file():
        print(json.dumps({"ok": False, "error": f"no data.yaml under {dataset}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    try:
        import yaml
    except ImportError:
        print("PyYAML is required to run this script", file=sys.stderr)
        return 2
    doc = yaml.safe_load((dataset / "data.yaml").read_text(encoding="utf-8"))
    nc = int(doc["nc"])
    nc_vehicle = int(doc["nc_vehicle"])
    nkpt, ndim = doc["kpt_shape"]
    try:
        verify = _load_verify(repo)
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps(
                {"ok": False, "error": f"cannot import armor-ulm in this Python environment: {exc}; run inside the armor-ulm training environment"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    summary = {"ok": True, "commit": head, "pairs": 0, "corrupt": 0, "objects": 0, "problems": []}
    for split in ("train", "val"):
        img_dir = dataset / "images" / split
        lbl_dir = dataset / "labels" / split
        if not img_dir.is_dir():
            continue
        for img in sorted(img_dir.glob("*.jpg")):
            lbl = lbl_dir / f"{img.stem}.txt"
            summary["pairs"] += 1
            # verify_image_label_dual(args): (im_file, lf, prefix, keypoint, num_cls, nkpt, ndim, single_cls, nc_vehicle)
            result = verify((str(img), str(lbl), "", True, nc, nkpt, ndim, False, nc_vehicle))
            if result[0] is None or result[8]:
                summary["corrupt"] += 1
                summary["problems"].append({"file": img.name, "msg": result[9]})
                continue
            lb, keypoints = result[1], result[4]
            expected_rows = len([ln for ln in lbl.read_text(encoding="utf-8").splitlines() if ln.strip()]) if lbl.is_file() else 0
            if len(lb) != expected_rows:
                summary["ok"] = False
                summary["problems"].append({"file": img.name, "msg": f"armor-ulm parsed {len(lb)} rows, label file has {expected_rows}"})
            if expected_rows and (keypoints is None or tuple(keypoints.shape[1:]) != (int(nkpt), int(ndim))):
                summary["ok"] = False
                summary["problems"].append({"file": img.name, "msg": f"unexpected keypoint shape {None if keypoints is None else keypoints.shape}"})
            if expected_rows and float(lb[:, 0].max()) >= nc:
                summary["ok"] = False
                summary["problems"].append({"file": img.name, "msg": "combined class id out of range"})
            summary["objects"] += int(len(lb))
    if summary["corrupt"]:
        summary["ok"] = False
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

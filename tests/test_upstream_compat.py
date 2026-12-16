import subprocess
import sys
from pathlib import Path


def test_upstream_compat_script_requires_pinned_checkout(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "upstream_compat.py"
    fake = tmp_path / "not-a-repo"
    fake.mkdir()
    ds = tmp_path / "ds"
    ds.mkdir()
    proc = subprocess.run(
        [sys.executable, str(script), "--armor-ulm", str(fake), "--dataset", str(ds)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 2
    assert "pinned commit" in proc.stderr

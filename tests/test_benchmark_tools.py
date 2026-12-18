from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlabel.project import load_project

from helpers import ingest_named


ROOT = Path(__file__).resolve().parents[1]


def load_script(name: str):
    import sys

    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


benchmark_baseline = load_script("benchmark_baseline")
benchmark_model = load_script("benchmark_model")


# --------------------------------------------------------------------------- #
# baseline batch protocol: merged preview/submit per claimed group
# --------------------------------------------------------------------------- #
def test_benchmark_baseline_batch_merges_preview_and_submit(tmp_path, project):
    specs = {f"img{i}.jpg": (640, 384, (10 * i, 40, 90)) for i in range(6)}
    ingest_named(project, tmp_path, specs)
    manifest = tmp_path / "manifest.json"
    assert benchmark_baseline.main([
        "freeze", "--project", str(project.root), "--manifest", str(manifest), "--limit", "6",
    ]) == 0
    run_dir = tmp_path / "run_batch"
    rc = benchmark_baseline.main([
        "run", "--project", str(project.root), "--manifest", str(manifest),
        "--run-dir", str(run_dir), "--protocol", "batch", "--batch-size", "3",
        "--max-images", "16", "--max-bytes", "6000000", "--no-preview-image",
        "--run-id", "unit-batch",
    ])
    assert rc == 0
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["ok"] is True
    assert summary["protocol"] == "batch"
    assert summary["items_processed"] == 6
    assert summary["batch_groups"] == 2
    assert summary["total_calls"] == len((run_dir / "calls.jsonl").read_text(encoding="utf-8").splitlines())
    counts = summary["call_counts"]
    assert counts["get_annotation_batch"] == 3  # 2 groups + 1 empty drain call
    assert counts["preview_batch"] == 2
    assert counts["submit_batch"] == 2
    calls = [json.loads(line) for line in (run_dir / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    previews = [c for c in calls if c["call"] == "preview_batch"]
    submits = [c for c in calls if c["call"] == "submit_batch"]
    assert [len(c["item_ids"]) for c in previews] == [3, 3]
    assert [len(c["item_ids"]) for c in submits] == [3, 3]
    assert [c["requested"] for c in previews] == [3, 3]
    assert [c["requested"] for c in submits] == [3, 3]
    assert all(c["item_id"] is None for c in previews + submits)
    items = [json.loads(line) for line in (run_dir / "items.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(items) == 6
    assert all(i["calls_attribution"] == "shared_group" for i in items)
    assert sum(1 for i in items if i["revision_no"] == 1) == 6
    conn = project.db()
    try:
        rows = conn.execute("SELECT status FROM items").fetchall()
    finally:
        conn.close()
    assert [r["status"] for r in rows] == ["pending_review"] * 6
    assert summary["client_metrics"]["model_input_tokens"] is None
    assert summary["client_metrics"]["estimated_cost_usd"] is None


# --------------------------------------------------------------------------- #
# model benchmark: helpers / prepare / provider
# --------------------------------------------------------------------------- #
def test_benchmark_model_prepare_and_provider(tmp_path, project):
    ingest_named(project, tmp_path, {"a.jpg": (640, 384, (10, 20, 30)), "b.jpg": (640, 384, (40, 50, 60))})
    manifest = tmp_path / "manifest.json"
    assert benchmark_baseline.main([
        "freeze", "--project", str(project.root), "--manifest", str(manifest), "--limit", "2",
    ]) == 0
    work = tmp_path / "work"
    assert benchmark_model.main([
        "prepare", "--source-project", str(project.root), "--manifest", str(manifest), "--work-dir", str(work),
    ]) == 0
    prepared = json.loads((work / "prepared.json").read_text(encoding="utf-8"))
    assert prepared["ok"] is True
    assert prepared["count"] == 2
    assert prepared["copied_images"] == 2
    manifest_items = json.loads(manifest.read_text(encoding="utf-8"))["items"]
    assert sorted(p.name for p in (work / "input").iterdir()) == sorted(
        f"{idx:03d}_{item['item_id']}.jpg" for idx, item in enumerate(manifest_items)
    )
    for protocol in ("single", "batch"):
        proj = load_project(work / f"{protocol}_project")
        rows = proj.db().execute("SELECT COUNT(*) AS n FROM items WHERE status = 'queued'").fetchone()
        assert rows["n"] == 2

    cfg_path = tmp_path / "mcode.yaml"
    cfg_path.write_text(
        "custom_provider:\n"
        "  commandcode:\n"
        "    options:\n"
        "      baseURL: https://example.invalid/v1\n"
        "      apiKey: super-secret-test-key\n"
        "    models:\n"
        "      test/model-1: {}\n"
        "      test/model-2: {}\n",
        encoding="utf-8",
    )
    settings = benchmark_model.load_provider(cfg_path, "commandcode", None)
    assert settings.base_url == "https://example.invalid/v1"
    assert settings.model == "test/model-1"
    assert "super-secret-test-key" not in repr(settings)
    with pytest.raises(SystemExit):
        benchmark_model.load_provider(cfg_path, "missing", None)


def test_benchmark_model_prompt_and_compare(tmp_path, project, capsys):
    single_prompt = benchmark_model.build_system_prompt(
        "single", batch_size=4, max_images=16, max_bytes=6_000_000, preview_image=False, run_id="run-x"
    )
    batch_prompt = benchmark_model.build_system_prompt(
        "batch", batch_size=4, max_images=16, max_bytes=6_000_000, preview_image=False, run_id="run-x"
    )
    assert "objects=[]" in single_prompt and "claim_items" in single_prompt
    assert "preview_batch" in batch_prompt and "submit_batch" in batch_prompt
    assert "禁止把 preview_batch 或 submit_batch 拆成逐项多次调用" in batch_prompt
    assert "include_image=false" in batch_prompt and "include_image=false" in single_prompt

    for name, protocol, prompt_tokens, completion_tokens, total, api_calls in (
        ("single", "single", 1000, 200, 1200, 40),
        ("batch", "batch", 600, 150, 750, 16),
    ):
        run_dir = tmp_path / name
        run_dir.mkdir()
        summary = {
            "ok": True, "protocol": protocol, "provider": "fake", "model": "fake/model",
            "items_expected": 20, "preview_image": False, "batch_size": 4 if protocol == "batch" else 1,
            "api_calls": api_calls, "api_calls_with_usage": api_calls, "tokens_complete": True,
            "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "total_tokens": total, "cached_tokens": None, "reasoning_tokens": None,
            "tool_calls": api_calls, "images_returned": 10 if protocol == "batch" else 30,
            "image_bytes": 1000 if protocol == "batch" else 3000, "total_wall_ms": 1000.0,
            "conversations": 5 if protocol == "batch" else 20,
            "avg_total_tokens_per_item": total / 20, "avg_prompt_tokens_per_item": prompt_tokens / 20,
            "avg_completion_tokens_per_item": completion_tokens / 20,
            "api_latency_ms": {"mean": 50.0},
            "tool_calls_by_name": {}, "batch_groups": [4] * 5 if protocol == "batch" else None,
            "merged_preview_calls": 5 if protocol == "batch" else None,
            "merged_submit_calls": 5 if protocol == "batch" else None,
            "preview_batch_calls": 5 if protocol == "batch" else None,
            "submit_batch_calls": 5 if protocol == "batch" else None,
        }
        (run_dir / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        (run_dir / "run.json").write_text(json.dumps({"manifest_sha256": "abc"}), encoding="utf-8")
    rc = benchmark_model.main([
        "compare", "--single", str(tmp_path / "single"), "--batch", str(tmp_path / "batch"),
    ])
    assert rc == 0
    capsys.readouterr()
    comp = json.loads((tmp_path / "batch" / "comparison.json").read_text(encoding="utf-8"))
    assert comp["ok"] is True
    assert comp["warnings"] == []
    assert comp["metrics"]["prompt_tokens"]["batch_saving_pct"] == 40.0
    assert comp["metrics"]["api_calls"]["batch_saving_pct"] == 60.0
    assert comp["metrics"]["total_wall_ms"]["batch_minus_single"] == 0.0
    assert comp["cost_available"] is False
    assert comp["estimated_cost_saving_usd"] is None


# --------------------------------------------------------------------------- #
# model benchmark: fake deterministic agent driving real in-process MCP tools
# --------------------------------------------------------------------------- #
class FakeLLM:
    """Deterministic fake OpenAI client: inspects tool results and issues next tool call."""

    def __init__(self, model: str):
        self.settings = SimpleNamespace(model=model)
        self.counter = 0
        self.ctx: dict = {}
        self.call_map: dict[str, tuple[str, dict]] = {}
        self.usage = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
        self.saw_image_part = False
        self.closed = False

    async def close(self):
        self.closed = True

    @staticmethod
    def _payload(msg: dict) -> dict:
        content = msg.get("content")
        if isinstance(content, list):
            texts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
            text = "\n".join(texts)
        else:
            text = content or ""
        try:
            out = json.loads(text)
        except ValueError:
            return {"_raw": text}
        return out if isinstance(out, dict) else {"_value": out}

    def _reply_tool(self, name: str, args: dict) -> dict:
        self.counter += 1
        call_id = f"call_{self.counter}"
        self.call_map[call_id] = (name, args)
        return {
            "choices": [{
                "message": {
                    "role": "assistant", "content": "",
                    "tool_calls": [{
                        "id": call_id, "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": dict(self.usage),
        }

    def _reply_text(self) -> dict:
        return {
            "choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
            "usage": dict(self.usage),
        }

    def _decide(self, messages, tools, temperature):
        names = {t["function"]["name"] for t in tools}
        if len(messages) == 2 and messages[0].get("role") == "system":
            self.ctx = {}
            self.call_map = {}
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list) and any(
                isinstance(p, dict) and p.get("type") == "image_url" for p in content
            ):
                self.saw_image_part = True
        last_tool = next((m for m in reversed(messages) if m.get("role") == "tool"), None)
        if last_tool is None:
            if "claim_items" in names:
                return self._reply_tool("claim_items", {"kind": "auto", "limit": 1})
            return self._reply_tool("get_annotation_batch", {
                "strategy": "auto", "limit": 2, "max_images": 16, "max_bytes": 6_000_000,
            })
        name, _args = self.call_map.get(last_tool["tool_call_id"], ("", {}))
        payload = self._payload(last_tool)
        if name == "claim_items":
            claims = payload.get("claims") or []
            if not claims:
                return self._reply_text()
            claim = claims[0]
            self.ctx["claim"] = claim
            return self._reply_tool("scan_plan", {"item_id": claim["item_id"]})
        if name == "scan_plan":
            self.ctx["plan"] = payload
            claim = self.ctx["claim"]
            return self._reply_tool("view_image", {"item_id": claim["item_id"], "claim_id": claim["claim_id"]})
        if name == "view_image":
            claim = self.ctx["claim"]
            plan = self.ctx["plan"]
            coverage = payload.get("coverage") or {}
            missing = coverage.get("tiles_missing") or []
            if missing:
                tile = next(t for t in plan["tiles"] if t["index"] in missing)
                native = max(tile["px_region"][2] - tile["px_region"][0], tile["px_region"][3] - tile["px_region"][1])
                side = min(plan["preset"]["return_long_side"], native)
                return self._reply_tool("view_image", {
                    "item_id": claim["item_id"], "claim_id": claim["claim_id"],
                    "region": tile["region"], "max_side": side if side >= 256 else None,
                })
            low = coverage.get("low_resolution_views") or []
            if low:
                first = low[0]
                return self._reply_tool("view_image", {
                    "item_id": claim["item_id"], "claim_id": claim["claim_id"],
                    "region": first["region"], "max_side": first.get("retry_max_side"),
                })
            return self._reply_tool("preview_annotation", {
                "item_id": claim["item_id"], "claim_id": claim["claim_id"],
                "objects": [], "include_image": False,
            })
        if name == "preview_annotation":
            assert payload.get("can_submit") is True, payload.get("evidence")
            claim = self.ctx["claim"]
            return self._reply_tool("submit_annotation", {
                "item_id": claim["item_id"], "claim_id": claim["claim_id"],
                "expected_revision": claim["current_revision"],
                "submission_id": f"fake-{claim['item_id']}-0", "objects": [],
            })
        if name == "submit_annotation":
            assert payload.get("ok") is True, payload
            return self._reply_text()
        if name == "get_annotation_batch":
            items = payload.get("items") or []
            if not items:
                return self._reply_text()
            self.ctx["batch_items"] = items
            pending = []
            for entry in items:
                for p in entry.get("pending_images") or []:
                    pending.append({
                        "item_id": entry["item_id"], "claim_id": entry["claim_id"],
                        "region": p["region"], "max_side": p.get("max_side"), "grid": False,
                    })
            if pending:
                self.ctx["pending"] = pending
                return self._reply_tool("view_regions_batch", {
                    "requests": pending[:12], "max_bytes": 6_000_000,
                })
            return self._reply_tool("preview_batch", {
                "requests": [
                    {"item_id": e["item_id"], "claim_id": e["claim_id"], "objects": [], "include_image": False}
                    for e in items
                ],
                "include_image": False, "max_bytes": 6_000_000,
            })
        if name == "view_regions_batch":
            assert all(r.get("ok") for r in payload.get("results", [])), payload
            items = self.ctx["batch_items"]
            return self._reply_tool("preview_batch", {
                "requests": [
                    {"item_id": e["item_id"], "claim_id": e["claim_id"], "objects": [], "include_image": False}
                    for e in items
                ],
                "include_image": False, "max_bytes": 6_000_000,
            })
        if name == "preview_batch":
            results = payload.get("results") or []
            assert len(results) == len(self.ctx["batch_items"])
            assert all(r.get("can_submit") for r in results), results
            return self._reply_tool("submit_batch", {
                "requests": [
                    {
                        "item_id": e["item_id"], "claim_id": e["claim_id"],
                        "expected_revision": e["current_revision"],
                        "submission_id": f"fake-{e['item_id']}-0", "objects": [],
                    }
                    for e in self.ctx["batch_items"]
                ],
            })
        if name == "submit_batch":
            assert payload.get("succeeded") == len(self.ctx["batch_items"]), payload
            return self._reply_text()
        raise AssertionError(f"unexpected tool {name}")

    async def chat(self, messages, tools, temperature):
        return self._decide(messages, tools, temperature), 1.0


def _run_fake_protocol(monkeypatch, tmp_path, project, protocol, count, batch_size):
    specs = {f"p{i}.jpg": (640, 384, (15 * i, 60, 120)) for i in range(count)}
    ingest_named(project, tmp_path, specs)
    manifest = tmp_path / "manifest.json"
    assert benchmark_baseline.main([
        "freeze", "--project", str(project.root), "--manifest", str(manifest), "--limit", str(count),
    ]) == 0
    created: list[FakeLLM] = []

    def factory(settings, timeout, max_retries=4):
        fake = FakeLLM(settings.model)
        created.append(fake)
        return fake

    monkeypatch.setattr(benchmark_model, "LLMClient", factory)
    out_dir = tmp_path / f"run_{protocol}"
    args = argparse.Namespace(
        protocol=protocol, batch_size=batch_size, max_images=16, max_bytes=6_000_000,
        preview_image=False, timeout=10.0, retries=1, temperature=0.0, max_turns=40,
        mcode_config=str(tmp_path / "unused.yaml"),
    )
    provider = benchmark_model.ProviderSettings(
        provider="fake", base_url="https://example.invalid/v1", model="fake/model-1", api_key="secret-key-xyz",
    )
    manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
    summary, run_meta, validation, item_rows, tool_rows = asyncio_run(
        benchmark_model._arun_protocol(
            project=project, manifest=manifest_data, provider=provider, args=args,
            run_id=f"fake-{protocol}", out_dir=out_dir, manifest_path=manifest,
        )
    )
    return summary, run_meta, validation, item_rows, tool_rows, created, out_dir


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


def test_benchmark_model_single_with_fake_llm(tmp_path, project, monkeypatch):
    summary, run_meta, validation, item_rows, tool_rows, created, out_dir = _run_fake_protocol(
        monkeypatch, tmp_path, project, "single", 1, 1,
    )
    assert summary["ok"] is True, summary.get("error")
    assert summary["items_submitted"] == 1
    assert summary["conversations"] == 1
    assert summary["tokens_complete"] is True
    assert summary["prompt_tokens"] == 11 * summary["api_calls"]
    assert summary["completion_tokens"] == 7 * summary["api_calls"]
    assert summary["total_tokens"] == 18 * summary["api_calls"]
    assert summary["estimated_cost_usd"] is None
    assert summary["validation"]["all_pending_review"] is True
    assert summary["validation"]["active_claims"] == 0
    assert summary["tool_calls_by_name"]["claim_items"] == 1
    assert summary["tool_calls_by_name"]["scan_plan"] == 1
    assert summary["tool_calls_by_name"]["preview_annotation"] == 1
    assert summary["tool_calls_by_name"]["submit_annotation"] == 1
    assert summary["tool_calls_by_name"]["view_image"] == summary["images_returned"]
    assert summary["images_returned"] >= 1
    assert summary["protocol_violations"] == 0
    assert summary["batch_groups"] is None
    assert created and created[0].closed is True and created[0].saw_image_part is True
    # outputs exist and never contain the API key
    for name in ("model_calls.jsonl", "tools.jsonl", "conversations.jsonl", "items.jsonl", "run.json", "summary.json"):
        text = (out_dir / name).read_text(encoding="utf-8")
        assert "secret-key-xyz" not in text
        assert "Authorization" not in text
    calls = [json.loads(l) for l in (out_dir / "model_calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(calls) == summary["api_calls"]
    assert all(c["usage_present"] is True and c["total_tokens"] == 18 for c in calls)
    assert item_rows[0]["status"] == "pending_review" and item_rows[0]["current_revision"] == 1
    assert run_meta["credentials_logged"] is False
    assert run_meta["objects_mode"] == "empty_objects_only"


def test_benchmark_model_batch_with_fake_llm(tmp_path, project, monkeypatch):
    summary, run_meta, validation, item_rows, tool_rows, created, out_dir = _run_fake_protocol(
        monkeypatch, tmp_path, project, "batch", 2, 2,
    )
    assert summary["ok"] is True, summary.get("error")
    assert summary["items_submitted"] == 2
    assert summary["conversations"] == 1
    assert summary["batch_groups"] == [2]
    assert summary["merged_preview_calls"] == 1
    assert summary["merged_submit_calls"] == 1
    assert summary["preview_batch_calls"] == 1
    assert summary["submit_batch_calls"] == 1
    assert summary["get_annotation_batch_calls"] == 1
    assert summary["tool_calls_by_name"]["get_annotation_batch"] == 1
    assert summary["tool_calls_by_name"]["preview_batch"] == 1
    assert summary["tool_calls_by_name"]["submit_batch"] == 1
    assert summary["tokens_complete"] is True
    assert summary["total_tokens"] == 18 * summary["api_calls"]
    assert summary["validation"]["all_pending_review"] is True
    assert summary["protocol_violations"] == 0
    assert all(row["status"] == "pending_review" for row in item_rows)
    assert created[0].saw_image_part is True
    assert not any("secret-key-xyz" in (out_dir / n).read_text(encoding="utf-8") for n in ("run.json", "summary.json"))

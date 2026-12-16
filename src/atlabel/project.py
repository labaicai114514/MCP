from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import yaml
from pydantic import ValidationError

from .config import ProjectConfig
from .errors import AppError
from .guideline_template import render_guideline

PROJECT_FILE = "project.yaml"
DB_REL = "store/app.db"
SCHEMA_VERSION = "1"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS guidelines (
  version TEXT PRIMARY KEY,
  text TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
  item_id TEXT PRIMARY KEY,
  sha256 TEXT NOT NULL UNIQUE,
  rel_path TEXT NOT NULL,
  width INTEGER NOT NULL CHECK(width > 0),
  height INTEGER NOT NULL CHECK(height > 0),
  split TEXT NOT NULL CHECK(split IN ('train','val')),
  group_key TEXT NOT NULL,
  split_basis TEXT NOT NULL CHECK(split_basis IN ('group_ranges','file_hash')),
  flags_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL CHECK(status IN ('queued','in_progress','pending_review','rework','in_progress_rework','accepted','discarded','parked')),
  current_revision INTEGER NOT NULL DEFAULT 0,
  accepted_revision INTEGER,
  rejection_count INTEGER NOT NULL DEFAULT 0,
  discard_reason TEXT,
  discard_note TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status, updated_at);
CREATE TABLE IF NOT EXISTS item_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL REFERENCES items(item_id) ON DELETE CASCADE,
  source_name TEXT NOT NULL,
  member_path TEXT NOT NULL,
  original_name TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(item_id, source_name, member_path)
);
CREATE TABLE IF NOT EXISTS revisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL REFERENCES items(item_id),
  revision_no INTEGER NOT NULL,
  objects_json TEXT NOT NULL,
  objects_digest TEXT NOT NULL,
  label_text TEXT NOT NULL,
  warnings_json TEXT NOT NULL DEFAULT '[]',
  notes TEXT,
  guideline_version TEXT NOT NULL,
  parent_revision INTEGER,
  content_hash TEXT NOT NULL,
  actor TEXT,
  model TEXT,
  run_id TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(item_id, revision_no)
);
CREATE TRIGGER IF NOT EXISTS revisions_no_update
BEFORE UPDATE ON revisions
BEGIN
  SELECT RAISE(ABORT, 'revisions are immutable');
END;
CREATE TRIGGER IF NOT EXISTS revisions_no_delete
BEFORE DELETE ON revisions
BEGIN
  SELECT RAISE(ABORT, 'revisions are immutable');
END;
CREATE TABLE IF NOT EXISTS claims (
  claim_id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES items(item_id),
  task_type TEXT NOT NULL CHECK(task_type IN ('first','rework')),
  actor TEXT,
  model TEXT,
  run_id TEXT,
  lease_seconds INTEGER NOT NULL,
  lease_expires_at REAL NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('active','submitted','discarded','expired')),
  created_at TEXT NOT NULL,
  closed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_claims_active_item ON claims(item_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_claims_item ON claims(item_id, created_at);
CREATE TABLE IF NOT EXISTS views (
  view_id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES items(item_id),
  claim_id TEXT NOT NULL REFERENCES claims(claim_id),
  region_norm_json TEXT NOT NULL,
  region_px_json TEXT NOT NULL,
  out_width INTEGER NOT NULL,
  out_height INTEGER NOT NULL,
  scale REAL NOT NULL,
  is_full INTEGER NOT NULL DEFAULT 0,
  grid INTEGER NOT NULL DEFAULT 0,
  max_side INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_views_claim ON views(claim_id, created_at);
CREATE TABLE IF NOT EXISTS previews (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL REFERENCES items(item_id),
  claim_id TEXT NOT NULL REFERENCES claims(claim_id),
  objects_json TEXT NOT NULL,
  objects_digest TEXT NOT NULL,
  ok INTEGER NOT NULL,
  result_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_previews_claim ON previews(claim_id, id);
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL REFERENCES items(item_id),
  revision_no INTEGER NOT NULL,
  revision_hash TEXT NOT NULL,
  decision TEXT NOT NULL CHECK(decision IN ('accepted','rejected')),
  reason_code TEXT,
  sub_reasons_json TEXT NOT NULL DEFAULT '[]',
  note TEXT,
  reviewer TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reviews_item ON reviews(item_id, id);
CREATE TABLE IF NOT EXISTS submissions (
  submission_id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES items(item_id),
  claim_id TEXT NOT NULL,
  request_digest TEXT NOT NULL,
  response_json TEXT NOT NULL,
  revision_no INTEGER,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT,
  claim_id TEXT,
  event_type TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_item ON events(item_id, id);
CREATE TABLE IF NOT EXISTS exports (
  export_id TEXT PRIMARY KEY,
  rel_path TEXT NOT NULL,
  created_at TEXT NOT NULL,
  contract_version TEXT NOT NULL,
  guideline_version TEXT NOT NULL,
  total INTEGER NOT NULL,
  train_count INTEGER NOT NULL,
  val_count INTEGER NOT NULL,
  manifest_json TEXT NOT NULL
);
"""


def utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else datetime.now(timezone.utc).timestamp(), timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _validated(data: dict[str, Any]) -> ProjectConfig:
    try:
        return ProjectConfig.model_validate(data)
    except ValidationError as exc:
        raise AppError("CONFIG_INVALID", "project configuration is invalid", {"errors": exc.errors(include_url=False)}) from exc


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    path.write_text(text, encoding="utf-8", newline="\n")


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@dataclass(frozen=True)
class Project:
    root: Path
    config: ProjectConfig

    def db(self) -> sqlite3.Connection:
        return connect_db(self.root / DB_REL)

    @property
    def images_dir(self) -> Path:
        return self.root / "store" / "images"

    @property
    def cache_dir(self) -> Path:
        return self.root / "store" / "cache"

    @property
    def exports_dir(self) -> Path:
        return self.root / "exports"

    @property
    def db_path(self) -> Path:
        return self.root / DB_REL

    def image_path(self, rel_path: str) -> Path:
        return self.root / "store" / rel_path


def create_project(root: str | Path, name: str, config: ProjectConfig | None = None) -> Project:
    root = Path(root)
    if (root / PROJECT_FILE).exists():
        raise AppError("PROJECT_EXISTS", f"project already exists at {root}")
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("store/images", "store/cache", "exports"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    base = config or ProjectConfig(name=name)
    try:
        cfg = _validated(base.model_copy(update={"name": name}).model_dump(mode="json"))
    except ValidationError as exc:  # pragma: no cover - model_copy keeps valid types
        raise AppError("CONFIG_INVALID", "project configuration is invalid", {"errors": exc.errors(include_url=False)}) from exc
    _write_yaml(root / PROJECT_FILE, cfg.model_dump(mode="json"))
    guideline = render_guideline(cfg)
    (root / "guideline.md").write_text(guideline, encoding="utf-8", newline="\n")
    project = Project(root=root.resolve(), config=cfg)
    conn = project.db()
    try:
        conn.executescript(SCHEMA_SQL)
        with transaction(conn):
            now = utc_iso()
            conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                [("schema_version", SCHEMA_VERSION), ("created_at", now), ("contract_version", cfg.contract_version)],
            )
            conn.execute(
                "INSERT INTO guidelines(version, text, created_at) VALUES(?, ?, ?)",
                (cfg.guideline_version, guideline, now),
            )
    finally:
        conn.close()
    return project


def load_project(root: str | Path) -> Project:
    root = Path(root)
    path = root / PROJECT_FILE
    if not path.is_file():
        raise AppError("PROJECT_NOT_FOUND", f"no {PROJECT_FILE} under {root}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise AppError("CONFIG_INVALID", "project.yaml is not valid YAML", {"error": str(exc)}) from exc
    if not isinstance(data, dict):
        raise AppError("CONFIG_INVALID", "project.yaml must be a mapping")
    cfg = _validated(data)
    return Project(root=root.resolve(), config=cfg)


def save_config(project: Project) -> None:
    cfg = _validated(project.config.model_dump(mode="json"))
    _write_yaml(project.root / PROJECT_FILE, cfg.model_dump(mode="json"))
    guideline = render_guideline(cfg)
    (project.root / "guideline.md").write_text(guideline, encoding="utf-8", newline="\n")
    object.__setattr__(project, "config", cfg)
    conn = project.db()
    try:
        with transaction(conn):
            conn.execute(
                "INSERT INTO guidelines(version, text, created_at) VALUES(?, ?, ?) "
                "ON CONFLICT(version) DO UPDATE SET text = excluded.text",
                (cfg.guideline_version, guideline, utc_iso()),
            )
    finally:
        conn.close()


def get_guideline(project: Project) -> dict[str, str]:
    conn = project.db()
    try:
        row = conn.execute(
            "SELECT version, text FROM guidelines WHERE version = ?",
            (project.config.guideline_version,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise AppError("INTERNAL", "guideline version is missing from the project database")
    return {"version": row["version"], "text": row["text"]}


def record_event(
    conn: sqlite3.Connection,
    event_type: str,
    item_id: str | None = None,
    claim_id: str | None = None,
    payload: dict[str, Any] | None = None,
    ts: float | None = None,
) -> None:
    conn.execute(
        "INSERT INTO events(item_id, claim_id, event_type, payload_json, created_at) VALUES(?, ?, ?, ?, ?)",
        (item_id, claim_id, event_type, json.dumps(payload or {}, ensure_ascii=False, default=str), utc_iso(ts)),
    )

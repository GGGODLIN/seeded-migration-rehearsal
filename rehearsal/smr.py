#!/usr/bin/env python3
"""Seeded Migration Rehearsal — core planner, SQLite rehearsal engine, and output formatter."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# Output budget constants (Spec Decision #10 / I2 P5).
MAX_ANNOTATIONS = 40
MAX_MSG_BYTES = 512
MAX_PATH_BYTES = 512
MAX_ANNOTATION_BYTES = 1088
MAX_SUMMARY_BYTES = 6144
MAX_RECEIPT_BYTES = 2048
MAX_TAIL_BYTES = 51712

# Reserved / ignored directory segments when scanning repository trees.
IGNORED_SEGMENTS = {
  ".git", ".chainguard", ".scratch", "node_modules", "vendor", "__pycache__",
  ".venv", "venv", "dist", "build", "target",
}

# Line-anchored section markers: dbmate (Decision #7 / D17), goose and sql-migrate.
MIGRATE_MARKER_RE = re.compile(r"^\s*--\s*(?:migrate:|\+goose\s+|\+migrate\s+)(up|down)\b", re.IGNORECASE)

# Versioned migration filename patterns (Decision #6).
FLAT_MIGRATION_RE = re.compile(
  r"^(?:(?P<root>.+)/)?(?P<ver>\d+)(?:[_.-](?P<rest>[^/]+?))?(?P<dir>\.(?:up|down))?\.sql$",
  re.IGNORECASE,
)
SUBDIR_MIGRATION_RE = re.compile(
  r"^(?:(?P<root>.+)/)?(?P<ver>\d+)(?:[_.-][^/]+)?/(?P<leaf>migration|up|down)\.sql$",
  re.IGNORECASE,
)

# Diesel and similar tools name migrations 2024-01-02-094916_name; the whole date is the version.
DATE_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:-\d+)*(?=[_.\-]|$)")
DATE_VERSION_DIGITS = 20

# Folder or file name parts that name an engine this Check cannot run.
UNSUPPORTED_ENGINE_NAMES = {
  "mysql", "mariadb", "mssql", "sqlserver", "oracle", "clickhouse", "cockroach", "cockroachdb",
  "duckdb", "snowflake", "bigquery",
}

# Dialect classification signals.
UNSUPPORTED_SQL_RES = [
  re.compile(r"\bENGINE\s*=\s*(?:InnoDB|MyISAM|MEMORY)\b", re.IGNORECASE),
  re.compile(r"\bAUTO_INCREMENT\b", re.IGNORECASE),
  re.compile(r"\bUNSIGNED\b", re.IGNORECASE),
  re.compile(r"\bTINYINT\b|\bMEDIUMTEXT\b|\bLONGTEXT\b", re.IGNORECASE),
  re.compile(r"\bDEFAULT\s+CHARSET\s*=", re.IGNORECASE),
  re.compile(r"CREATE\s+TABLE\s+`", re.IGNORECASE),
  re.compile(r"^\s*DELIMITER\b", re.IGNORECASE | re.MULTILINE),
  re.compile(r"^\s*GO\s*$", re.IGNORECASE | re.MULTILINE),
  re.compile(r"\bNVARCHAR\b|\bDATETIME2\b|\bUNIQUEIDENTIFIER\b", re.IGNORECASE),
  re.compile(r"\bIDENTITY\s*\(\s*\d+\s*,\s*\d+\s*\)", re.IGNORECASE),
  re.compile(r"\bVARCHAR2\b|\bPLS_INTEGER\b", re.IGNORECASE),
]
POSTGRES_SQL_RES = [
  re.compile(r"\b(?:SMALL|BIG)?SERIAL\b", re.IGNORECASE),
  re.compile(r"\bTIMESTAMPTZ\b|\bTIMESTAMP\s+WITH(?:OUT)?\s+TIME\s+ZONE\b", re.IGNORECASE),
  re.compile(r"\bJSONB\b|\bBYTEA\b|\bINET\b|\bCIDR\b|\bUUID\b", re.IGNORECASE),
  re.compile(r"\bCREATE\s+(?:EXTENSION|TYPE|SCHEMA)\b", re.IGNORECASE),
  re.compile(r"\bGENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY\b", re.IGNORECASE),
  re.compile(r"\bCONCURRENTLY\b|\bLANGUAGE\s+plpgsql\b|\bDO\s+\$\$", re.IGNORECASE),
  re.compile(r"::\s*(?:text|int|integer|bigint|uuid|jsonb|timestamptz|boolean|varchar|numeric)\b", re.IGNORECASE),
  re.compile(r"\bALTER\s+COLUMN\b|\bUSING\s+(?:gin|gist|btree)\b|\bGEN_RANDOM_UUID\s*\(", re.IGNORECASE),
  re.compile(r"\bNOW\s*\(\s*\)", re.IGNORECASE),
]
SQLITE_SQL_RES = [
  re.compile(r"\bAUTOINCREMENT\b", re.IGNORECASE),
  re.compile(r"\bPRAGMA\b", re.IGNORECASE),
  re.compile(r"\bWITHOUT\s+ROWID\b", re.IGNORECASE),
  re.compile(r"\bSELECT\s+RAISE\s*\(", re.IGNORECASE),
  re.compile(r"\bSQLITE_MASTER\b|\bSTRFTIME\s*\(", re.IGNORECASE),
]

VERDICT_RANK = {
  "ERROR_SERVICE": 7,
  "ERROR_RUNNER": 6,
  "FAIL_PR_SQL": 5,
  "SKIP_BASE_SQL": 4,
  "PARTIAL": 3,
  "SKIP_UNSUPPORTED": 2,
  "SKIP_NO_SQL": 1,
  "PASS": 0,
}

SQLITE_LINE_RE = re.compile(r"near\s+line\s+(\d+)", re.IGNORECASE)
PG_ERR_LINE_RE = re.compile(r"psql:[^:\r\n]+:(\d+):\s*ERROR:\s*(?:([0-9A-Z]{5}):\s*)?(.*)")
PG_ERR_GENERIC_RE = re.compile(r"ERROR:\s*(?:([0-9A-Z]{5}):\s*)?(.*)")
PG_REWRITE_NOTICE_RE = re.compile(r"SMR_TABLE_REWRITE\s+oid=(\d+)\s+table=([^\s]+)\s+reason=(\d+)")
DIRECTIVE_INLINE_RE = re.compile(
  r"::(?:error|warning|notice|add-mask|sandbox-summary::|end-sandbox-summary::)[^\r\n]*",
  re.IGNORECASE,
)
CHECK_IN_RE = re.compile(
  r"CHECK\s*\(\s*\"?(?P<col>[A-Za-z_][A-Za-z0-9_]*)\"?\s+IN\s*\((?P<vals>[^)]+)\)\s*\)",
  re.IGNORECASE,
)
SOURCE_CODE_EXTS = {
  ".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".rb",
  ".java", ".kt", ".cs", ".php", ".c", ".cpp", ".h", ".ex", ".exs", ".scala",
  ".swift", ".clj", ".graphql", ".gql",
}
# Errors that mean "this database lacks something", as opposed to "these rows break the change".
MISSING_PIECE_RE = re.compile(
  r"no such (?:table|column|function|module|index)|does not exist|syntax error|is not available",
  re.IGNORECASE,
)
# Most migration tools wrap each file in a transaction, and these statements only work inside one.
NEEDS_TRANSACTION_RE = re.compile(r"^[^\n-]*\b(?:LOCK\s+TABLE|ON\s+COMMIT\s+DROP|SET\s+LOCAL)\b", re.IGNORECASE | re.MULTILINE)
OWN_TRANSACTION_RE = re.compile(
  r"^\s*(?:BEGIN|COMMIT|START\s+TRANSACTION)(?:\s+(?:TRANSACTION|WORK|ISOLATION\b[^;]*))?\s*;|\b(?:CONCURRENTLY|VACUUM)\b",
  re.IGNORECASE | re.MULTILINE,
)
DEADLINE_RESERVE_SEC = 20.0
DEFAULT_SQL_TIMEOUT_SEC = 30.0


def _truncate_utf8(text: str, max_bytes: int) -> str:
  raw = text.encode("utf-8", errors="replace")
  if len(raw) <= max_bytes:
    return raw.decode("utf-8")
  if max_bytes <= 3:
    return raw[:max_bytes].decode("utf-8", errors="ignore")
  clipped = raw[: max_bytes - 3].decode("utf-8", errors="ignore")
  return clipped + "..."


def _is_control_or_line_sep(ch: str) -> bool:
  cat = unicodedata.category(ch)
  return cat[0] == "C" or cat in ("Zl", "Zp")


def _sanitize_text(text: str) -> str:
  """Neutralize newlines, Unicode control/line-sep chars, and Checks :: directive injections."""
  kept_lines: list[str] = []
  for raw_line in text.splitlines():
    no_ctrl = "".join(" " if _is_control_or_line_sep(ch) else ch for ch in raw_line)
    stripped = no_ctrl.strip()
    if stripped.startswith("::"):
      continue
    cleaned = DIRECTIVE_INLINE_RE.sub("[redacted]", no_ctrl)
    kept_lines.append(cleaned)
  collapsed = " ".join(" ".join(kept_lines).split())
  return collapsed.replace("::", ": :")


def _sanitize_path_display(path: str, max_bytes: int = 240) -> str:
  cleaned = _sanitize_text(path)
  raw = cleaned.encode("utf-8", errors="replace")
  if len(raw) <= max_bytes:
    return raw.decode("utf-8")
  if max_bytes <= 10:
    return _truncate_utf8(cleaned, max_bytes)
  head_len = max_bytes // 3
  tail_len = max_bytes - head_len - 3
  head = raw[:head_len].decode("utf-8", errors="ignore")
  tail = raw[-tail_len:].decode("utf-8", errors="ignore")
  return f"{head}...{tail}"


def _is_safe_annotation_path(path: str) -> bool:
  if not path:
    return False
  if path.startswith("/") or ".." in path.split("/"):
    return False
  for ch in path:
    if _is_control_or_line_sep(ch) or ch in (",", ":", "%", "\\"):
      return False
  try:
    encoded = path.encode("utf-8")
  except UnicodeEncodeError:
    return False
  if len(encoded) > MAX_PATH_BYTES:
    return False
  return True


def _is_lfs_pointer(content: str | None) -> bool:
  if not content:
    return False
  head = content[:512]
  return head.startswith("version https://git-lfs.github.com/spec/v1") and "oid sha256:" in head


def slice_migration_section(text: str, direction: str) -> tuple[str | None, int]:
  """Slice a line-anchored -- migrate:up / -- migrate:down section with 0-based line_offset."""
  if direction not in ("up", "down"):
    raise ValueError(f"Unsupported direction: {direction}")
  lines = text.splitlines(keepends=True)
  markers: list[tuple[int, str]] = []
  for idx, line in enumerate(lines):
    m = MIGRATE_MARKER_RE.match(line)
    if m:
      markers.append((idx, m.group(1).lower()))
  if not markers:
    if direction == "up":
      return (text, 0)
    return (None, 0)
  for pos, (line_idx, kind) in enumerate(markers):
    if kind == direction:
      end_idx = markers[pos + 1][0] if pos + 1 < len(markers) else len(lines)
      body = "".join(lines[line_idx + 1:end_idx])
      if not body.strip():
        return (None, 0)
      return (body, line_idx + 1)
  return (None, 0)


def _migration_version(digits: str, name: str) -> int:
  dated = DATE_VERSION_RE.match(name)
  if dated is None:
    return int(digits)
  # Pad so that names with and without a time part still sort by date.
  return int(dated.group(0).replace("-", "").ljust(DATE_VERSION_DIGITS, "0"))


def _parse_migration_path(path: str) -> dict[str, Any] | None:
  parts = [p for p in path.split("/") if p]
  if any(seg in IGNORED_SEGMENTS for seg in parts):
    return None
  if not path.lower().endswith(".sql"):
    return None
  m_sub = SUBDIR_MIGRATION_RE.match(path)
  if m_sub:
    root = m_sub.group("root") or "."
    ver = _migration_version(m_sub.group("ver"), parts[-2])
    leaf = m_sub.group("leaf").lower()
    direction = "down" if leaf == "down" else "up"
    return {"root": root, "version": ver, "direction": direction, "path": path}
  m_flat = FLAT_MIGRATION_RE.match(path)
  if m_flat:
    root = m_flat.group("root") or "."
    ver = _migration_version(m_flat.group("ver"), parts[-1])
    dir_tok = (m_flat.group("dir") or "").lower()
    direction = "down" if dir_tok == ".down" else "up"
    return {"root": root, "version": ver, "direction": direction, "path": path}
  return None


def _engine_named_by_folder(root: str) -> str | None:
  """A project that keeps one folder per engine has already said which engine runs the files."""
  segs = {seg.lower() for seg in root.split("/") if seg}
  named = {
    engine
    for engine, names in (
      ("unsupported", UNSUPPORTED_ENGINE_NAMES),
      ("postgres", {"postgres", "postgresql", "pg", "psql"}),
      ("sqlite", {"sqlite", "sqlite3"}),
    )
    if segs & names
  }
  return named.pop() if len(named) == 1 else None


def _classify_root_engine(root: str, contents: list[str]) -> str:
  segs = {seg.lower() for seg in root.split("/") if seg}
  if segs & UNSUPPORTED_ENGINE_NAMES:
    return "unsupported"
  pg_hint = bool(segs & {"postgres", "postgresql", "pg", "psql"}) or any(
    "postgres" in s for s in segs
  )
  sqlite_hint = bool(segs & {"sqlite", "sqlite3"}) or any("sqlite" in s for s in segs)

  unsup_hits = 0
  pg_hits = 0
  sqlite_hits = 0
  for text in contents:
    for rx in UNSUPPORTED_SQL_RES:
      if rx.search(text):
        unsup_hits += 1
    for rx in POSTGRES_SQL_RES:
      if rx.search(text):
        pg_hits += 1
    for rx in SQLITE_SQL_RES:
      if rx.search(text):
        sqlite_hits += 1

  if unsup_hits > 0 and pg_hits == 0 and sqlite_hits == 0:
    return "unsupported"
  if pg_hits > sqlite_hits or (pg_hint and not sqlite_hint and sqlite_hits == 0):
    return "postgres"
  if sqlite_hits > 0 or sqlite_hint:
    return "sqlite"
  return "sqlite"


def build_migration_plan(
  base_files: list[str],
  head_files: list[str],
  content_loader: Callable[[str, str], str | None] | None = None,
  skipped_entries: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
  """Pure, order-independent MigrationPlan builder (Spec Decision #6 & I1 P1-P3)."""
  excluded: list[dict[str, str]] = list(skipped_entries or [])
  seen_excluded: set[tuple[str, str]] = {(e["path"], e["reason"]) for e in excluded}

  def add_excluded(path: str, reason: str) -> None:
    key = (path, reason)
    if key not in seen_excluded:
      seen_excluded.add(key)
      excluded.append({"path": path, "reason": reason})

  base_sorted = sorted(set(base_files))
  head_sorted = sorted(set(head_files))
  base_set = set(base_sorted)

  # Load and inspect contents deterministically to detect LFS pointers & dialects.
  content_cache: dict[tuple[str, str], str | None] = {}

  def load_text(rev: str, path: str) -> str | None:
    key = (rev, path)
    if key not in content_cache:
      content_cache[key] = content_loader(rev, path) if content_loader else None
    return content_cache[key]

  base_parsed: list[dict[str, Any]] = []
  head_parsed: list[dict[str, Any]] = []

  for rev, file_list, bucket in (("base", base_sorted, base_parsed), ("head", head_sorted, head_parsed)):
    for path in file_list:
      if not path.lower().endswith(".sql"):
        continue
      parsed = _parse_migration_path(path)
      if parsed is None:
        if rev == "head" and path not in base_set:
          add_excluded(path, "non_migration_sql")
        continue
      txt = load_text(rev, path)
      if _is_lfs_pointer(txt):
        add_excluded(path, "lfs_pointer")
        continue
      has_inline_down = False
      if txt and parsed["direction"] == "up":
        down_body, _ = slice_migration_section(txt, "down")
        has_inline_down = down_body is not None
      bucket.append({**parsed, "inline_down": has_inline_down})

  def classify_file_dialect(path: str, text: str | None) -> str | None:
    leaf = path.rsplit("/", 1)[-1].lower()
    leaf_tokens = {tok for tok in re.split(r"[^a-z0-9]+", leaf) if tok}
    if leaf_tokens & UNSUPPORTED_ENGINE_NAMES:
      return "unsupported"
    pg_name = bool(leaf_tokens & {"postgres", "postgresql", "pg", "psql"})
    sqlite_name = bool(leaf_tokens & {"sqlite", "sqlite3"})
    unsup_hits = 0
    pg_hits = 0
    sqlite_hits = 0
    if text:
      for rx in UNSUPPORTED_SQL_RES:
        if rx.search(text):
          unsup_hits += 1
      for rx in POSTGRES_SQL_RES:
        if rx.search(text):
          pg_hits += 1
      for rx in SQLITE_SQL_RES:
        if rx.search(text):
          sqlite_hits += 1
    if unsup_hits > 0 and pg_hits == 0 and sqlite_hits == 0:
      return "unsupported"
    if pg_hits > sqlite_hits:
      return "postgres"
    if sqlite_hits > pg_hits:
      return "sqlite"
    if pg_name and not sqlite_name:
      return "postgres"
    if sqlite_name and not pg_name:
      return "sqlite"
    return None

  def migration_stem(path: str) -> str:
    return re.sub(r"(?:\.(?:up|down))?\.sql$", "", path, flags=re.IGNORECASE)

  # Group by (root, engine) so distinct dialects in the same directory stay isolated.
  roots = sorted({m["root"] for m in base_parsed} | {m["root"] for m in head_parsed})
  chains: list[dict[str, Any]] = []
  all_collisions: list[dict[str, Any]] = []

  for root in roots:
    r_base = [m for m in base_parsed if m["root"] == root]
    r_head = [m for m in head_parsed if m["root"] == root]
    sample_texts: list[str] = []
    explicit_by_path: dict[str, str | None] = {}
    for m in r_base:
      t = load_text("base", m["path"])
      if t:
        sample_texts.append(t)
      explicit_by_path[m["path"]] = classify_file_dialect(m["path"], t)
    for m in r_head:
      t = load_text("head", m["path"])
      if t:
        sample_texts.append(t)
      head_d = classify_file_dialect(m["path"], t)
      if head_d is not None or m["path"] not in explicit_by_path:
        explicit_by_path[m["path"]] = head_d

    stem_engine: dict[str, str] = {}
    for p, d in sorted(explicit_by_path.items()):
      if d is not None:
        stem_engine.setdefault(migration_stem(p), d)
    explicit_engines = {d for d in explicit_by_path.values() if d is not None}
    if len(explicit_engines) == 1:
      root_default = next(iter(explicit_engines))
    else:
      root_default = _classify_root_engine(root, sample_texts)

    folder_engine = _engine_named_by_folder(root)

    def resolve_engine(path: str) -> str:
      return folder_engine or explicit_by_path.get(path) or stem_engine.get(migration_stem(path)) or root_default

    engines = sorted({resolve_engine(m["path"]) for m in r_base} | {resolve_engine(m["path"]) for m in r_head})
    for engine in engines:
      e_base = [m for m in r_base if resolve_engine(m["path"]) == engine]
      e_head = [m for m in r_head if resolve_engine(m["path"]) == engine]
      base_inline_down = {m["path"]: bool(m["inline_down"]) for m in e_base}

      # Detect version collisions strictly within (root, engine, direction) on HEAD,
      # including inline -- migrate:down sections colliding with explicit .down.sql files.
      head_by_ver_dir: dict[tuple[int, str], list[dict[str, Any]]] = {}
      for m in e_head:
        is_new_self = m["path"] not in base_set
        head_by_ver_dir.setdefault((m["version"], m["direction"]), []).append(
          {"path": m["path"], "is_new": is_new_self}
        )
        if m["direction"] == "up" and m["inline_down"]:
          is_new_inline = is_new_self or (not base_inline_down.get(m["path"], False))
          head_by_ver_dir.setdefault((m["version"], "down"), []).append(
            {"path": m["path"], "is_new": is_new_inline}
          )

      root_collisions: list[dict[str, Any]] = []
      colliding_keys: set[tuple[int, str]] = set()
      for (ver, direction), entries in sorted(head_by_ver_dir.items()):
        paths = sorted({e["path"] for e in entries})
        if len(paths) >= 2 and any(e["is_new"] for e in entries):
          colliding_keys.add((ver, direction))
          col_obj = {
            "root": root,
            "engine": engine,
            "version": ver,
            "direction": direction,
            "paths": paths,
          }
          root_collisions.append(col_obj)
          all_collisions.append(col_obj)

      base_up = sorted(
        [
          {"version": m["version"], "path": m["path"], "direction": "up", "source_rev": "base"}
          for m in e_base
          if m["direction"] == "up"
        ],
        key=lambda x: (x["version"], x["path"]),
      )
      pr_up = sorted(
        [
          {
            "version": m["version"],
            "path": m["path"],
            "direction": "up",
            "source_rev": "head",
            "inline_down": m["inline_down"],
          }
          for m in e_head
          if m["direction"] == "up"
          and m["path"] not in base_set
          and (m["version"], "up") not in colliding_keys
        ],
        key=lambda x: (x["version"], x["path"]),
      )
      pr_up_versions = {m["version"] for m in pr_up}

      # Collect paired down entries for unambiguous PR up versions: explicit .down.sql or inline -- migrate:down.
      explicit_downs: dict[int, dict[str, Any]] = {}
      for m in e_head:
        if (
          m["direction"] == "down"
          and m["version"] in pr_up_versions
          and (m["version"], "down") not in colliding_keys
        ):
          explicit_downs[m["version"]] = {
            "version": m["version"],
            "path": m["path"],
            "direction": "down",
            "source_rev": "head",
            "inline_section": False,
          }
      for m in pr_up:
        if (
          m["inline_down"]
          and m["version"] not in explicit_downs
          and (m["version"], "down") not in colliding_keys
        ):
          explicit_downs[m["version"]] = {
            "version": m["version"],
            "path": m["path"],
            "direction": "down",
            "source_rev": "head",
            "inline_section": True,
          }

      # Strict reverse order of pr_up versions.
      pr_down = [
        explicit_downs[m["version"]]
        for m in reversed(pr_up)
        if m["version"] in explicit_downs
      ]

      has_pr_changes = bool(pr_up or root_collisions or any(m["path"] not in base_set for m in e_head))
      if has_pr_changes:
        chains.append({
          "root": root,
          "engine": engine,
          "base_up": base_up,
          "pr_up": pr_up,
          "pr_down": pr_down,
          "collisions": root_collisions,
          "has_pr_changes": True,
        })

  excluded.sort(key=lambda e: (e["path"], e["reason"]))
  all_collisions.sort(key=lambda c: (c["root"], c["engine"], c["version"], c["direction"]))
  chains.sort(key=lambda c: (c["root"], c["engine"]))
  return {
    "chains": chains,
    "collisions": all_collisions,
    "excluded": excluded,
  }


def _read_git_tree(repo: Path, rev: str) -> tuple[list[str], dict[str, str], list[dict[str, str]]]:
  proc = subprocess.run(
    ["git", "-C", str(repo), "ls-tree", "-r", "-z", rev],
    capture_output=True,
  )
  if proc.returncode != 0:
    raise RuntimeError(f"git ls-tree failed for {rev}: {proc.stderr.decode('utf-8', errors='replace').strip()}")
  files: list[str] = []
  blobs: dict[str, str] = {}
  skipped: list[dict[str, str]] = []
  for entry in proc.stdout.split(b"\x00"):
    if not entry:
      continue
    meta, _, raw_path = entry.partition(b"\t")
    path = raw_path.decode("utf-8", errors="replace")
    meta_parts = meta.decode("ascii", errors="replace").split()
    if len(meta_parts) < 3:
      continue
    mode, obj_type, sha = meta_parts[0], meta_parts[1], meta_parts[2]
    if mode == "160000" or obj_type == "commit":
      skipped.append({"path": path, "reason": "submodule"})
      continue
    if mode == "120000":
      skipped.append({"path": path, "reason": "symlink"})
      continue
    files.append(path)
    blobs[path] = sha
  return files, blobs, skipped


def _make_git_loader(repo: Path, base_blobs: dict[str, str], head_blobs: dict[str, str]) -> Callable[[str, str], str | None]:
  def loader(rev: str, path: str) -> str | None:
    sha = base_blobs.get(path) if rev == "base" else head_blobs.get(path)
    if not sha:
      return None
    proc = subprocess.run(
      ["git", "-C", str(repo), "cat-file", "-p", sha],
      capture_output=True,
    )
    if proc.returncode != 0:
      return None
    return proc.stdout.decode("utf-8", errors="replace")
  return loader


def _resolve_git_shas(repo: Path, base_ref: str, head_ref: str) -> tuple[str, str, str]:
  def rev_parse(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), "rev-parse", *args], capture_output=True, text=True)
  b = rev_parse(base_ref)
  if b.returncode != 0:
    raise RuntimeError(f"Unable to resolve base revision {base_ref}: {b.stderr.strip()}")
  h = rev_parse(head_ref)
  if h.returncode != 0:
    raise RuntimeError(f"Unable to resolve head revision {head_ref}: {h.stderr.strip()}")
  merge_sha = h.stdout.strip()
  # If merge commit, HEAD^2 is the PR head commit; otherwise same as HEAD.
  p2 = rev_parse("--verify", f"{head_ref}^2")
  pr_head_sha = p2.stdout.strip() if p2.returncode == 0 else merge_sha
  return b.stdout.strip(), pr_head_sha, merge_sha


def _emit_phase(kind: str, **fields: Any) -> None:
  parts = [kind]
  for k, v in fields.items():
    s = _sanitize_text(str(v))
    parts.append(f"{k}={s}")
  print(" ".join(parts), flush=True)


def _clone_sqlite(src: Path, dst: Path) -> None:
  if dst.exists():
    dst.unlink()
  src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
  dst_conn = sqlite3.connect(str(dst))
  try:
    src_conn.backup(dst_conn)
  finally:
    dst_conn.close()
    src_conn.close()


def _run_sqlite_cli(
  db_path: Path,
  sql_text: str,
  *,  # noqa: D400
  line_offset: int,
  log_dir: Path,
  case_name: str,
  phase_name: str,
  rel_path: str,
  start_ts: float,
  timeout_sec: float = 30.0,
) -> dict[str, Any]:
  sql_file = log_dir / f"sql_{case_name}_{phase_name}_{time.time_ns()}.sql"
  raw_log = log_dir / f"raw_{case_name}_{phase_name}_{time.time_ns()}.log"
  # Prepend PRAGMA foreign_keys=ON on line 1 instead of sqlite3 -cmd, because
  # sqlite3 3.54+ skips stdin when -cmd is passed without a positional SQL arg.
  clean_sql = sql_text.lstrip("\ufeff")
  if clean_sql and not clean_sql.endswith("\n"):
    clean_sql += "\n"
  sql_file.write_text("PRAGMA foreign_keys=ON;\n" + clean_sql, encoding="utf-8")
  _emit_phase(
    "BEGIN",
    engine="sqlite",
    case=case_name,
    phase=phase_name,
    file=_sanitize_path_display(rel_path, 120),
    elapsed_ms=int((time.monotonic() - start_ts) * 1000),
  )
  try:
    with sql_file.open("rb") as stdin_f:
      proc = subprocess.run(
        ["sqlite3", "-bail", str(db_path)],
        stdin=stdin_f,
        capture_output=True,
        timeout=max(1.0, timeout_sec),
      )
    stdout_txt = proc.stdout.decode("utf-8", errors="replace")
    stderr_txt = proc.stderr.decode("utf-8", errors="replace")
    raw_log.write_text(f"STDOUT:\n{stdout_txt}\nSTDERR:\n{stderr_txt}\n", encoding="utf-8")
    err_line = 0
    m = SQLITE_LINE_RE.search(stderr_txt)
    if m:
      err_line = max(1, int(m.group(1)) - 1) + line_offset
    first_err = ""
    for ln in stderr_txt.splitlines():
      if ln.strip():
        first_err = _sanitize_text(ln)
        break
    if m:
      # sqlite3 counts lines in the file it was fed; report the line in the migration instead.
      first_err = SQLITE_LINE_RE.sub(f"near line {err_line}", first_err, count=1)
    db_code = "OK" if proc.returncode == 0 else "SQLITE_ERROR"
    _emit_phase(
      "END",
      rc=proc.returncode,
      db_code=db_code,
      line=err_line,
      reason=first_err[:120] if first_err else "ok",
    )
    return {
      "ok": proc.returncode == 0,
      "rc": proc.returncode,
      "line": err_line,
      "db_code": db_code,
      "error": first_err,
      "raw_log": str(raw_log),
    }
  except subprocess.TimeoutExpired:
    _emit_phase("END", rc=124, db_code="TIMEOUT", line=0, reason="sql_timeout")
    return {
      "ok": False,
      "rc": 124,
      "line": 0,
      "db_code": "TIMEOUT",
      "error": "SQL execution timed out",
      "raw_log": str(raw_log),
    }
  finally:
    if sql_file.exists():
      sql_file.unlink()


def _quote_ident(name: str) -> str:
  return '"' + name.replace('"', '""') + '"'


def _inspect_sqlite_schema(conn: sqlite3.Connection) -> dict[str, Any]:
  tables: dict[str, dict[str, Any]] = {}
  rows = conn.execute(
    "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
  ).fetchall()
  # A search index keeps its own bookkeeping rows and rewrites them freely; they are not user data.
  index_internals = {
    r[1] for r in conn.execute("PRAGMA table_list").fetchall() if r[2] in ("virtual", "shadow")
  }
  for tname, ddl in rows:
    if tname in index_internals:
      continue
    qt = _quote_ident(tname)
    xinfo = conn.execute(f"PRAGMA table_xinfo({qt})").fetchall()
    cols = []
    for cid, name, ctype, notnull, dflt, pk, hidden in xinfo:
      cols.append({
        "cid": cid,
        "name": name,
        "type": (ctype or "").upper(),
        "notnull": bool(notnull),
        "default": dflt,
        "pk": int(pk),
        "hidden": int(hidden),
      })
    fks_raw = conn.execute(f"PRAGMA foreign_key_list({qt})").fetchall()
    fk_groups: dict[int, dict[str, Any]] = {}
    for fk_id, seq, ref_table, from_col, to_col, on_upd, on_del, _match in fks_raw:
      grp = fk_groups.setdefault(fk_id, {"ref_table": ref_table, "pairs": [], "on_delete": on_del})
      grp["pairs"].append((seq, from_col, to_col))
    fks = []
    for fk_id, grp in sorted(fk_groups.items()):
      grp["pairs"].sort(key=lambda x: x[0])
      fks.append({
        "id": fk_id,
        "ref_table": grp["ref_table"],
        "from_cols": [p[1] for p in grp["pairs"]],
        "to_cols": [p[2] for p in grp["pairs"]],
        "on_delete": grp["on_delete"],
      })
    unique_cols: set[str] = set()
    idx_list = conn.execute(f"PRAGMA index_list({qt})").fetchall()
    for idx_row in idx_list:
      idx_name, is_uniq = idx_row[1], bool(idx_row[2])
      if is_uniq:
        idx_cols = conn.execute(f"PRAGMA index_info({_quote_ident(idx_name)})").fetchall()
        for _seq, _cid, cname in idx_cols:
          if cname:
            unique_cols.add(cname)
    check_in_vals: dict[str, list[str]] = {}
    if ddl:
      for m in CHECK_IN_RE.finditer(ddl):
        col_k = m.group("col").lower()
        raw_vals = [v.strip().strip("'\"") for v in m.group("vals").split(",") if v.strip()]
        if raw_vals:
          check_in_vals[col_k] = raw_vals
    tables[tname] = {
      "ddl": ddl or "",
      "columns": cols,
      "fks": fks,
      "unique_cols": sorted(unique_cols),
      "check_in": check_in_vals,
    }
  triggers = [
    r[0] for r in conn.execute(
      "SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name"
    ).fetchall()
  ]
  indexes = [
    r[0] for r in conn.execute(
      "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
  ]
  return {"tables": tables, "triggers": triggers, "indexes": indexes}


def _normalized_schema_signature(schema: dict[str, Any]) -> dict[str, Any]:
  tbl_sig = {}
  for tname, info in sorted(schema["tables"].items()):
    tbl_sig[tname] = [
      (c["name"], c["type"], c["notnull"], c["pk"], c["hidden"])
      for c in info["columns"]
    ]
  return {
    "tables": tbl_sig,
    "triggers": schema["triggers"],
    "indexes": schema["indexes"],
  }


def _plan_seed_order(tables: dict[str, dict[str, Any]]) -> tuple[list[str], set[str], dict[str, set[str]]]:
  """Order tables parents first.

  Tables that reference each other are common, and one side is nearly always nullable. Such a reference
  is left NULL, so only a loop of mandatory references stays unordered.
  Returns (ordered tables, unordered tables, columns to leave NULL per table).
  """
  nullable = {t: {c["name"] for c in info["columns"] if not c["notnull"] and not c["pk"]} for t, info in tables.items()}
  null_cols: dict[str, set[str]] = {t: set() for t in tables}
  waiting: dict[str, list[tuple[str, set[str]]]] = {}
  for tname, info in tables.items():
    waiting[tname] = []
    for fk in info["fks"]:
      optional = nullable[tname] & set(fk["from_cols"])
      if fk["ref_table"] == tname:
        null_cols[tname] |= optional
      elif fk["ref_table"] in tables:
        waiting[tname].append((fk["ref_table"], optional))
  ordered: list[str] = []
  remaining = set(tables)
  while remaining:
    pending = {t: [w for w in waiting[t] if w[0] in remaining] for t in remaining}
    ready = sorted(t for t in remaining if not pending[t])
    if not ready:
      breakable = [t for t in remaining if all(optional for _, optional in pending[t])]
      if not breakable:
        return ordered, remaining, null_cols
      ready = [min(breakable, key=lambda t: (len(pending[t]), t))]
      for _, optional in pending[ready[0]]:
        null_cols[ready[0]] |= optional
    ordered.extend(ready)
    remaining -= set(ready)
  return ordered, set(), null_cols


def _synth_value(col: dict[str, Any], row_idx: int, check_in: dict[str, list[str]], *, duplicate: bool = False) -> Any:
  cname = col["name"]
  ctype = col["type"]
  allowed = check_in.get(cname.lower())
  if allowed:
    return allowed[0] if duplicate else allowed[row_idx % len(allowed)]
  idx = 1 if duplicate else (row_idx + 1)
  if "INT" in ctype:
    return 1000 + idx
  if any(tok in ctype for tok in ("REAL", "FLOA", "DOUB", "NUM", "DEC")):
    return 10.5 + idx
  if "BLOB" in ctype:
    return f"smr_blob_{idx}".encode("utf-8")
  if "BOOL" in ctype:
    return 1 if (idx % 2 == 1) else 0
  if "DATE" in ctype or "TIME" in ctype:
    return f"2026-01-0{min(idx, 9)} 00:00:0{min(idx, 9)}"
  if "email" in cname.lower():
    return f"smr{idx}@example.invalid"
  return f"smr_{cname}_{idx}"


def _read_seeded_pk_snapshot(
  conn: sqlite3.Connection,
  tname: str,
  pk_cols: list[str],
  all_cols: list[str],
  pk_tuples: list[tuple[Any, ...]],
) -> dict[tuple[Any, ...], dict[str, Any]]:
  if not pk_cols or not pk_tuples:
    return {}
  qt = _quote_ident(tname)
  qcols = ", ".join(_quote_ident(c) for c in all_cols)
  where_clause = " AND ".join(f"{_quote_ident(c)} = ?" for c in pk_cols)
  snap: dict[tuple[Any, ...], dict[str, Any]] = {}
  for pk_val in pk_tuples:
    row = conn.execute(f"SELECT {qcols} FROM {qt} WHERE {where_clause}", pk_val).fetchone()
    if row is not None:
      snap[pk_val] = dict(zip(all_cols, row))
  return snap


def _seed_sqlite_database(
  db_path: Path,
  schema: dict[str, Any],
  mode: str,
) -> dict[str, Any]:
  """Seed SQLite work DB in FK topological order and verify persisted rows via readback."""
  tables = schema["tables"]
  if not tables:
    return {"status": "NOT_APPLICABLE", "reason": "NO_TABLES", "tested": 0, "planned": 0, "snapshots": {}, "skipped_tables": {}}

  ordered, cyclic, null_cols = _plan_seed_order(tables)
  conn = sqlite3.connect(str(db_path))
  conn.execute("PRAGMA foreign_keys = ON;")
  tested_tables: list[str] = []
  skipped_tables: dict[str, str] = {}
  snapshots: dict[str, dict[str, Any]] = {}
  first_skip_reason = ""

  for ct in sorted(cyclic):
    skipped_tables[ct] = "FK_CYCLE"
    if not first_skip_reason:
      first_skip_reason = "FK_CYCLE"

  try:
    for tname in ordered:
      info = tables[tname]
      qt = _quote_ident(tname)
      visible_cols = [c for c in info["columns"] if c["hidden"] == 0]
      if not visible_cols:
        skipped_tables[tname] = "GENERATED_COLUMN"
        first_skip_reason = first_skip_reason or "GENERATED_COLUMN"
        continue
      pk_cols = [c["name"] for c in sorted(visible_cols, key=lambda c: c["pk"]) if c["pk"] > 0]
      unique_set = set(info["unique_cols"]) | set(pk_cols)

      # Identify dirty target columns for mode == 'dirty'.
      fk_from_cols = {fc for fk in info["fks"] for fc in fk["from_cols"]}
      nullable_targets = [
        c["name"] for c in visible_cols
        if not c["notnull"] and c["name"] not in unique_set and c["name"] not in fk_from_cols
      ]
      dup_targets = [
        c["name"] for c in visible_cols
        if c["name"] not in unique_set and c["name"] not in fk_from_cols
      ]
      if mode == "dirty" and not nullable_targets and not dup_targets:
        skipped_tables[tname] = "NOT_APPLICABLE"
        continue

      # Gather parent FK tuple pools from actually persisted rows.
      fk_pools: list[tuple[list[str], str, list[str], list[tuple[Any, ...]], int]] = []
      missing_parent = False
      for fk in info["fks"]:
        ref_t = fk["ref_table"]
        if ref_t == tname or null_cols[tname] & set(fk["from_cols"]):
          continue
        if ref_t not in tables:
          missing_parent = True
          break
        to_cols = fk["to_cols"]
        if not any(to_cols):
          # Reference parent PK.
          ref_pk = [c["name"] for c in sorted(tables[ref_t]["columns"], key=lambda c: c["pk"]) if c["pk"] > 0]
          to_cols = ref_pk or [tables[ref_t]["columns"][0]["name"]]
        qref_cols = ", ".join(_quote_ident(c) for c in to_cols)
        parent_rows = conn.execute(f"SELECT {qref_cols} FROM {_quote_ident(ref_t)} LIMIT 5").fetchall()
        if not parent_rows:
          missing_parent = True
          break
        null_cond = " OR ".join(f"c.{_quote_ident(fc)} IS NULL" for fc in fk["from_cols"])
        join_cond = " AND ".join(
          f"p.{_quote_ident(tc)} = c.{_quote_ident(fc)}" for fc, tc in zip(fk["from_cols"], to_cols)
        )
        base_matched = conn.execute(
          f"SELECT COUNT(*) FROM {qt} c WHERE NOT ({null_cond}) "
          f"AND EXISTS (SELECT 1 FROM {_quote_ident(ref_t)} p WHERE {join_cond})"
        ).fetchone()[0]
        fk_pools.append((fk["from_cols"], ref_t, to_cols, parent_rows, base_matched))
      if missing_parent:
        skipped_tables[tname] = "FK_TUPLE"
        first_skip_reason = first_skip_reason or "FK_TUPLE"
        continue

      # Compute safe starting PK offset above any existing base rows.
      base_count = conn.execute(f"SELECT COUNT(*) FROM {qt}").fetchone()[0]
      int_offset = 0
      if len(pk_cols) == 1:
        pk_c = next(c for c in visible_cols if c["name"] == pk_cols[0])
        if "INT" in pk_c["type"]:
          max_val = conn.execute(f"SELECT MAX({_quote_ident(pk_cols[0])}) FROM {qt}").fetchone()[0]
          if isinstance(max_val, int):
            int_offset = max(0, max_val - 999)

      target_rows = 3 if mode == "dirty" else 2
      col_names = [c["name"] for c in visible_cols]
      qcols = ", ".join(_quote_ident(c) for c in col_names)
      placeholders = ", ".join("?" for _ in col_names)
      sp_name = f"sp_seed_{len(tested_tables) + len(skipped_tables)}"
      conn.execute(f"SAVEPOINT {sp_name}")
      inserted_pk_tuples: list[tuple[Any, ...]] = []
      insert_err_reason = ""

      for r_idx in range(target_rows):
        row_map: dict[str, Any] = {}
        for c in visible_cols:
          cname = c["name"]
          if mode == "dirty":
            if r_idx == 0 and cname in nullable_targets:
              row_map[cname] = None
            elif r_idx in (1, 2) and cname in dup_targets:
              row_map[cname] = _synth_value(c, 0, info["check_in"], duplicate=True)
            else:
              val = _synth_value(c, r_idx + int_offset, info["check_in"], duplicate=False)
              row_map[cname] = val
          else:
            row_map[cname] = _synth_value(c, r_idx + int_offset, info["check_in"], duplicate=False)
        # Overlay verified parent FK tuples.
        for from_cols, _ref_t, _to_cols, pool, _base_m in fk_pools:
          chosen = pool[r_idx % len(pool)]
          for fc, pv in zip(from_cols, chosen):
            row_map[fc] = pv
        row_map.update(dict.fromkeys(null_cols[tname]))

        vals = [row_map[cn] for cn in col_names]
        try:
          conn.execute(f"INSERT INTO {qt} ({qcols}) VALUES ({placeholders})", vals)
          if pk_cols:
            inserted_pk_tuples.append(tuple(row_map[p] for p in pk_cols))
        except sqlite3.Error as exc:
          msg = str(exc)
          if "CHECK constraint" in msg:
            insert_err_reason = "CHECK_REJECTED"
          elif "FOREIGN KEY" in msg:
            insert_err_reason = "FK_TUPLE"
          elif "generated column" in msg.lower():
            insert_err_reason = "GENERATED_COLUMN"
          else:
            insert_err_reason = "CONSTRAINT_REJECTED"
          break

      if insert_err_reason:
        conn.execute(f"ROLLBACK TO {sp_name}")
        conn.execute(f"RELEASE {sp_name}")
        skipped_tables[tname] = insert_err_reason
        first_skip_reason = first_skip_reason or insert_err_reason
        continue

      # Mandatory readback verification (Spec Decision #8 / Seat 5).
      after_count = conn.execute(f"SELECT COUNT(*) FROM {qt}").fetchone()[0]
      actual_new = after_count - base_count
      fk_violations = conn.execute(f"PRAGMA foreign_key_check({qt})").fetchall()
      if actual_new < target_rows:
        conn.execute(f"ROLLBACK TO {sp_name}")
        conn.execute(f"RELEASE {sp_name}")
        skipped_tables[tname] = "TRIGGER_ROW_MISMATCH"
        first_skip_reason = first_skip_reason or "TRIGGER_ROW_MISMATCH"
        continue
      # PRAGMA foreign_key_check ignores rows where a composite FK column was nullified (MATCH SIMPLE),
      # so explicitly confirm target_rows new matched non-null FK tuples persisted.
      unmatched_fk = False
      for from_cols, ref_t, to_cols, _pool, base_matched in fk_pools:
        null_cond = " OR ".join(f"c.{_quote_ident(fc)} IS NULL" for fc in from_cols)
        join_cond = " AND ".join(
          f"p.{_quote_ident(tc)} = c.{_quote_ident(fc)}" for fc, tc in zip(from_cols, to_cols)
        )
        matched_after = conn.execute(
          f"SELECT COUNT(*) FROM {qt} c WHERE NOT ({null_cond}) "
          f"AND EXISTS (SELECT 1 FROM {_quote_ident(ref_t)} p WHERE {join_cond})"
        ).fetchone()[0]
        if matched_after - base_matched < target_rows:
          unmatched_fk = True
          break
      if fk_violations or unmatched_fk:
        conn.execute(f"ROLLBACK TO {sp_name}")
        conn.execute(f"RELEASE {sp_name}")
        skipped_tables[tname] = "FK_TUPLE"
        first_skip_reason = first_skip_reason or "FK_TUPLE"
        continue

      if mode == "dirty":
        # Confirm at least one NULL or duplicate group actually persisted.
        dirty_confirmed = False
        for nc in nullable_targets:
          n_cnt = conn.execute(f"SELECT COUNT(*) FROM {qt} WHERE {_quote_ident(nc)} IS NULL").fetchone()[0]
          if n_cnt >= 1:
            dirty_confirmed = True
            break
        if not dirty_confirmed:
          for dc in dup_targets:
            d_cnt = conn.execute(
              f"SELECT COUNT(*) FROM (SELECT {_quote_ident(dc)} FROM {qt} WHERE {_quote_ident(dc)} IS NOT NULL GROUP BY {_quote_ident(dc)} HAVING COUNT(*) > 1)"
            ).fetchone()[0]
            if d_cnt >= 1:
              dirty_confirmed = True
              break
        if not dirty_confirmed:
          conn.execute(f"ROLLBACK TO {sp_name}")
          conn.execute(f"RELEASE {sp_name}")
          skipped_tables[tname] = "DIRTY_READBACK_UNMET"
          first_skip_reason = first_skip_reason or "DIRTY_READBACK_UNMET"
          continue

      conn.execute(f"RELEASE {sp_name}")
      tested_tables.append(tname)
      if pk_cols:
        snapshots[tname] = {
          "pk_cols": pk_cols,
          "cols": col_names,
          "rows": _read_seeded_pk_snapshot(conn, tname, pk_cols, col_names, inserted_pk_tuples),
        }

    conn.commit()
  finally:
    conn.close()

  planned = len(tables)
  if not tested_tables:
    if mode == "dirty" and all(r == "NOT_APPLICABLE" for r in skipped_tables.values()):
      return {"status": "NOT_APPLICABLE", "reason": "NO_DIRTY_TARGETS", "tested": 0, "planned": planned, "snapshots": {}, "skipped_tables": skipped_tables}
    return {
      "status": "SKIP_SEED",
      "reason": first_skip_reason or "SEED_UNMET",
      "tested": 0,
      "planned": planned,
      "snapshots": {},
      "skipped_tables": skipped_tables,
    }
  return {
    "status": "SEEDED",
    "reason": "OK",
    "tested": len(tested_tables),
    "planned": planned,
    "snapshots": snapshots,
    "skipped_tables": skipped_tables,
  }


def _detect_sqlite_pk_data_loss(
  db_path: Path,
  pre_snapshots: dict[str, dict[str, Any]],
  pr_sql_joined: str,
  root: str,
  last_pr_file: str,
) -> list[dict[str, Any]]:
  """Detect unexpected PK row loss (cascade) and retained-column nullification on seeded rows."""
  findings: list[dict[str, Any]] = []
  conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
  try:
    post_schema = _inspect_sqlite_schema(conn)
    for tname, snap in sorted(pre_snapshots.items()):
      if tname not in post_schema["tables"]:
        # Whole table was intentionally dropped and not recreated.
        continue
      post_cols = {c["name"] for c in post_schema["tables"][tname]["columns"] if c["hidden"] == 0}
      pk_cols = snap["pk_cols"]
      if not all(p in post_cols for p in pk_cols):
        continue
      # Check if PR SQL explicitly deletes from this table.
      explicit_delete = bool(
        re.search(rf"\bDELETE\s+FROM\s+\"?{re.escape(tname)}\"?\b", pr_sql_joined, re.IGNORECASE)
      )
      retained_cols = [c for c in snap["cols"] if c in post_cols]
      post_rows = _read_seeded_pk_snapshot(
        conn, tname, pk_cols, retained_cols, list(snap["rows"].keys())
      )
      missing_pks = [pk for pk in snap["rows"] if pk not in post_rows]
      if missing_pks and not explicit_delete:
        findings.append({
          "rule": "SQLITE_DATA_LOSS",
          "detail_kind": "rows_lost",
          "severity": "error",
          "blocking": True,
          "root": root,
          "file": last_pr_file,
          "line": 1,
          "db_code": "DATA_LOSS_ROWS",
          "scenario": "clean",
          "target": tname,
          "message": f"SQLite clean scenario lost {len(missing_pks)}/{len(snap['rows'])} seeded row(s) in {tname} (likely ON DELETE CASCADE during table rebuild).",
          "fix": "Move PRAGMA foreign_keys=OFF before BEGIN; verify child rows survive rebuild before PRAGMA foreign_keys=ON.",
        })
      nullified_cols: list[str] = []
      for pk, before_row in snap["rows"].items():
        after_row = post_rows.get(pk)
        if after_row is None:
          continue
        for col in retained_cols:
          if before_row.get(col) is not None and after_row.get(col) is None:
            if col not in nullified_cols:
              nullified_cols.append(col)
      if nullified_cols:
        cols_str = ", ".join(nullified_cols)
        findings.append({
          "rule": "SQLITE_DATA_LOSS",
          "detail_kind": "column_nullified",
          "severity": "error",
          "blocking": True,
          "root": root,
          "file": last_pr_file,
          "line": 1,
          "db_code": "DATA_LOSS_COLUMN",
          "scenario": "clean",
          "target": f"{tname}.{cols_str}",
          "message": f"SQLite clean scenario nullified non-null value(s) in retained column(s) {tname}({cols_str}) (likely omitted from INSERT...SELECT during table rebuild).",
          "fix": f"Copy {cols_str} explicitly in INSERT INTO ... SELECT during table rebuild.",
        })
  finally:
    conn.close()
  return findings


def _parse_deadline_epoch() -> float | None:
  raw = os.environ.get("CG_DEADLINE", "").strip()
  if not raw:
    return None
  try:
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
      dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()
  except ValueError:
    return None


def _remaining_budget_sec(deadline_epoch: float | None) -> float | None:
  if deadline_epoch is None:
    return None
  return (deadline_epoch - DEADLINE_RESERVE_SEC) - time.time()


def _sql_timeout_sec(deadline_epoch: float | None) -> float:
  rem = _remaining_budget_sec(deadline_epoch)
  if rem is None:
    return DEFAULT_SQL_TIMEOUT_SEC
  return max(1.0, min(DEFAULT_SQL_TIMEOUT_SEC, rem))


def _is_disk_low(work_dir: Path) -> bool:
  min_free_mib = int(os.environ.get("SMR_MIN_FREE_MIB", "50"))
  return shutil.disk_usage(work_dir).free < min_free_mib * 1024 * 1024


def _sqlite_schema_columns(schema: dict[str, Any]) -> set[tuple[str, str, str]]:
  cols: set[tuple[str, str, str]] = set()
  for tname, info in schema.get("tables", {}).items():
    for c in info.get("columns", []):
      if c.get("hidden", 0) == 0:
        cols.add(("main", tname, c["name"]))
  return cols


def _find_pr_column_change_line(
  pr_up_prepared: list[tuple[dict[str, Any], str, int]],
  table: str,
  col: str,
) -> tuple[str, int]:
  drop_re = re.compile(
    rf"\b(?:DROP|RENAME)\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?[\"`]?{re.escape(col)}[\"`]?\b",
    re.IGNORECASE,
  )
  table_re = re.compile(rf"\b{re.escape(table)}\b", re.IGNORECASE)
  fallback_file = pr_up_prepared[-1][0]["path"] if pr_up_prepared else ""
  for mig, sql_body, offset in pr_up_prepared:
    lines = sql_body.splitlines()
    for idx, line in enumerate(lines, start=1):
      if drop_re.search(line):
        # Confirm table name appears in this file or on the same statement window.
        window = "\n".join(lines[max(0, idx - 4):min(len(lines), idx + 2)])
        if table_re.search(window) or table_re.search(sql_body):
          return mig["path"], idx + offset
  return fallback_file, 1


def _scan_rolling_deploy_refs(
  base_cols: set[tuple[str, str, str]],
  post_cols: set[tuple[str, str, str]],
  pr_up_prepared: list[tuple[dict[str, Any], str, int]],
  base_files: list[str],
  loader: Callable[[str, str], str | None],
  root: str,
  strict: bool,
) -> list[dict[str, Any]]:
  """Flag table-qualified base-code candidate references to dropped/renamed columns (Spec Decision #9)."""
  removed = sorted(base_cols - post_cols)
  if not removed:
    return []
  post_tables = {(s, t) for s, t, _c in post_cols}
  # Prioritize columns removed from tables that still exist; also include dropped-table columns.
  targets = [(s, t, c) for s, t, c in removed if (s, t) in post_tables]
  if not targets:
    targets = removed

  # Filter safe non-migration source code paths from base_files (symlinks already excluded by _read_git_tree).
  code_files: list[str] = []
  for rel in base_files:
    if not _is_safe_annotation_path(rel):
      continue
    parts = [p for p in rel.split("/") if p]
    if any(seg in IGNORED_SEGMENTS for seg in parts):
      continue
    ext = Path(rel).suffix.lower()
    if ext not in SOURCE_CODE_EXTS:
      continue
    code_files.append(rel)

  if not code_files:
    return []

  patterns: dict[tuple[str, str, str], tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]] = {}
  for s, t, c in targets:
    # 1. Explicit table.column (optional quotes/backticks around identifiers).
    qual_re = re.compile(
      rf"(?<![A-Za-z0-9_])[\"`]?{re.escape(t)}[\"`]?\s*\.\s*[\"`]?{re.escape(c)}[\"`]?(?![A-Za-z0-9_])",
      re.IGNORECASE,
    )
    # 2. Same-line SQL statement referencing both the specific table and column.
    sql_tbl_re = re.compile(
      rf"\b(?:FROM|JOIN|UPDATE|INTO)\s+[\"`]?(?:{re.escape(s)}\.)?{re.escape(t)}[\"`]?(?![A-Za-z0-9_])",
      re.IGNORECASE,
    )
    col_word_re = re.compile(rf"(?<![A-Za-z0-9_.])[\"`]?{re.escape(c)}[\"`]?(?![A-Za-z0-9_])", re.IGNORECASE)
    patterns[(s, t, c)] = (qual_re, sql_tbl_re, col_word_re)

  hits_by_target: dict[tuple[str, str, str], list[str]] = {}
  for rel in code_files:
    text = loader("base", rel)
    if not text or len(text.encode("utf-8", errors="ignore")) > 512 * 1024:
      continue
    for lineno, line in enumerate(text.splitlines(), start=1):
      stripped = line.lstrip()
      if stripped.startswith(("#", "//", "--", "/*", "*")):
        continue
      for key, (qual_re, sql_tbl_re, col_word_re) in patterns.items():
        if len(hits_by_target.get(key, [])) >= 5:
          continue
        if qual_re.search(line) or (sql_tbl_re.search(line) and col_word_re.search(line)):
          hits_by_target.setdefault(key, []).append(f"{rel}:{lineno}")

  findings: list[dict[str, Any]] = []
  for (s, t, c), refs in sorted(hits_by_target.items()):
    pr_file, pr_line = _find_pr_column_change_line(pr_up_prepared, t, c)
    refs_str = ", ".join(refs[:3])
    more = f" (+{len(refs) - 3} more)" if len(refs) > 3 else ""
    findings.append({
      "rule": "ROLLING_DEPLOY_CANDIDATE",
      "severity": "error" if strict else "warning",
      "blocking": strict,
      "root": root,
      "file": pr_file,
      "line": pr_line,
      "db_code": "ROLLING_DEPLOY_REF",
      "scenario": "rolling_deploy",
      "target": f"{t}.{c}",
      "message": f"Candidate reference(s) to dropped/renamed column {t}.{c} found in base code ({refs_str}{more}).",
      "fix": f"Deploy app code stopping reads/writes to {t}.{c} first, then drop/rename the column in a follow-up PR (expand-contract).",
    })
  return findings


def _collision_findings(chain: dict[str, Any], strict: bool) -> list[dict[str, Any]]:
  """Warn by default: Prisma and others allow equal versions, and only the owner knows which tool runs them."""
  root = chain["root"]
  findings = []
  for col in chain["collisions"]:
    p_list = ", ".join(_sanitize_path_display(p, 80) for p in col["paths"])
    findings.append({
      "rule": "VERSION_COLLISION",
      "severity": "error" if strict else "warning",
      "blocking": strict,
      "root": root,
      "file": col["paths"][-1],
      "line": 1,
      "db_code": "VERSION_COLLISION",
      "scenario": "merge_tree",
      "target": f"{root}#v{col['version']}",
      "message": f"Duplicate {col['direction']} migration version {col['version']} in {root}: {p_list}. These files were NOT rehearsed.",
      "fix": "If your migration tool needs unique versions, renumber one of them.",
    })
  return findings


CHANGED_TABLE_RE = re.compile(
  r"\b(?:ALTER\s+TABLE(?:\s+IF\s+EXISTS)?(?:\s+ONLY)?|UPDATE(?:\s+ONLY)?|INDEX\b[^;]*?\bON(?:\s+ONLY)?)\s+"
  r"(?:[\"`\[]?\w+[\"`\]]?\.)?[\"`\[]?(?P<table>\w+)",
  re.IGNORECASE,
)


def _unseeded_target_findings(
  root: str,
  prepared: list[tuple[dict[str, Any], str, int]],
  skipped_tables: dict[str, str],
) -> list[dict[str, Any]]:
  """Without rows in the table a PR changes, a pass says nothing about that table."""
  reasons = {key.rsplit(".", 1)[-1].lower(): reason for key, reason in skipped_tables.items()}
  findings = []
  for mig, sql, offset in prepared:
    for m in CHANGED_TABLE_RE.finditer(sql):
      name = m.group("table")
      reason = reasons.pop(name.lower(), None)
      if reason is None:
        continue
      findings.append({
        "rule": "TARGET_NOT_SEEDED",
        "severity": "warning",
        "blocking": False,
        "root": root,
        "file": mig["path"],
        "line": sql.count("\n", 0, m.start("table")) + 1 + offset,
        "db_code": str(reason),
        "scenario": "clean",
        "target": name,
        "message": f"No test rows could be created in {name} ({reason}), so this result says nothing about existing rows there.",
        "fix": f"Review the change to {name} by hand.",
      })
  return findings


def _unreplayable_on_empty(
  engine: str,
  chain: dict[str, Any],
  mig: dict[str, Any],
  res: dict[str, Any],
  base_applied: int,
  findings: list[dict[str, Any]],
  skipped_checks: list[str],
  scenarios: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """The PR needs something this replay does not have, so rows cannot be what broke it."""
  root = chain["root"]
  findings.append({
    "rule": "SKIP_PR_SQL",
    "severity": "warning",
    "blocking": False,
    "root": root,
    "file": mig["path"],
    "line": res["line"] or 1,
    "db_code": res["db_code"],
    "scenario": "empty",
    "target": root,
    "message": f"Fails on an empty database too ({res['error']}), so it was NOT rehearsed with rows.",
    "fix": "Check the SQL, or whether this folder holds every migration the PR depends on.",
  })
  return ({
    "root": root,
    "engine": engine,
    "verdict": "SKIP_BASE_SQL",
    "base_applied": base_applied,
    "base_expected": len(chain["base_up"]),
    "pr_applied": 0,
    "pr_expected": len(chain["pr_up"]),
    "first_failed_file": mig["path"],
    "line": res["line"],
    "db_code": res["db_code"],
    "scenarios": scenarios,
    "up_down": {"status": "NOT_APPLICABLE"},
    "skipped_checks": [*skipped_checks, "EMPTY_REPLAY_FAILED"],
  }, findings)


def _suggest_sql_fix(err_msg: str, scenario: str) -> str:
  low = err_msg.lower()
  if "not null" in low or "contains null values" in low:
    return "Add a valid DEFAULT value or add the column nullable, backfill existing rows, then enforce NOT NULL."
  if "unique" in low:
    return "Deduplicate existing rows (or handle NULL/duplicates) before creating the UNIQUE index or constraint."
  if "foreign key" in low:
    return "Ensure parent rows exist or disable PRAGMA foreign_keys=OFF before BEGIN during table rebuild."
  return f"Inspect the failing statement under the {scenario} data scenario and make the migration safe for existing rows."


def _rehearse_sqlite_chain(
  chain: dict[str, Any],
  loader: Callable[[str, str], str | None],
  base_files: list[str],
  work_dir: Path,
  log_dir: Path,
  start_ts: float,
  strict: bool,
  deadline_epoch: float | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  root = chain["root"]
  findings: list[dict[str, Any]] = []
  skipped_checks: list[str] = []

  # 1. Surface merge-tree version collisions.
  findings.extend(_collision_findings(chain, strict))
  if findings:
    skipped_checks.append("VERSION_COLLISION")

  base_up = chain["base_up"]
  pr_up = chain["pr_up"]
  pr_down = chain["pr_down"]

  if not pr_up:
    verdict = "PASS" if not findings else "FAIL_PR_SQL" if strict else "SKIP_BASE_SQL"
    return ({
      "root": root,
      "engine": "sqlite",
      "verdict": verdict,
      "base_applied": 0,
      "base_expected": len(base_up),
      "pr_applied": 0,
      "pr_expected": 0,
      "first_failed_file": findings[0]["file"] if findings else "",
      "line": findings[0]["line"] if findings else 0,
      "db_code": findings[0]["db_code"] if findings else "",
      "scenarios": {},
      "up_down": {"status": "NOT_APPLICABLE"},
      "skipped_checks": skipped_checks,
    }, findings)

  # Deadline & disk pre-checks on /var/tmp (never mask existing blocking findings like collisions).
  rem_budget = _remaining_budget_sec(deadline_epoch)
  if rem_budget is not None and rem_budget <= 0:
    return ({
      "root": root,
      "engine": "sqlite",
      "verdict": "FAIL_PR_SQL" if findings else "SKIP_BASE_SQL",
      "base_applied": 0,
      "base_expected": len(base_up),
      "pr_applied": 0,
      "pr_expected": len(pr_up),
      "first_failed_file": findings[0]["file"] if findings else "",
      "line": findings[0]["line"] if findings else 0,
      "db_code": findings[0]["db_code"] if findings else "DEADLINE_CUTOFF",
      "scenarios": {},
      "up_down": {"status": "NOT_APPLICABLE"},
      "skipped_checks": ["DEADLINE_CUTOFF"],
    }, findings)

  if _is_disk_low(work_dir):
    return ({
      "root": root,
      "engine": "sqlite",
      "verdict": "FAIL_PR_SQL" if findings else "SKIP_BASE_SQL",
      "base_applied": 0,
      "base_expected": len(base_up),
      "pr_applied": 0,
      "pr_expected": len(pr_up),
      "first_failed_file": findings[0]["file"] if findings else "",
      "line": findings[0]["line"] if findings else 0,
      "db_code": findings[0]["db_code"] if findings else "DISK_LOW",
      "scenarios": {},
      "up_down": {"status": "NOT_APPLICABLE"},
      "skipped_checks": ["DISK_LOW"],
    }, findings)

  # 2. Replay base migrations ONCE into base.sqlite on work_dir.
  chain_dir = Path(tempfile.mkdtemp(prefix="smr_sq_", dir=str(work_dir)))
  base_db = chain_dir / "base.sqlite"
  base_applied = 0
  try:
    for mig in base_up:
      rem_step = _remaining_budget_sec(deadline_epoch)
      if rem_step is not None and rem_step <= 0:
        return ({
          "root": root,
          "engine": "sqlite",
          "verdict": "FAIL_PR_SQL" if findings else "SKIP_BASE_SQL",
          "base_applied": base_applied,
          "base_expected": len(base_up),
          "pr_applied": 0,
          "pr_expected": len(pr_up),
          "first_failed_file": findings[0]["file"] if findings else mig["path"],
          "line": findings[0]["line"] if findings else 0,
          "db_code": findings[0]["db_code"] if findings else "DEADLINE_CUTOFF",
          "scenarios": {},
          "up_down": {"status": "NOT_APPLICABLE"},
          "skipped_checks": ["DEADLINE_CUTOFF"],
        }, findings)
      raw_sql = loader("base", mig["path"]) or ""
      sliced_sql, offset = slice_migration_section(raw_sql, "up")
      if sliced_sql is None:
        base_applied += 1
        continue
      res = _run_sqlite_cli(
        base_db, sliced_sql, line_offset=offset, log_dir=log_dir,
        case_name="base", phase_name="base_replay", rel_path=mig["path"], start_ts=start_ts,
        timeout_sec=_sql_timeout_sec(deadline_epoch),
      )
      if not res["ok"]:
        findings.append({
          "rule": "SKIP_BASE_SQL",
          "severity": "notice",
          "blocking": False,
          "root": root,
          "file": mig["path"],
          "line": res["line"] or 1,
          "db_code": res["db_code"],
          "scenario": "base",
          "target": root,
          "message": f"Base migration replay failed ({res['error']}); PR migrations in {root} were NOT verified (0 replayed).",
          "fix": "Ensure base migrations apply cleanly on SQLite or review unsupported extensions.",
        })
        return ({
          "root": root,
          "engine": "sqlite",
          "verdict": "FAIL_PR_SQL" if any(f.get("blocking") for f in findings) else "SKIP_BASE_SQL",
          "base_applied": base_applied,
          "base_expected": len(base_up),
          "pr_applied": 0,
          "pr_expected": len(pr_up),
          "first_failed_file": mig["path"],
          "line": res["line"],
          "db_code": res["db_code"],
          "scenarios": {},
          "up_down": {"status": "NOT_APPLICABLE"},
          "skipped_checks": ["BASE_REPLAY_FAILED"],
        }, findings)
      base_applied += 1

    if not base_db.exists():
      sqlite3.connect(str(base_db)).close()

    conn_base = sqlite3.connect(f"file:{base_db}?mode=ro", uri=True)
    try:
      base_schema = _inspect_sqlite_schema(conn_base)
    finally:
      conn_base.close()

    # Prepare PR up SQL sections once.
    pr_up_prepared: list[tuple[dict[str, Any], str, int]] = []
    for mig in pr_up:
      raw_sql = loader("head", mig["path"]) or ""
      sliced_sql, offset = slice_migration_section(raw_sql, "up")
      if sliced_sql is not None:
        pr_up_prepared.append((mig, sliced_sql, offset))
    pr_sql_joined = "\n".join(s for _, s, _ in pr_up_prepared)

    scenarios: dict[str, dict[str, Any]] = {}
    pr_applied_count = 0

    # Helper to run PR up sequence against a cloned working DB.
    def run_pr_sequence(work_db: Path, scenario_name: str) -> tuple[bool, int, dict[str, Any] | None, dict[str, Any] | None]:
      applied = 0
      for mig, sql_body, offset in pr_up_prepared:
        res = _run_sqlite_cli(
          work_db, sql_body, line_offset=offset, log_dir=log_dir,
          case_name=scenario_name, phase_name="pr_up", rel_path=mig["path"], start_ts=start_ts,
        )
        if not res["ok"]:
          return False, applied, mig, res
        applied += 1
      return True, applied, None, None

    # 3. Scenario: empty + rolling-deploy column diff scan.
    work_empty = chain_dir / "work_empty.sqlite"
    _clone_sqlite(base_db, work_empty)
    try:
      ok_e, app_e, fail_mig_e, fail_res_e = run_pr_sequence(work_empty, "empty")
      if ok_e:
        scenarios["empty"] = {"status": "PASS", "applied": app_e}
        pr_applied_count = max(pr_applied_count, app_e)
        conn_post_e = sqlite3.connect(f"file:{work_empty}?mode=ro", uri=True)
        try:
          post_empty_schema = _inspect_sqlite_schema(conn_post_e)
        finally:
          conn_post_e.close()
        rd_findings = _scan_rolling_deploy_refs(
          _sqlite_schema_columns(base_schema),
          _sqlite_schema_columns(post_empty_schema),
          pr_up_prepared,
          base_files,
          loader,
          root,
          strict,
        )
        findings.extend(rd_findings)
      else:
        assert fail_mig_e is not None and fail_res_e is not None
        scenarios["empty"] = {"status": "FAIL", "file": fail_mig_e["path"], "line": fail_res_e["line"], "error": fail_res_e["error"]}
        if not strict and MISSING_PIECE_RE.search(fail_res_e["error"]):
          return _unreplayable_on_empty(
            "sqlite", chain, fail_mig_e, fail_res_e, base_applied, findings, skipped_checks, scenarios
          )
        findings.append({
          "rule": "FAIL_PR_SQL",
          "severity": "error",
          "blocking": True,
          "root": root,
          "file": fail_mig_e["path"],
          "line": fail_res_e["line"] or 1,
          "db_code": fail_res_e["db_code"],
          "scenario": "empty",
          "target": root,
          "message": f"SQLite empty scenario failed: {fail_res_e['error']}",
          "fix": _suggest_sql_fix(fail_res_e["error"], "empty"),
        })
    finally:
      if work_empty.exists():
        work_empty.unlink()

    # 4. Scenario: clean (2 distinct rows + mandatory readback + PK data-loss detection).
    work_clean = chain_dir / "work_clean.sqlite"
    _clone_sqlite(base_db, work_clean)
    clean_seed_ok = False
    clean_pr_ok = False
    try:
      seed_c = _seed_sqlite_database(work_clean, base_schema, "clean")
      findings.extend(_unseeded_target_findings(root, pr_up_prepared, seed_c.get("skipped_tables") or {}))
      if seed_c["status"] != "SEEDED":
        scenarios["clean"] = {
          "status": seed_c["status"],
          "reason": seed_c["reason"],
          "tested": seed_c["tested"],
          "planned": seed_c["planned"],
          "skipped_tables": seed_c["skipped_tables"],
        }
        if seed_c["status"] == "SKIP_SEED":
          skipped_checks.append(f"clean:{seed_c['reason']}")
      else:
        clean_seed_ok = True
        if seed_c["skipped_tables"]:
          skipped_checks.append(f"clean_partial:{len(seed_c['skipped_tables'])}")
        ok_c = True
        app_c = 0
        fail_mig_c: dict[str, Any] | None = None
        fail_res_c: dict[str, Any] | None = None
        first_loss_file: dict[tuple[str, str], str] = {}
        for mig, sql_body, offset in pr_up_prepared:
          res_c = _run_sqlite_cli(
            work_clean, sql_body, line_offset=offset, log_dir=log_dir,
            case_name="clean", phase_name="pr_up", rel_path=mig["path"], start_ts=start_ts,
          )
          if not res_c["ok"]:
            ok_c = False
            fail_mig_c = mig
            fail_res_c = res_c
            break
          app_c += 1
          step_losses = _detect_sqlite_pk_data_loss(
            work_clean, seed_c["snapshots"], sql_body, root, mig["path"],
          )
          for slf in step_losses:
            t_key = (slf["target"].split(".", 1)[0], slf["detail_kind"])
            first_loss_file.setdefault(t_key, mig["path"])
        if ok_c:
          clean_pr_ok = True
          pr_applied_count = max(pr_applied_count, app_c)
          scenarios["clean"] = {
            "status": "PASS",
            "reason": "OK",
            "tested": seed_c["tested"],
            "planned": seed_c["planned"],
            "skipped_tables": seed_c["skipped_tables"],
          }
          loss_findings = _detect_sqlite_pk_data_loss(
            work_clean, seed_c["snapshots"], pr_sql_joined, root, pr_up[-1]["path"],
          )
          for lf in loss_findings:
            t_key = (lf["target"].split(".", 1)[0], lf["detail_kind"])
            if t_key in first_loss_file:
              lf["file"] = first_loss_file[t_key]
          findings.extend(loss_findings)
        else:
          assert fail_mig_c is not None and fail_res_c is not None
          scenarios["clean"] = {
            "status": "FAIL",
            "reason": fail_res_c["db_code"],
            "file": fail_mig_c["path"],
            "line": fail_res_c["line"],
            "tested": seed_c["tested"],
            "planned": seed_c["planned"],
            "skipped_tables": seed_c["skipped_tables"],
          }
          findings.append({
            "rule": "FAIL_PR_SQL",
            "severity": "error",
            "blocking": True,
            "root": root,
            "file": fail_mig_c["path"],
            "line": fail_res_c["line"] or 1,
            "db_code": fail_res_c["db_code"],
            "scenario": "clean",
            "target": root,
            "message": f"SQLite clean (2 seeded rows) scenario failed: {fail_res_c['error']}",
            "fix": _suggest_sql_fix(fail_res_c["error"], "clean"),
          })
    finally:
      if work_clean.exists():
        work_clean.unlink()

    # 5. Scenario: dirty (NULL + duplicate rows; default ::warning unless SMR_STRICT=1).
    work_dirty = chain_dir / "work_dirty.sqlite"
    _clone_sqlite(base_db, work_dirty)
    try:
      seed_d = _seed_sqlite_database(work_dirty, base_schema, "dirty")
      if seed_d["status"] != "SEEDED":
        scenarios["dirty"] = {
          "status": seed_d["status"],
          "reason": seed_d["reason"],
          "tested": seed_d["tested"],
          "planned": seed_d["planned"],
        }
        if seed_d["status"] == "SKIP_SEED":
          skipped_checks.append(f"dirty:{seed_d['reason']}")
      else:
        ok_d, _app_d, fail_mig_d, fail_res_d = run_pr_sequence(work_dirty, "dirty")
        if ok_d:
          scenarios["dirty"] = {"status": "PASS", "reason": "OK", "tested": seed_d["tested"], "planned": seed_d["planned"]}
        else:
          assert fail_mig_d is not None and fail_res_d is not None
          scenarios["dirty"] = {
            "status": "FAIL",
            "reason": fail_res_d["db_code"],
            "file": fail_mig_d["path"],
            "line": fail_res_d["line"],
          }
          # Only emit dirty finding if empty & clean did not already fail on the same file.
          already_failed = scenarios.get("empty", {}).get("status") == "FAIL" or scenarios.get("clean", {}).get("status") == "FAIL"
          if not already_failed:
            findings.append({
              "rule": "DIRTY_SEED_FAIL",
              "severity": "error" if strict else "warning",
              "blocking": strict,
              "root": root,
              "file": fail_mig_d["path"],
              "line": fail_res_d["line"] or 1,
              "db_code": fail_res_d["db_code"],
              "scenario": "dirty",
              "target": root,
              "message": f"SQLite dirty (NULL/duplicate rows) scenario failed while empty/clean passed: {fail_res_d['error']}",
              "fix": _suggest_sql_fix(fail_res_d["error"], "dirty"),
            })
    finally:
      if work_dirty.exists():
        work_dirty.unlink()

    # 6. Scenario: up -> down round-trip verification (schema_restored vs seed_data_restored split).
    up_down: dict[str, Any] = {"status": "NOT_APPLICABLE"}
    if pr_down and (clean_pr_ok or scenarios.get("empty", {}).get("status") == "PASS"):
      work_down = chain_dir / "work_down.sqlite"
      _clone_sqlite(base_db, work_down)
      try:
        base_sig = _normalized_schema_signature(base_schema)
        seed_ud = _seed_sqlite_database(work_down, base_schema, "clean")
        ok_up, _a_up, _fm_up, _fr_up = run_pr_sequence(work_down, "down_prep")
        if ok_up:
          down_failed = False
          for dmig in pr_down:
            raw_d = loader("head", dmig["path"]) or ""
            if dmig.get("inline_section"):
              d_sql, d_off = slice_migration_section(raw_d, "down")
            else:
              d_sql, d_off = raw_d, 0
            if d_sql is None:
              continue
            d_res = _run_sqlite_cli(
              work_down, d_sql, line_offset=d_off, log_dir=log_dir,
              case_name="down", phase_name="pr_down", rel_path=dmig["path"], start_ts=start_ts,
            )
            if not d_res["ok"]:
              down_failed = True
              up_down = {
                "status": "FAIL",
                "schema_restored": False,
                "seed_data_restored": False,
                "file": dmig["path"],
                "line": d_res["line"],
              }
              findings.append({
                "rule": "DOWN_MIGRATION_FAILED",
                "severity": "error",
                "blocking": True,
                "root": root,
                "file": dmig["path"],
                "line": d_res["line"] or 1,
                "db_code": d_res["db_code"],
                "scenario": "down",
                "target": root,
                "message": f"Rollback (down) migration failed: {d_res['error']}",
                "fix": "Fix the paired down migration so it reverses the PR up migration cleanly.",
              })
              break
          if not down_failed:
            conn_post = sqlite3.connect(f"file:{work_down}?mode=ro", uri=True)
            try:
              post_schema = _inspect_sqlite_schema(conn_post)
              post_sig = _normalized_schema_signature(post_schema)
              schema_restored = post_sig == base_sig
              data_restored = True
              if seed_ud["status"] == "SEEDED" and seed_ud["snapshots"]:
                for tname, snap in seed_ud["snapshots"].items():
                  if tname not in post_schema["tables"]:
                    data_restored = False
                    break
                  post_cols = [c["name"] for c in post_schema["tables"][tname]["columns"] if c["hidden"] == 0]
                  if not all(c in post_cols for c in snap["cols"]):
                    data_restored = False
                    break
                  after_snap = _read_seeded_pk_snapshot(
                    conn_post, tname, snap["pk_cols"], snap["cols"], list(snap["rows"].keys())
                  )
                  if after_snap != snap["rows"]:
                    data_restored = False
                    break
            finally:
              conn_post.close()
            up_down = {
              "status": "PASS" if schema_restored else "WARN_SCHEMA_DRIFT",
              "schema_restored": schema_restored,
              "seed_data_restored": data_restored,
            }
            if not schema_restored:
              findings.append({
                "rule": "DOWN_SCHEMA_DRIFT",
                "severity": "error" if strict else "warning",
                "blocking": strict,
                "root": root,
                "file": pr_down[0]["path"],
                "line": 1,
                "db_code": "SCHEMA_DRIFT",
                "scenario": "down",
                "target": root,
                "message": f"Rollback (down) succeeded but schema did not match base (schema_restored=False, seed_data_restored={data_restored}).",
                "fix": "Ensure down migration reverses all DDL changes introduced by the up migration.",
              })
      finally:
        if work_down.exists():
          work_down.unlink()

    has_blocking = any(f.get("blocking") for f in findings)
    if has_blocking:
      verdict = "FAIL_PR_SQL"
    elif not clean_seed_ok and base_schema["tables"]:
      verdict = "PARTIAL"
    elif skipped_checks:
      verdict = "PARTIAL"
    else:
      verdict = "PASS"

    first_err = next((f for f in findings if f.get("blocking")), None)
    return ({
      "root": root,
      "engine": "sqlite",
      "verdict": verdict,
      "base_applied": base_applied,
      "base_expected": len(base_up),
      "pr_applied": pr_applied_count,
      "pr_expected": len(pr_up),
      "first_failed_file": first_err["file"] if first_err else "",
      "line": first_err["line"] if first_err else 0,
      "db_code": first_err["db_code"] if first_err else "",
      "scenarios": scenarios,
      "up_down": up_down,
      "skipped_checks": skipped_checks,
    }, findings)
  finally:
    shutil.rmtree(chain_dir, ignore_errors=True)


def _pg_conn_params() -> dict[str, str]:
  return {
    "bin": os.environ.get("SMR_PSQL_BIN", "psql"),
    "host": os.environ.get("PGHOST", "127.0.0.1"),
    "port": os.environ.get("PGPORT", "5432"),
    "user": os.environ.get("PGUSER", "postgres"),
  }


def _without_row_values(sqlstate: str, message: str) -> str:
  """Checks results can be public, and PostgreSQL quotes the offending value in some errors."""
  if sqlstate == "P0001":
    return "the database raised its own exception (text withheld, it may contain row values)"
  if sqlstate.startswith("22"):
    return re.sub(r'"[^"]*"', '"[value]"', message)
  return message


def _run_psql(
  *,  # noqa: D400
  dbname: str,
  sql_text: str | None = None,
  sql_command: str | None = None,
  tuples_only: bool = False,
  line_offset: int = 0,
  log_dir: Path,
  case_name: str,
  phase_name: str,
  rel_path: str,
  start_ts: float,
  timeout_sec: float = DEFAULT_SQL_TIMEOUT_SEC,
) -> dict[str, Any]:
  """Invoke psql with -X, ON_ERROR_STOP=1 and VERBOSITY=verbose; -1 only for files that cannot run without it."""
  cfg = _pg_conn_params()
  sql_file: Path | None = None
  raw_log = log_dir / f"pg_{case_name}_{phase_name}_{time.time_ns()}.log"
  cmd = [
    cfg["bin"], "-X",
    "-h", cfg["host"],
    "-p", cfg["port"],
    "-U", cfg["user"],
    "-d", dbname,
    "-v", "ON_ERROR_STOP=1",
    "-v", "VERBOSITY=verbose",
  ]
  if tuples_only:
    cmd.extend(["-t", "-A"])
  if sql_text is not None:
    sql_file = log_dir / f"pg_sql_{case_name}_{phase_name}_{time.time_ns()}.sql"
    sql_file.write_text(sql_text.lstrip("\ufeff"), encoding="utf-8")
    if NEEDS_TRANSACTION_RE.search(sql_text) and not OWN_TRANSACTION_RE.search(sql_text):
      cmd.append("-1")
    cmd.extend(["-f", str(sql_file)])
  elif sql_command is not None:
    cmd.extend(["-c", sql_command])

  _emit_phase(
    "BEGIN",
    engine="postgres",
    case=case_name,
    phase=phase_name,
    file=_sanitize_path_display(rel_path, 120),
    elapsed_ms=int((time.monotonic() - start_ts) * 1000),
  )
  try:
    proc = subprocess.run(
      cmd,
      capture_output=True,
      timeout=max(1.0, timeout_sec),
    )
    stdout_txt = proc.stdout.decode("utf-8", errors="replace")
    stderr_txt = proc.stderr.decode("utf-8", errors="replace")
    raw_log.write_text(f"STDOUT:\n{stdout_txt}\nSTDERR:\n{stderr_txt}\n", encoding="utf-8")

    # Parse table_rewrite notices emitted by native PG 18 event trigger.
    rewrites: list[dict[str, Any]] = []
    for m_rw in PG_REWRITE_NOTICE_RE.finditer(stderr_txt + "\n" + stdout_txt):
      rewrites.append({
        "oid": m_rw.group(1),
        "table": m_rw.group(2),
        "reason": int(m_rw.group(3)),
      })

    err_line = 0
    sqlstate = ""
    err_msg = ""
    m_line = PG_ERR_LINE_RE.search(stderr_txt)
    if m_line:
      err_line = int(m_line.group(1)) + line_offset
      sqlstate = m_line.group(2) or ""
      err_msg = _without_row_values(sqlstate, _sanitize_text(m_line.group(3)))
    else:
      m_gen = PG_ERR_GENERIC_RE.search(stderr_txt)
      if m_gen:
        sqlstate = m_gen.group(1) or ""
        err_msg = _without_row_values(sqlstate, _sanitize_text(m_gen.group(2)))
      elif proc.returncode != 0:
        for ln in stderr_txt.splitlines():
          if ln.strip():
            err_msg = _sanitize_text(ln)
            break

    service_error = proc.returncode == 2
    if proc.returncode == 0:
      db_code = "OK"
    elif service_error:
      db_code = "PG_CONN_ERROR"
    else:
      db_code = sqlstate or "PG_SQL_ERROR"

    _emit_phase(
      "END",
      rc=proc.returncode,
      db_code=db_code,
      line=err_line,
      reason=(err_msg[:120] if err_msg else "ok"),
    )
    return {
      "ok": proc.returncode == 0,
      "rc": proc.returncode,
      "service_error": service_error,
      "line": err_line,
      "db_code": db_code,
      "error": err_msg,
      "stdout": stdout_txt,
      "rewrites": rewrites,
      "raw_log": str(raw_log),
    }
  except subprocess.TimeoutExpired:
    _emit_phase("END", rc=124, db_code="TIMEOUT", line=0, reason="sql_timeout")
    return {
      "ok": False,
      "rc": 124,
      "service_error": False,
      "line": 0,
      "db_code": "TIMEOUT",
      "error": "PostgreSQL execution timed out",
      "stdout": "",
      "rewrites": [],
      "raw_log": str(raw_log),
    }
  except FileNotFoundError:
    _emit_phase("END", rc=127, db_code="PG_BIN_MISSING", line=0, reason="psql_not_found")
    return {
      "ok": False,
      "rc": 127,
      "service_error": True,
      "line": 0,
      "db_code": "PG_BIN_MISSING",
      "error": "psql client executable not found",
      "stdout": "",
      "rewrites": [],
      "raw_log": str(raw_log),
    }
  finally:
    if sql_file and sql_file.exists():
      sql_file.unlink()


PG_SCHEMA_QUERY_SQL = r"""/* SMR_PG_SCHEMA_QUERY */
WITH user_tables AS (
  SELECT c.oid, n.nspname AS schema_name, c.relname AS table_name, c.relfilenode
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p')
    AND n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND n.nspname NOT LIKE 'pg_toast%'
    AND n.nspname NOT LIKE 'pg_temp%'
),
col_rows AS (
  SELECT
    t.oid,
    t.schema_name,
    t.table_name,
    a.attnum,
    a.attname AS col_name,
    format_type(a.atttypid, a.atttypmod) AS col_type,
    CASE WHEN ty.typtype = 'd' THEN format_type(ty.typbasetype, ty.typtypmod) END AS base_type,
    (SELECT json_agg(e.enumlabel ORDER BY e.enumsortorder) FROM pg_enum e WHERE e.enumtypid = a.atttypid) AS enum_labels,
    a.attidentity <> '' AS is_identity,
    a.attnotnull AS notnull,
    pg_get_expr(ad.adbin, ad.adrelid) AS dflt,
    CASE WHEN a.attgenerated <> '' THEN 1 ELSE 0 END AS hidden,
    COALESCE((
      SELECT array_position(con.conkey, a.attnum)
      FROM pg_constraint con
      WHERE con.conrelid = t.oid AND con.contype = 'p'
      LIMIT 1
    ), 0) AS pk,
    EXISTS (
      SELECT 1 FROM pg_index ix
      WHERE ix.indrelid = t.oid AND ix.indisunique AND ix.indnatts = 1 AND ix.indkey[0] = a.attnum
    ) AS is_unique
  FROM user_tables t
  JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
  JOIN pg_type ty ON ty.oid = a.atttypid
  LEFT JOIN pg_attrdef ad ON ad.adrelid = t.oid AND ad.adnum = a.attnum
),
fk_rows AS (
  SELECT
    t.oid,
    con.oid AS con_oid,
    rn.nspname || '.' || rc.relname AS ref_table,
    (SELECT json_agg(fa.attname ORDER BY ord) FROM unnest(con.conkey) WITH ORDINALITY AS u(attnum, ord)
     JOIN pg_attribute fa ON fa.attrelid = con.conrelid AND fa.attnum = u.attnum) AS from_cols,
    (SELECT json_agg(ta.attname ORDER BY ord) FROM unnest(con.confkey) WITH ORDINALITY AS u(attnum, ord)
     JOIN pg_attribute ta ON ta.attrelid = con.confrelid AND ta.attnum = u.attnum) AS to_cols
  FROM user_tables t
  JOIN pg_constraint con ON con.conrelid = t.oid AND con.contype = 'f'
  JOIN pg_class rc ON rc.oid = con.confrelid
  JOIN pg_namespace rn ON rn.oid = rc.relnamespace
)
SELECT json_build_object(
  'tables', COALESCE((
    SELECT json_object_agg(
      t.schema_name || '.' || t.table_name,
      json_build_object(
        'schema', t.schema_name,
        'table', t.table_name,
        'columns', COALESCE((
          SELECT json_agg(json_build_object(
            'name', c.col_name, 'type', c.col_type, 'notnull', c.notnull,
            'default', c.dflt, 'pk', c.pk, 'hidden', c.hidden, 'is_unique', c.is_unique,
            'base_type', c.base_type, 'enum_labels', c.enum_labels, 'is_identity', c.is_identity
          ) ORDER BY c.attnum)
          FROM col_rows c WHERE c.oid = t.oid
        ), '[]'::json),
        'fks', COALESCE((
          SELECT json_agg(json_build_object(
            'ref_table', f.ref_table, 'from_cols', f.from_cols, 'to_cols', f.to_cols
          ) ORDER BY f.con_oid)
          FROM fk_rows f WHERE f.oid = t.oid
        ), '[]'::json),
        'checks', COALESCE((
          SELECT json_agg(pg_get_constraintdef(con.oid)) FROM pg_constraint con
          WHERE con.conrelid = t.oid AND con.contype = 'c'
        ), '[]'::json),
        'unique_cols', COALESCE((
          SELECT json_agg(c.col_name ORDER BY c.attnum)
          FROM col_rows c WHERE c.oid = t.oid AND (c.is_unique OR c.pk > 0)
        ), '[]'::json)
      )
    )
    FROM user_tables t
  ), '{}'::json),
  'columns', COALESCE((
    SELECT json_agg(json_build_array(c.schema_name, c.table_name, c.col_name) ORDER BY c.schema_name, c.table_name, c.attnum)
    FROM col_rows c WHERE c.hidden = 0
  ), '[]'::json),
  'relfilenodes', COALESCE((
    SELECT json_object_agg(t.oid::text, json_build_array(t.schema_name, t.table_name, t.relfilenode))
    FROM user_tables t
  ), '{}'::json),
  'triggers', COALESCE((
    SELECT json_agg(tg.tgname ORDER BY tg.tgname)
    FROM pg_trigger tg JOIN user_tables t ON t.oid = tg.tgrelid
    WHERE NOT tg.tgisinternal
  ), '[]'::json),
  'indexes', COALESCE((
    SELECT json_agg(ic.relname ORDER BY ic.relname)
    FROM pg_index ix JOIN user_tables t ON t.oid = ix.indrelid JOIN pg_class ic ON ic.oid = ix.indexrelid
  ), '[]'::json)
);
"""


PG_EVENT_TRIGGER_SQL = """
CREATE OR REPLACE FUNCTION _smr_on_table_rewrite()
RETURNS event_trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE NOTICE 'SMR_TABLE_REWRITE oid=% table=% reason=%',
    pg_event_trigger_table_rewrite_oid(),
    pg_event_trigger_table_rewrite_oid()::regclass,
    pg_event_trigger_table_rewrite_reason();
END;
$$;
DROP EVENT TRIGGER IF EXISTS _smr_table_rewrite;
CREATE EVENT TRIGGER _smr_table_rewrite
  ON table_rewrite
  EXECUTE FUNCTION _smr_on_table_rewrite();
"""


PG_CHECK_ANY_RE = re.compile(r'"?(\w+)"?\)?(?:::[\w ]+)?\)?\s*=\s*ANY\s*\(+ARRAY\[(.*?)\]', re.IGNORECASE | re.DOTALL)
PG_FIXED_LITERALS = (
  (r"^interval", "'{n} days'"),
  (r"range$", "'empty'"),
  (r"^bool", "{b}"),
  (r"^uuid", "'00000000-0000-4000-8000-{n:012d}'"),
  (r"^jsonb?", "'{{\"smr\":{n}}}'"),
  (r"^bytea", "'\\x736d72{n:02x}'"),
  (r"^(?:inet|cidr)", "'192.0.2.{n}'"),
  (r"^macaddr", "'08:00:2b:01:02:{n:02x}'"),
  (r"^timestamp", "'2026-01-0{n} 00:00:0{n}+00'"),
  (r"^date", "'2026-01-0{n}'"),
  (r"^time", "'00:00:0{n}'"),
)
PG_GEOMETRY = {
  "point": "'(1,{n})'", "lseg": "'[(0,0),(1,{n})]'", "box": "'(1,{n}),(0,0)'", "path": "'[(0,0),(1,{n})]'",
  "polygon": "'((0,0),(1,{n}),(1,0))'", "circle": "'<(0,0),{n}>'", "line": "'{{1,-1,{n}}}'",
}


def _pg_quote_literal(text: str) -> str:
  return "'" + text.replace("'", "''") + "'"


def _pg_sql_literal(col: dict[str, Any], row_idx: int, allowed: list[str], *, duplicate: bool = False) -> str:
  ctype = (col.get("base_type") or col.get("type") or "").lower()
  cname = (col.get("name") or "").lower()
  n = 1 if duplicate else (row_idx + 1)
  if ctype.endswith("[]"):
    return "'{}'"
  choices = allowed or col.get("enum_labels") or []
  if choices:
    return _pg_quote_literal(choices[(n - 1) % len(choices)])
  if ctype in PG_GEOMETRY:
    return PG_GEOMETRY[ctype].format(n=n)
  for pattern, template in PG_FIXED_LITERALS:
    if re.search(pattern, ctype):
      return template.format(n=n, b="TRUE" if n % 2 else "FALSE")
  if re.match(r"(?:numeric|decimal)\(", ctype):
    # A declared precision may leave no room for a large number.
    return str(n)
  if re.match(r"(?:smallint|integer|bigint|numeric|decimal|real|double precision|money|oid)\b", ctype):
    return str(1000 + n)
  safe_name = re.sub(r"[^a-z0-9_]", "_", cname)[:24] or "col"
  text = f"smr{n}@example.invalid" if "email" in cname else f"smr_{safe_name}_{n}"
  sized = re.search(r"\((\d+)\)$", ctype)
  if sized and len(text) > int(sized.group(1)):
    # Keep the row number, so short unique columns still differ.
    text = f"{n}{text}"[: int(sized.group(1))]
  return _pg_quote_literal(text)


def _pg_allowed_values(checks: list[str]) -> dict[str, list[str]]:
  allowed: dict[str, list[str]] = {}
  for definition in checks:
    for m in PG_CHECK_ANY_RE.finditer(definition):
      values = [v.replace("''", "'") for v in re.findall(r"'((?:[^']|'')*)'", m.group(2))]
      if values:
        allowed[m.group(1)] = values
  return allowed


def _pg_build_seed_sql(base_schema: dict[str, Any], mode: str) -> str:
  """Generate single-round-trip FK-ordered PostgreSQL seeding + readback verification SQL."""
  tables = base_schema.get("tables") or {}
  ordered, cyclic, null_cols = _plan_seed_order(tables)
  lines: list[str] = [
    f"/* SMR_PG_SEED_INSERT {mode} */",
    "CREATE TEMP TABLE _smr_seed_report (tbl text, status text, reason text, inserted int);",
  ]
  for ct in sorted(cyclic):
    lines.append(f"INSERT INTO _smr_seed_report VALUES ({_pg_quote_literal(ct)}, 'SKIP_SEED', 'FK_CYCLE', 0);")

  def table_sql(info: dict[str, Any]) -> str:
    return f"{_quote_ident(info['schema'])}.{_quote_ident(info['table'])}"

  target_rows = 3 if mode == "dirty" else 2
  for tkey in ordered:
    info = tables[tkey]
    fq = table_sql(info)
    key_sql = _pg_quote_literal(tkey)
    visible_cols = [c for c in info["columns"] if not c.get("hidden")]
    if not visible_cols:
      lines.append(f"INSERT INTO _smr_seed_report VALUES ({key_sql}, 'SKIP_SEED', 'GENERATED_COLUMN', 0);")
      continue
    unique_set = set(info.get("unique_cols") or []) | {c["name"] for c in visible_cols if c.get("pk", 0) > 0}
    fk_from_cols = {fc for fk in info["fks"] for fc in fk["from_cols"]}
    dup_targets = [c["name"] for c in visible_cols if c["name"] not in unique_set and c["name"] not in fk_from_cols]
    nullable_targets = [c["name"] for c in visible_cols if c["name"] in dup_targets and not c.get("notnull")]
    if mode == "dirty" and not dup_targets:
      lines.append(f"INSERT INTO _smr_seed_report VALUES ({key_sql}, 'NOT_APPLICABLE', 'NO_DIRTY_TARGETS', 0);")
      continue

    parents: dict[str, tuple[str, str]] = {}
    for fk in info["fks"]:
      if fk["ref_table"] != tkey and fk["ref_table"] in tables:
        for fc, tc in zip(fk["from_cols"], fk["to_cols"]):
          parents[fc] = (table_sql(tables[fk["ref_table"]]), _quote_ident(tc))
    allowed = _pg_allowed_values(info.get("checks") or [])

    def value(c: dict[str, Any], r_idx: int) -> str:
      name = c["name"]
      if name in null_cols[tkey]:
        return "NULL"
      if name in parents:
        # A different parent per row keeps one-to-one references unique.
        parent, col = parents[name]
        pick = f"SELECT {col} FROM {parent} ORDER BY ctid"
        return f"COALESCE(({pick} OFFSET {r_idx} LIMIT 1), ({pick} LIMIT 1))"
      if mode == "dirty" and r_idx == 0 and name in nullable_targets:
        return "NULL"
      duplicate = mode == "dirty" and r_idx > 0 and name in dup_targets
      return _pg_sql_literal(c, r_idx, allowed.get(name, []), duplicate=duplicate)

    def insert_rows(cols: list[dict[str, Any]]) -> str:
      if not cols:
        return " ".join([f"INSERT INTO {fq} DEFAULT VALUES;"] * target_rows)
      names = ", ".join(_quote_ident(c["name"]) for c in cols)
      return " ".join(
        f"INSERT INTO {fq} ({names}) OVERRIDING SYSTEM VALUE VALUES ({', '.join(value(c, i) for c in cols)});"
        for i in range(target_rows)
      )

    required_cols = [
      c for c in visible_cols if c.get("notnull") and c.get("default") is None and not c.get("is_identity")
    ]
    dirty_check_sql = ""
    if mode == "dirty":
      checks = [f"EXISTS (SELECT 1 FROM {fq} WHERE {_quote_ident(nc)} IS NULL)" for nc in nullable_targets[:4]] + [
        f"EXISTS (SELECT 1 FROM {fq} WHERE {q} IS NOT NULL GROUP BY {q} HAVING COUNT(*) > 1)"
        for q in map(_quote_ident, dup_targets[:4])
      ]
      dirty_check_sql = f"IF NOT ({' OR '.join(checks)}) THEN RAISE EXCEPTION 'SMR_DIRTY_READBACK_UNMET'; END IF; "

    # Rows that a base migration inserted are existing rows too.
    on_failure = (
      f"INSERT INTO _smr_seed_report VALUES ({key_sql}, 'SKIP_SEED', "
      "CASE WHEN SQLSTATE <> 'P0001' THEN SQLSTATE WHEN SQLERRM LIKE 'SMR|_%' ESCAPE '|' THEN SQLERRM ELSE 'TRIGGER_EXCEPTION' END, 0); "
    )
    if mode == "clean":
      on_failure = (
        f"IF b_cnt > 0 THEN INSERT INTO _smr_seed_report VALUES ({key_sql}, 'SEEDED', 'EXISTING_ROWS', 0); "
        f"ELSE {on_failure}END IF; "
      )
    lines.append(
      "DO $smr$ DECLARE b_cnt bigint; a_cnt bigint; BEGIN "
      f"SELECT count(*) INTO b_cnt FROM {fq}; "
      # A rule may reject made-up values, so try again with only the mandatory columns and the table's own defaults.
      f"BEGIN {insert_rows(visible_cols)} EXCEPTION WHEN OTHERS THEN {insert_rows(required_cols)} END; "
      f"SELECT count(*) INTO a_cnt FROM {fq}; "
      f"IF (a_cnt - b_cnt) < {target_rows} THEN RAISE EXCEPTION 'SMR_TRIGGER_ROW_MISMATCH'; END IF; "
      f"{dirty_check_sql}"
      f"INSERT INTO _smr_seed_report VALUES ({key_sql}, 'SEEDED', 'OK', (a_cnt - b_cnt)::int); "
      f"EXCEPTION WHEN OTHERS THEN {on_failure}"
      "END $smr$;"
    )

  lines.append(
    "SELECT json_build_object("
    "'status', CASE "
    "WHEN EXISTS (SELECT 1 FROM _smr_seed_report WHERE status = 'SEEDED') THEN 'SEEDED' "
    "WHEN NOT EXISTS (SELECT 1 FROM _smr_seed_report WHERE status <> 'NOT_APPLICABLE') THEN 'NOT_APPLICABLE' "
    "ELSE 'SKIP_SEED' END, "
    "'tested', (SELECT count(*) FROM _smr_seed_report WHERE status = 'SEEDED'), "
    f"'planned', {len(tables)}, "
    "'skipped_tables', COALESCE((SELECT json_object_agg(tbl, reason) FROM _smr_seed_report WHERE status <> 'SEEDED'), '{}'::json), "
    "'rows', COALESCE((SELECT json_object_agg(tbl, inserted) FROM _smr_seed_report WHERE status = 'SEEDED'), '{}'::json)"
    ");"
  )
  return "\n".join(lines) + "\n"


def _pg_normalized_schema_sig(schema: dict[str, Any]) -> dict[str, Any]:
  tbl_sig = {}
  for tkey, info in sorted((schema.get("tables") or {}).items()):
    tbl_sig[tkey] = [
      (c.get("name"), c.get("type"), bool(c.get("notnull")), int(c.get("pk") or 0), int(c.get("hidden") or 0))
      for c in info.get("columns", [])
    ]
  return {
    "tables": tbl_sig,
    "triggers": sorted(schema.get("triggers") or []),
    "indexes": sorted(schema.get("indexes") or []),
  }


def _rehearse_postgres_chain(
  chain: dict[str, Any],
  chain_idx: int,
  loader: Callable[[str, str], str | None],
  base_files: list[str],
  work_dir: Path,
  log_dir: Path,
  start_ts: float,
  strict: bool,
  deadline_epoch: float | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  root = chain["root"]
  findings: list[dict[str, Any]] = []
  skipped_checks: list[str] = []

  findings.extend(_collision_findings(chain, strict))
  if findings:
    skipped_checks.append("VERSION_COLLISION")

  base_up = chain["base_up"]
  pr_up = chain["pr_up"]
  pr_down = chain["pr_down"]

  if not pr_up:
    verdict = "PASS" if not findings else "FAIL_PR_SQL" if strict else "SKIP_BASE_SQL"
    return ({
      "root": root,
      "engine": "postgres",
      "verdict": verdict,
      "base_applied": 0,
      "base_expected": len(base_up),
      "pr_applied": 0,
      "pr_expected": 0,
      "first_failed_file": findings[0]["file"] if findings else "",
      "line": findings[0]["line"] if findings else 0,
      "db_code": findings[0]["db_code"] if findings else "",
      "scenarios": {},
      "up_down": {"status": "NOT_APPLICABLE"},
      "skipped_checks": skipped_checks,
    }, findings)

  # Deadline & disk pre-checks.
  rem_budget = _remaining_budget_sec(deadline_epoch)
  if rem_budget is not None and rem_budget <= 0:
    return ({
      "root": root,
      "engine": "postgres",
      "verdict": "FAIL_PR_SQL" if findings else "SKIP_BASE_SQL",
      "base_applied": 0,
      "base_expected": len(base_up),
      "pr_applied": 0,
      "pr_expected": len(pr_up),
      "first_failed_file": findings[0]["file"] if findings else "",
      "line": findings[0]["line"] if findings else 0,
      "db_code": findings[0]["db_code"] if findings else "DEADLINE_CUTOFF",
      "scenarios": {},
      "up_down": {"status": "NOT_APPLICABLE"},
      "skipped_checks": ["DEADLINE_CUTOFF"],
    }, findings)

  if _is_disk_low(work_dir):
    return ({
      "root": root,
      "engine": "postgres",
      "verdict": "FAIL_PR_SQL" if findings else "SKIP_BASE_SQL",
      "base_applied": 0,
      "base_expected": len(base_up),
      "pr_applied": 0,
      "pr_expected": len(pr_up),
      "first_failed_file": findings[0]["file"] if findings else "",
      "line": findings[0]["line"] if findings else 0,
      "db_code": findings[0]["db_code"] if findings else "DISK_LOW",
      "scenarios": {},
      "up_down": {"status": "NOT_APPLICABLE"},
      "skipped_checks": ["DISK_LOW"],
    }, findings)

  def service_err_result(err_msg: str, db_code: str, base_applied_n: int = 0) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    findings.append({
      "rule": "ERROR_SERVICE",
      "severity": "error",
      "blocking": True,
      "root": root,
      "file": "",
      "line": 0,
      "db_code": db_code,
      "scenario": "service",
      "target": "migration-postgres",
      "message": f"PostgreSQL service connection failed ({err_msg}).",
      "fix": "Check migration-postgres service startup logs in /var/tmp/smr-postgres-service.log.",
    })
    return ({
      "root": root,
      "engine": "postgres",
      "verdict": "ERROR_SERVICE",
      "base_applied": base_applied_n,
      "base_expected": len(base_up),
      "pr_applied": 0,
      "pr_expected": len(pr_up),
      "first_failed_file": "",
      "line": 0,
      "db_code": db_code,
      "scenarios": {},
      "up_down": {"status": "NOT_APPLICABLE"},
      "skipped_checks": skipped_checks,
    }, findings)

  # 1. Probe PostgreSQL 18 connectivity via maintenance DB `postgres`.
  probe = _run_psql(
    dbname="postgres", sql_command="SELECT 1;", tuples_only=True,
    log_dir=log_dir, case_name="probe", phase_name="service_probe", rel_path=root,
    start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
  )
  if not probe["ok"]:
    return service_err_result(probe["error"], probe["db_code"])

  tag = f"{os.getpid()}_{chain_idx}_{int(time.time()) % 10000}"
  base_db = f"smr_base_{tag}"
  created_dbs: list[str] = []

  def drop_db(dbname: str) -> None:
    _run_psql(
      dbname="postgres",
      sql_command=(
        f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{dbname}' AND pid <> pg_backend_pid();"
      ),
      tuples_only=True, log_dir=log_dir, case_name="cleanup", phase_name="terminate",
      rel_path=dbname, start_ts=start_ts, timeout_sec=10.0,
    )
    _run_psql(
      dbname="postgres",
      sql_command=f'DROP DATABASE IF EXISTS "{dbname}";',
      tuples_only=True, log_dir=log_dir, case_name="cleanup", phase_name="drop_db",
      rel_path=dbname, start_ts=start_ts, timeout_sec=10.0,
    )

  def clone_from_base(work_db: str) -> dict[str, Any]:
    # Close all connections to base_db before CREATE DATABASE ... TEMPLATE via maintenance DB `postgres`.
    term = _run_psql(
      dbname="postgres",
      sql_command=(
        f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{base_db}' AND pid <> pg_backend_pid();"
      ),
      tuples_only=True, log_dir=log_dir, case_name=work_db, phase_name="terminate_base",
      rel_path=base_db, start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
    )
    if not term["ok"]:
      return term
    res = _run_psql(
      dbname="postgres",
      sql_command=f'CREATE DATABASE "{work_db}" TEMPLATE "{base_db}";',
      tuples_only=True, log_dir=log_dir, case_name=work_db, phase_name="clone_db",
      rel_path=work_db, start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
    )
    if res["ok"]:
      created_dbs.append(work_db)
    return res

  def query_schema(dbname: str, case_name: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    res = _run_psql(
      dbname=dbname, sql_command=PG_SCHEMA_QUERY_SQL, tuples_only=True,
      log_dir=log_dir, case_name=case_name, phase_name="schema_query",
      rel_path=root, start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
    )
    if not res["ok"]:
      return None, res
    raw_lines = [ln.strip() for ln in res["stdout"].splitlines() if ln.strip()]
    try:
      return json.loads(raw_lines[-1]), res
    except (IndexError, json.JSONDecodeError):
      return {"tables": {}, "columns": [], "relfilenodes": {}, "triggers": [], "indexes": []}, res

  base_applied = 0
  try:
    # 2. Create base DB and replay base migrations ONCE.
    mk_base = _run_psql(
      dbname="postgres", sql_command=f'CREATE DATABASE "{base_db}";', tuples_only=True,
      log_dir=log_dir, case_name="base", phase_name="create_base_db",
      rel_path=base_db, start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
    )
    if not mk_base["ok"]:
      return service_err_result(mk_base["error"], mk_base["db_code"])
    created_dbs.append(base_db)

    for mig in base_up:
      rem_step = _remaining_budget_sec(deadline_epoch)
      if rem_step is not None and rem_step <= 0:
        return ({
          "root": root,
          "engine": "postgres",
          "verdict": "FAIL_PR_SQL" if findings else "SKIP_BASE_SQL",
          "base_applied": base_applied,
          "base_expected": len(base_up),
          "pr_applied": 0,
          "pr_expected": len(pr_up),
          "first_failed_file": findings[0]["file"] if findings else mig["path"],
          "line": findings[0]["line"] if findings else 0,
          "db_code": findings[0]["db_code"] if findings else "DEADLINE_CUTOFF",
          "scenarios": {},
          "up_down": {"status": "NOT_APPLICABLE"},
          "skipped_checks": ["DEADLINE_CUTOFF"],
        }, findings)
      raw_sql = loader("base", mig["path"]) or ""
      sliced_sql, offset = slice_migration_section(raw_sql, "up")
      if sliced_sql is None:
        base_applied += 1
        continue
      res = _run_psql(
        dbname=base_db, sql_text=sliced_sql, line_offset=offset, log_dir=log_dir,
        case_name="base", phase_name="base_replay", rel_path=mig["path"],
        start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
      )
      if res["service_error"]:
        return service_err_result(res["error"], res["db_code"], base_applied)
      if not res["ok"]:
        findings.append({
          "rule": "SKIP_BASE_SQL",
          "severity": "notice",
          "blocking": False,
          "root": root,
          "file": mig["path"],
          "line": res["line"] or 1,
          "db_code": res["db_code"],
          "scenario": "base",
          "target": root,
          "message": f"Base migration replay failed ({res['error']}); PR migrations in {root} were NOT verified (0 replayed).",
          "fix": "Ensure base migrations apply cleanly on PostgreSQL 18 without missing extensions.",
        })
        return ({
          "root": root,
          "engine": "postgres",
          "verdict": "FAIL_PR_SQL" if any(f.get("blocking") for f in findings) else "SKIP_BASE_SQL",
          "base_applied": base_applied,
          "base_expected": len(base_up),
          "pr_applied": 0,
          "pr_expected": len(pr_up),
          "first_failed_file": mig["path"],
          "line": res["line"],
          "db_code": res["db_code"],
          "scenarios": {},
          "up_down": {"status": "NOT_APPLICABLE"},
          "skipped_checks": ["BASE_REPLAY_FAILED"],
        }, findings)
      base_applied += 1

    base_schema, bs_res = query_schema(base_db, "base")
    if base_schema is None:
      return service_err_result(bs_res["error"], bs_res["db_code"], base_applied)

    pr_up_prepared: list[tuple[dict[str, Any], str, int]] = []
    for mig in pr_up:
      raw_sql = loader("head", mig["path"]) or ""
      sliced_sql, offset = slice_migration_section(raw_sql, "up")
      if sliced_sql is not None:
        pr_up_prepared.append((mig, sliced_sql, offset))

    scenarios: dict[str, dict[str, Any]] = {}
    pr_applied_count = 0
    rewrite_reported: set[str] = set()
    rolling_deploy_done = False

    def run_pg_pr_sequence(work_db: str, scenario_name: str, install_rewrite_hook: bool = False) -> tuple[bool, int, dict[str, Any] | None, dict[str, Any] | None, list[dict[str, Any]]]:
      if install_rewrite_hook:
        et = _run_psql(
          dbname=work_db, sql_command=PG_EVENT_TRIGGER_SQL, tuples_only=True,
          log_dir=log_dir, case_name=scenario_name, phase_name="install_rewrite_trigger",
          rel_path=root, start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
        )
        if not et["ok"]:
          skipped_checks.append("table_rewrite_event_trigger")
      applied = 0
      captured_rewrites: list[dict[str, Any]] = []
      for mig, sql_body, offset in pr_up_prepared:
        res = _run_psql(
          dbname=work_db, sql_text=sql_body, line_offset=offset, log_dir=log_dir,
          case_name=scenario_name, phase_name="pr_up", rel_path=mig["path"],
          start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
        )
        for rw in res["rewrites"]:
          captured_rewrites.append({**rw, "file": mig["path"]})
        if not res["ok"]:
          return False, applied, mig, res, captured_rewrites
        applied += 1
      return True, applied, None, None, captured_rewrites

    def emit_rewrite_warnings(post_schema: dict[str, Any], captured_rewrites: list[dict[str, Any]]) -> None:
      reason_map = {1: "persistence changed", 2: "column default changed", 4: "column data type changed", 8: "access method changed"}
      # 1. Native PG 18 table_rewrite event trigger hits.
      for rw in captured_rewrites:
        t_lbl = rw["table"]
        if t_lbl in rewrite_reported:
          continue
        rewrite_reported.add(t_lbl)
        r_code = rw["reason"]
        r_desc = ", ".join(desc for bit, desc in reason_map.items() if r_code & bit) or f"code={r_code}"
        findings.append({
          "rule": "PG_TABLE_REWRITE",
          "severity": "error" if strict else "warning",
          "blocking": strict,
          "root": root,
          "file": rw["file"],
          "line": 1,
          "db_code": f"TABLE_REWRITE_{r_code}",
          "scenario": "table_rewrite",
          "target": t_lbl,
          "message": f"PostgreSQL ALTER TABLE triggered table_rewrite on {t_lbl} ({r_desc}); storage file rewritten (does not estimate production table size or lock wait).",
          "fix": "Consider expand-contract (add new column, backfill in batches, swap) to avoid ACCESS EXCLUSIVE table rewrite on large tables.",
        })
      # 2. Supplementary same-OID pg_class.relfilenode change check.
      base_rf = base_schema.get("relfilenodes") or {}
      post_rf = post_schema.get("relfilenodes") or {}
      for oid, b_info in sorted(base_rf.items()):
        p_info = post_rf.get(oid)
        if not p_info or p_info[2] == b_info[2]:
          continue
        t_lbl = f"{p_info[0]}.{p_info[1]}"
        if t_lbl in rewrite_reported:
          continue
        rewrite_reported.add(t_lbl)
        findings.append({
          "rule": "PG_TABLE_REWRITE",
          "severity": "error" if strict else "warning",
          "blocking": strict,
          "root": root,
          "file": pr_up[-1]["path"],
          "line": 1,
          "db_code": "RELFILENODE_CHANGED",
          "scenario": "table_rewrite",
          "target": t_lbl,
          "message": f"PostgreSQL storage file relfilenode changed for {t_lbl} ({b_info[2]} -> {p_info[2]}); storage file rewritten (does not estimate production table size or lock wait).",
          "fix": "Verify whether the DDL rewrites a large production table under an ACCESS EXCLUSIVE lock.",
        })

    # 3. Scenario: empty (+ table_rewrite trigger & rolling-deploy check).
    work_empty = f"smr_work_{tag}_empty"
    cl_e = clone_from_base(work_empty)
    if not cl_e["ok"]:
      return service_err_result(cl_e["error"], cl_e["db_code"], base_applied)
    try:
      ok_e, app_e, fail_mig_e, fail_res_e, rw_e = run_pg_pr_sequence(work_empty, "empty", install_rewrite_hook=True)
      if not ok_e and fail_res_e and fail_res_e["service_error"]:
        return service_err_result(fail_res_e["error"], fail_res_e["db_code"], base_applied)
      if ok_e:
        scenarios["empty"] = {"status": "PASS", "applied": app_e}
        pr_applied_count = max(pr_applied_count, app_e)
        post_e, _ = query_schema(work_empty, "empty_post")
        if post_e is not None:
          emit_rewrite_warnings(post_e, rw_e)
          base_cols = {(c[0], c[1], c[2]) for c in (base_schema.get("columns") or [])}
          post_cols = {(c[0], c[1], c[2]) for c in (post_e.get("columns") or [])}
          findings.extend(_scan_rolling_deploy_refs(base_cols, post_cols, pr_up_prepared, base_files, loader, root, strict))
          rolling_deploy_done = True
      else:
        assert fail_mig_e is not None and fail_res_e is not None
        scenarios["empty"] = {"status": "FAIL", "file": fail_mig_e["path"], "line": fail_res_e["line"], "error": fail_res_e["error"]}
        if not strict and MISSING_PIECE_RE.search(fail_res_e["error"]):
          return _unreplayable_on_empty(
            "postgres", chain, fail_mig_e, fail_res_e, base_applied, findings, skipped_checks, scenarios
          )
        findings.append({
          "rule": "FAIL_PR_SQL",
          "severity": "error",
          "blocking": True,
          "root": root,
          "file": fail_mig_e["path"],
          "line": fail_res_e["line"] or 1,
          "db_code": fail_res_e["db_code"],
          "scenario": "empty",
          "target": root,
          "message": f"PostgreSQL empty scenario failed: {fail_res_e['error']}",
          "fix": _suggest_sql_fix(fail_res_e["error"], "empty"),
        })
    finally:
      drop_db(work_empty)
      if work_empty in created_dbs:
        created_dbs.remove(work_empty)

    # 4. Scenario: clean (2 distinct rows + readback).
    clean_seed_ok = False
    clean_pr_ok = False
    rem_c = _remaining_budget_sec(deadline_epoch)
    if rem_c is not None and rem_c <= 0:
      skipped_checks.append("DEADLINE_CUTOFF")
    elif not (base_schema.get("tables") or {}):
      scenarios["clean"] = {"status": "NOT_APPLICABLE", "reason": "NO_TABLES", "tested": 0, "planned": 0}
    else:
      work_clean = f"smr_work_{tag}_clean"
      cl_c = clone_from_base(work_clean)
      if not cl_c["ok"]:
        return service_err_result(cl_c["error"], cl_c["db_code"], base_applied)
      try:
        seed_sql_c = _pg_build_seed_sql(base_schema, "clean")
        s_res = _run_psql(
          dbname=work_clean, sql_text=seed_sql_c, tuples_only=True, log_dir=log_dir,
          case_name="clean", phase_name="seed", rel_path=root,
          start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
        )
        if s_res["service_error"]:
          return service_err_result(s_res["error"], s_res["db_code"], base_applied)
        try:
          seed_c = json.loads([ln.strip() for ln in s_res["stdout"].splitlines() if ln.strip()][-1])
        except (IndexError, json.JSONDecodeError):
          seed_c = {"status": "SKIP_SEED", "reason": "SEED_PARSE_ERR", "tested": 0, "planned": len(base_schema["tables"]), "skipped_tables": {}}
        findings.extend(_unseeded_target_findings(root, pr_up_prepared, seed_c.get("skipped_tables") or {}))
        if seed_c.get("status") != "SEEDED":
          scenarios["clean"] = seed_c
          if seed_c.get("status") == "SKIP_SEED":
            skipped_checks.append(f"clean:{seed_c.get('reason', 'SKIP_SEED')}")
        else:
          clean_seed_ok = True
          if seed_c.get("skipped_tables"):
            skipped_checks.append(f"clean_partial:{len(seed_c['skipped_tables'])}")
          ok_c, app_c, fail_mig_c, fail_res_c, rw_c = run_pg_pr_sequence(work_clean, "clean", install_rewrite_hook=not rolling_deploy_done)
          if not ok_c and fail_res_c and fail_res_c["service_error"]:
            return service_err_result(fail_res_c["error"], fail_res_c["db_code"], base_applied)
          if ok_c:
            clean_pr_ok = True
            pr_applied_count = max(pr_applied_count, app_c)
            scenarios["clean"] = {
              "status": "PASS",
              "reason": "OK",
              "tested": seed_c["tested"],
              "planned": seed_c["planned"],
              "skipped_tables": seed_c.get("skipped_tables") or {},
            }
            if not rolling_deploy_done:
              post_c, _ = query_schema(work_clean, "clean_post")
              if post_c is not None:
                emit_rewrite_warnings(post_c, rw_c)
          else:
            assert fail_mig_c is not None and fail_res_c is not None
            scenarios["clean"] = {"status": "FAIL", "reason": fail_res_c["db_code"], "file": fail_mig_c["path"], "line": fail_res_c["line"]}
            findings.append({
              "rule": "FAIL_PR_SQL",
              "severity": "error",
              "blocking": True,
              "root": root,
              "file": fail_mig_c["path"],
              "line": fail_res_c["line"] or 1,
              "db_code": fail_res_c["db_code"],
              "scenario": "clean",
              "target": root,
              "message": f"PostgreSQL clean (2 seeded rows) scenario failed: {fail_res_c['error']}",
              "fix": _suggest_sql_fix(fail_res_c["error"], "clean"),
            })
      finally:
        drop_db(work_clean)
        if work_clean in created_dbs:
          created_dbs.remove(work_clean)

    # 5. Scenario: dirty (NULL + duplicate rows; default ::warning unless SMR_STRICT=1).
    rem_d = _remaining_budget_sec(deadline_epoch)
    if rem_d is not None and rem_d <= 0:
      skipped_checks.append("DEADLINE_CUTOFF")
    elif (base_schema.get("tables") or {}):
      work_dirty = f"smr_work_{tag}_dirty"
      cl_d = clone_from_base(work_dirty)
      if not cl_d["ok"]:
        return service_err_result(cl_d["error"], cl_d["db_code"], base_applied)
      try:
        seed_sql_d = _pg_build_seed_sql(base_schema, "dirty")
        sd_res = _run_psql(
          dbname=work_dirty, sql_text=seed_sql_d, tuples_only=True, log_dir=log_dir,
          case_name="dirty", phase_name="seed", rel_path=root,
          start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
        )
        if sd_res["service_error"]:
          return service_err_result(sd_res["error"], sd_res["db_code"], base_applied)
        try:
          seed_d = json.loads([ln.strip() for ln in sd_res["stdout"].splitlines() if ln.strip()][-1])
        except (IndexError, json.JSONDecodeError):
          seed_d = {"status": "SKIP_SEED", "reason": "SEED_PARSE_ERR", "tested": 0, "planned": len(base_schema["tables"])}
        if seed_d.get("status") != "SEEDED":
          scenarios["dirty"] = seed_d
          if seed_d.get("status") == "SKIP_SEED":
            skipped_checks.append(f"dirty:{seed_d.get('reason', 'SKIP_SEED')}")
        else:
          ok_d, _app_d, fail_mig_d, fail_res_d, _rw_d = run_pg_pr_sequence(work_dirty, "dirty")
          if not ok_d and fail_res_d and fail_res_d["service_error"]:
            return service_err_result(fail_res_d["error"], fail_res_d["db_code"], base_applied)
          if ok_d:
            scenarios["dirty"] = {"status": "PASS", "reason": "OK", "tested": seed_d["tested"], "planned": seed_d["planned"]}
          else:
            assert fail_mig_d is not None and fail_res_d is not None
            scenarios["dirty"] = {"status": "FAIL", "reason": fail_res_d["db_code"], "file": fail_mig_d["path"], "line": fail_res_d["line"]}
            already_failed = scenarios.get("empty", {}).get("status") == "FAIL" or scenarios.get("clean", {}).get("status") == "FAIL"
            if not already_failed:
              findings.append({
                "rule": "DIRTY_SEED_FAIL",
                "severity": "error" if strict else "warning",
                "blocking": strict,
                "root": root,
                "file": fail_mig_d["path"],
                "line": fail_res_d["line"] or 1,
                "db_code": fail_res_d["db_code"],
                "scenario": "dirty",
                "target": root,
                "message": f"PostgreSQL dirty (NULL/duplicate rows) scenario failed while empty/clean passed: {fail_res_d['error']}",
                "fix": _suggest_sql_fix(fail_res_d["error"], "dirty"),
              })
      finally:
        drop_db(work_dirty)
        if work_dirty in created_dbs:
          created_dbs.remove(work_dirty)

    # 6. Scenario: up -> down verification.
    up_down: dict[str, Any] = {"status": "NOT_APPLICABLE"}
    rem_u = _remaining_budget_sec(deadline_epoch)
    if pr_down and (clean_pr_ok or scenarios.get("empty", {}).get("status") == "PASS") and (rem_u is None or rem_u > 0):
      work_down = f"smr_work_{tag}_down"
      cl_u = clone_from_base(work_down)
      if not cl_u["ok"]:
        return service_err_result(cl_u["error"], cl_u["db_code"], base_applied)
      try:
        base_sig = _pg_normalized_schema_sig(base_schema)
        if base_schema.get("tables"):
          _run_psql(
            dbname=work_down, sql_text=_pg_build_seed_sql(base_schema, "clean"), tuples_only=True,
            log_dir=log_dir, case_name="down", phase_name="seed", rel_path=root,
            start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
          )
        ok_up, _a_up, _fm_up, fr_up, _rw_u = run_pg_pr_sequence(work_down, "down_prep")
        if not ok_up and fr_up and fr_up["service_error"]:
          return service_err_result(fr_up["error"], fr_up["db_code"], base_applied)
        if ok_up:
          down_failed = False
          for dmig in pr_down:
            raw_d = loader("head", dmig["path"]) or ""
            d_sql, d_off = slice_migration_section(raw_d, "down") if dmig.get("inline_section") else (raw_d, 0)
            if d_sql is None:
              continue
            d_res = _run_psql(
              dbname=work_down, sql_text=d_sql, line_offset=d_off, log_dir=log_dir,
              case_name="down", phase_name="pr_down", rel_path=dmig["path"],
              start_ts=start_ts, timeout_sec=_sql_timeout_sec(deadline_epoch),
            )
            if d_res["service_error"]:
              return service_err_result(d_res["error"], d_res["db_code"], base_applied)
            if not d_res["ok"]:
              down_failed = True
              up_down = {"status": "FAIL", "schema_restored": False, "seed_data_restored": False, "file": dmig["path"], "line": d_res["line"]}
              findings.append({
                "rule": "DOWN_MIGRATION_FAILED",
                "severity": "error",
                "blocking": True,
                "root": root,
                "file": dmig["path"],
                "line": d_res["line"] or 1,
                "db_code": d_res["db_code"],
                "scenario": "down",
                "target": root,
                "message": f"PostgreSQL rollback (down) migration failed: {d_res['error']}",
                "fix": "Fix the paired down migration so it reverses the PR up migration cleanly.",
              })
              break
          if not down_failed:
            post_down, _ = query_schema(work_down, "down_post")
            schema_restored = post_down is not None and _pg_normalized_schema_sig(post_down) == base_sig
            # Dropping a column or table in up destroys original values even if down re-adds the column.
            pr_all_up_sql = "\n".join(s for _, s, _ in pr_up_prepared)
            destructive_up = bool(re.search(r"\bDROP\s+(?:COLUMN|TABLE)\b", pr_all_up_sql, re.IGNORECASE))
            data_restored = schema_restored and not destructive_up
            up_down = {
              "status": "PASS" if schema_restored else "WARN_SCHEMA_DRIFT",
              "schema_restored": schema_restored,
              "seed_data_restored": data_restored,
            }
            if not schema_restored:
              findings.append({
                "rule": "DOWN_SCHEMA_DRIFT",
                "severity": "error" if strict else "warning",
                "blocking": strict,
                "root": root,
                "file": pr_down[0]["path"],
                "line": 1,
                "db_code": "SCHEMA_DRIFT",
                "scenario": "down",
                "target": root,
                "message": f"PostgreSQL rollback (down) succeeded but schema did not match base (schema_restored=False, seed_data_restored={data_restored}).",
                "fix": "Ensure down migration reverses all DDL changes introduced by the up migration.",
              })
      finally:
        drop_db(work_down)
        if work_down in created_dbs:
          created_dbs.remove(work_down)

    has_blocking = any(f.get("blocking") for f in findings)
    if has_blocking:
      verdict = "FAIL_PR_SQL"
    elif (not clean_seed_ok and bool(base_schema.get("tables"))) or skipped_checks:
      verdict = "PARTIAL"
    else:
      verdict = "PASS"

    first_err = next((f for f in findings if f.get("blocking")), None)
    return ({
      "root": root,
      "engine": "postgres",
      "verdict": verdict,
      "base_applied": base_applied,
      "base_expected": len(base_up),
      "pr_applied": pr_applied_count,
      "pr_expected": len(pr_up),
      "first_failed_file": first_err["file"] if first_err else "",
      "line": first_err["line"] if first_err else 0,
      "db_code": first_err["db_code"] if first_err else "",
      "scenarios": scenarios,
      "up_down": up_down,
      "skipped_checks": skipped_checks,
    }, findings)
  finally:
    for db_left in list(reversed(created_dbs)):
      drop_db(db_left)


def format_check_output(
  *,  # noqa: D400
  engine: str,
  base_sha: str,
  head_sha: str,
  merge_sha: str,
  chain_results: list[dict[str, Any]],
  findings: list[dict[str, Any]],
  skipped_checks: list[str] | None = None,
) -> dict[str, Any]:
  """Pure bounded tail formatter & monotonic exit state machine (Spec Decision #10 & I2 P4-P6)."""
  # P4: Monotonic exit code — blocking findings or FAIL_PR_SQL/ERROR_* ALWAYS yield exit 1.
  has_blocking_finding = any(bool(f.get("blocking")) for f in findings)
  has_blocking_chain = any(
    c.get("verdict") in ("FAIL_PR_SQL", "ERROR_RUNNER", "ERROR_SERVICE") for c in chain_results
  )
  exit_code = 1 if (has_blocking_finding or has_blocking_chain) else 0

  # Aggregate VM verdict.
  verdicts_present = [c.get("verdict", "PASS") for c in chain_results]
  if "ERROR_SERVICE" in verdicts_present:
    agg_verdict = "ERROR_SERVICE"
  elif "ERROR_RUNNER" in verdicts_present:
    agg_verdict = "ERROR_RUNNER"
  elif exit_code == 1:
    agg_verdict = "FAIL_PR_SQL"
  elif not chain_results or all(v == "SKIP_NO_SQL" for v in verdicts_present):
    agg_verdict = "SKIP_NO_SQL"
  elif all(v in ("SKIP_UNSUPPORTED", "SKIP_NO_SQL") for v in verdicts_present):
    agg_verdict = "SKIP_UNSUPPORTED"
  elif all(v == "SKIP_BASE_SQL" for v in verdicts_present):
    agg_verdict = "SKIP_BASE_SQL"
  elif all(v == "PASS" for v in verdicts_present):
    agg_verdict = "PASS"
  else:
    agg_verdict = "PARTIAL"

  # Deduplicate findings by (rule, file, line, db_code), preserving earliest occurrence.
  deduped: list[dict[str, Any]] = []
  seen_keys: set[tuple[str, str, int, str]] = set()
  for f in findings:
    key = (
      str(f.get("rule", "")),
      str(f.get("file", "")),
      int(f.get("line", 0) or 0),
      str(f.get("db_code", "")),
    )
    if key not in seen_keys:
      seen_keys.add(key)
      deduped.append(f)

  # Prioritize blocking findings first while strictly keeping earliest blocking root cause at index 0.
  blocking_list = [f for f in deduped if f.get("blocking")]
  nonblocking_list = [f for f in deduped if not f.get("blocking")]
  ordered_findings = blocking_list + nonblocking_list
  unique_count = len(ordered_findings)

  annotations: list[str] = []
  for f in ordered_findings[:MAX_ANNOTATIONS]:
    sev = str(f.get("severity", "error" if f.get("blocking") else "warning")).lower()
    level = sev if sev in ("error", "warning", "notice") else ("error" if f.get("blocking") else "warning")
    raw_file = str(f.get("file", ""))
    line_num = int(f.get("line", 0) or 0)
    scen = _sanitize_text(str(f.get("scenario", "")))
    target = _sanitize_text(str(f.get("target", "")))
    msg = _sanitize_text(str(f.get("message", "")))
    fix = _sanitize_text(str(f.get("fix", "")))

    body_parts = []
    if scen:
      body_parts.append(f"[{scen}]")
    if target:
      body_parts.append(f"({target})")
    if msg:
      body_parts.append(msg)
    if fix:
      body_parts.append(f"Fix: {fix}")
    if raw_file and not _is_safe_annotation_path(raw_file):
      body_parts.insert(0, f"path={_sanitize_path_display(raw_file, 100)}")
    body = _truncate_utf8(" ".join(body_parts).strip() or "Migration check finding", MAX_MSG_BYTES)
    body = body.replace("::", ": :")

    if _is_safe_annotation_path(raw_file):
      loc = f"file={raw_file},line={line_num}" if line_num > 0 else f"file={raw_file}"
      ann = f"::{level} {loc}::{body}"
    else:
      ann = f"::{level} ::{body}"
    if len(ann.encode("utf-8")) > MAX_ANNOTATION_BYTES:
      prefix = ann.split("::", 2)[1]
      avail = MAX_ANNOTATION_BYTES - len(f"::{prefix}::".encode("utf-8"))
      ann = f"::{prefix}::{_truncate_utf8(body, max(8, avail))}"
    annotations.append(ann)

  annotations_emitted = len(annotations)
  annotations_omitted = unique_count - annotations_emitted

  # Count root buckets.
  roots_total = len(chain_results)
  roots_verified = sum(1 for c in chain_results if c.get("verdict") == "PASS")
  roots_partial = sum(1 for c in chain_results if c.get("verdict") == "PARTIAL")
  roots_unverified = sum(
    1 for c in chain_results if c.get("verdict") in ("SKIP_BASE_SQL", "SKIP_NO_SQL", "SKIP_UNSUPPORTED")
  )
  roots_failed = sum(
    1 for c in chain_results if c.get("verdict") in ("FAIL_PR_SQL", "ERROR_RUNNER", "ERROR_SERVICE")
  )
  base_applied_sum = sum(int(c.get("base_applied", 0) or 0) for c in chain_results)
  base_expected_sum = sum(int(c.get("base_expected", 0) or 0) for c in chain_results)
  pr_applied_sum = sum(int(c.get("pr_applied", 0) or 0) for c in chain_results)
  pr_expected_sum = sum(int(c.get("pr_expected", 0) or 0) for c in chain_results)

  # Determine first cause & badge.
  first_cause_obj = blocking_list[0] if blocking_list else (ordered_findings[0] if ordered_findings else None)
  first_failed_chain = next(
    (c for c in chain_results if c.get("verdict") in ("ERROR_SERVICE", "ERROR_RUNNER", "FAIL_PR_SQL", "SKIP_BASE_SQL")),
    None,
  )
  first_failed_root = _sanitize_path_display(
    str((first_cause_obj or {}).get("root") or (first_failed_chain or {}).get("root") or ""), 120
  )
  first_failed_file = _sanitize_path_display(
    str((first_cause_obj or {}).get("file") or (first_failed_chain or {}).get("first_failed_file") or ""), 160
  )
  first_line = int((first_cause_obj or {}).get("line") or (first_failed_chain or {}).get("line") or 0)
  first_db_code = _truncate_utf8(
    _sanitize_text(str((first_cause_obj or {}).get("db_code") or (first_failed_chain or {}).get("db_code") or "")),
    40,
  )
  first_cause_label = _truncate_utf8(
    _sanitize_text(str((first_cause_obj or {}).get("rule") or agg_verdict)),
    40,
  )

  if agg_verdict == "PASS":
    badge = "VERIFIED"
  elif agg_verdict == "PARTIAL":
    badge = "PARTIAL"
  elif agg_verdict in ("SKIP_BASE_SQL", "SKIP_NO_SQL", "SKIP_UNSUPPORTED"):
    badge = f"UNVERIFIED ({pr_applied_sum} PR migrations replayed)"
  else:
    badge = f"FAILED ({agg_verdict})"

  # Build severity-sorted summary within MAX_SUMMARY_BYTES (6144 B).
  open_tag = "::sandbox-summary::"
  close_tag = "::end-sandbox-summary::"
  header_lines = [
    f"### Seeded Migration Rehearsal ({_sanitize_text(engine)}) — {badge}",
    (
      f"verdict={agg_verdict} first_cause={first_cause_label} "
      f"findings_total={len(findings)} unique={unique_count} "
      f"annotations_emitted={annotations_emitted} omitted={annotations_omitted}"
    ),
  ]
  if first_cause_obj:
    fc_path = _sanitize_path_display(str(first_cause_obj.get("file", "")), 180)
    fc_fix = _truncate_utf8(_sanitize_text(str(first_cause_obj.get("fix", ""))), 180)
    header_lines.append(
      f"First cause: {first_cause_label} at {fc_path}:{first_line} — {fc_fix}"
    )
  header_lines = [_sanitize_text(ln).lstrip(":") for ln in header_lines]

  sorted_chains = sorted(
    chain_results,
    key=lambda c: (-VERDICT_RANK.get(str(c.get("verdict", "PASS")), 0), str(c.get("root", ""))),
  )

  shown_lines: list[str] = []
  roots_shown = 0
  # Reserve space for opening, headers, footer, and closing marker.
  def compose_summary(lines_mid: list[str], shown: int, omitted: int) -> str:
    footer = f"roots_total={roots_total} roots_shown={shown} roots_omitted={omitted}"
    body_lines = header_lines + lines_mid + [footer]
    return "\n".join([open_tag, *body_lines, close_tag])

  # Guarantee header alone fits within MAX_SUMMARY_BYTES.
  while len(compose_summary([], 0, roots_total).encode("utf-8")) > MAX_SUMMARY_BYTES and len(header_lines) > 1:
    header_lines.pop()
  if len(compose_summary([], 0, roots_total).encode("utf-8")) > MAX_SUMMARY_BYTES:
    header_lines[0] = _truncate_utf8(header_lines[0], 200)

  for ch in sorted_chains:
    r_name = _sanitize_path_display(str(ch.get("root", "")), 160)
    r_ver = _sanitize_text(str(ch.get("verdict", "PASS")))
    r_eng = _sanitize_text(str(ch.get("engine", engine)))
    b_a, b_e = int(ch.get("base_applied", 0) or 0), int(ch.get("base_expected", 0) or 0)
    p_a, p_e = int(ch.get("pr_applied", 0) or 0), int(ch.get("pr_expected", 0) or 0)
    ud = ch.get("up_down") or {}
    ud_note = ""
    ud_status = _sanitize_text(str(ud.get("status") or ""))
    if ud_status and ud_status != "NOT_APPLICABLE":
      ud_note = f" down={ud_status}(schema={bool(ud.get('schema_restored'))},data={bool(ud.get('seed_data_restored'))})"
    row_line = _sanitize_text(f"- {r_name} [{r_eng}] {r_ver} base={b_a}/{b_e} pr={p_a}/{p_e}{ud_note}").lstrip(":")
    cand_shown = roots_shown + 1
    cand_omitted = roots_total - cand_shown
    if len(compose_summary(shown_lines + [row_line], cand_shown, cand_omitted).encode("utf-8")) <= MAX_SUMMARY_BYTES:
      shown_lines.append(row_line)
      roots_shown = cand_shown
    else:
      break

  roots_omitted = roots_total - roots_shown
  summary_block = compose_summary(shown_lines, roots_shown, roots_omitted)

  # Single-VM aggregate terminal receipt strictly <= MAX_RECEIPT_BYTES (2048 B).
  all_skipped: list[str] = []
  seen_skipped: set[str] = set()
  raw_skipped = list(skipped_checks or [])
  for c in chain_results:
    raw_skipped.extend(c.get("skipped_checks") or [])
  for sc in raw_skipped:
    clean_sc = _truncate_utf8(_sanitize_text(str(sc)), 48)
    if clean_sc and clean_sc not in seen_skipped:
      seen_skipped.add(clean_sc)
      all_skipped.append(clean_sc)

  receipt: dict[str, Any] = {
    "verdict": _truncate_utf8(_sanitize_text(agg_verdict), 32),
    "exit": exit_code,
    "reason": _truncate_utf8(first_cause_label, 40),
    "base_sha": _truncate_utf8(_sanitize_text(base_sha), 40),
    "head_sha": _truncate_utf8(_sanitize_text(head_sha), 40),
    "merge_sha": _truncate_utf8(_sanitize_text(merge_sha), 40),
    "engine": _truncate_utf8(_sanitize_text(engine), 24),
    "roots_total": roots_total,
    "roots_verified": roots_verified,
    "roots_partial": roots_partial,
    "roots_unverified": roots_unverified,
    "roots_failed": roots_failed,
    "base_applied": base_applied_sum,
    "base_expected": base_expected_sum,
    "pr_applied": pr_applied_sum,
    "pr_expected": pr_expected_sum,
    "first_failed_root": _sanitize_path_display(first_failed_root, 120),
    "first_failed_file": _sanitize_path_display(first_failed_file, 160),
    "line": first_line,
    "db_code": _truncate_utf8(first_db_code, 40),
    "skipped_checks": all_skipped[:16],
  }

  def encode_receipt(obj: dict[str, Any]) -> str:
    return "SMR_RECEIPT " + json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

  receipt_line = encode_receipt(receipt)
  while len(receipt_line.encode("utf-8")) > MAX_RECEIPT_BYTES and receipt["skipped_checks"]:
    receipt["skipped_checks"].pop()
    receipt_line = encode_receipt(receipt)
  for lim in (64, 32, 16, 0):
    if len(receipt_line.encode("utf-8")) <= MAX_RECEIPT_BYTES:
      break
    receipt["first_failed_file"] = _truncate_utf8(receipt["first_failed_file"], lim)
    receipt["first_failed_root"] = _truncate_utf8(receipt["first_failed_root"], lim)
    receipt["reason"] = _truncate_utf8(receipt["reason"], lim)
    receipt["db_code"] = _truncate_utf8(receipt["db_code"], lim)
    receipt_line = encode_receipt(receipt)

  tail_parts = [*annotations, summary_block, receipt_line]
  tail_text = "\n".join(tail_parts)
  # Final unconditional guard for MAX_TAIL_BYTES.
  while len(tail_text.encode("utf-8")) > MAX_TAIL_BYTES and annotations:
    annotations.pop()
    annotations_emitted = len(annotations)
    annotations_omitted = unique_count - annotations_emitted
    tail_text = "\n".join([*annotations, summary_block, receipt_line])

  return {
    "exit_code": exit_code,
    "verdict": agg_verdict,
    "annotations": annotations,
    "annotations_emitted": annotations_emitted,
    "annotations_omitted": annotations_omitted,
    "unique_findings": unique_count,
    "roots_shown": roots_shown,
    "roots_omitted": roots_omitted,
    "summary_block": summary_block,
    "receipt_line": receipt_line,
    "receipt": receipt,
    "tail_text": tail_text,
  }


def _cmd_plan(args: argparse.Namespace) -> int:
  repo = Path(args.repo).resolve()
  base_sha, head_sha, merge_sha = _resolve_git_shas(repo, args.base, args.head)
  base_files, base_blobs, base_skip = _read_git_tree(repo, base_sha)
  head_files, head_blobs, head_skip = _read_git_tree(repo, merge_sha)
  loader = _make_git_loader(repo, base_blobs, head_blobs)
  plan = build_migration_plan(base_files, head_files, loader, base_skip + head_skip)

  has_sqlite = any(c["engine"] == "sqlite" for c in plan["chains"])
  has_postgres = any(c["engine"] == "postgres" for c in plan["chains"])
  sqlite_var = [{"name": "run"}] if has_sqlite else []
  postgres_var = [{"name": "run"}] if has_postgres else []
  status_var = [{"name": "run"}] if (not has_sqlite and not has_postgres) else []

  if args.layout == "directory":
    cg_out: Any = {"sqlite": sqlite_var, "postgres": postgres_var, "status": status_var}
  elif args.layout == "single-sqlite":
    cg_out = {"sqlite": sqlite_var, "status": status_var}
  elif args.layout == "single-postgres":
    cg_out = {"postgres": postgres_var}
  else:
    raise ValueError(f"Unknown layout: {args.layout}")

  out_target = args.out or os.environ.get("CG_PLAN")
  payload = json.dumps(cg_out, separators=(",", ":"))
  if out_target:
    Path(out_target).parent.mkdir(parents=True, exist_ok=True)
    Path(out_target).write_text(payload + "\n", encoding="utf-8")
  else:
    print(payload)

  selected = [e for e, ok in (("sqlite", has_sqlite), ("postgres", has_postgres)) if ok]
  _emit_phase(
    "PLAN",
    base_sha=base_sha[:12],
    head_sha=head_sha[:12],
    candidates=len(plan["chains"]),
    excluded=len(plan["excluded"]),
    selected_engines=",".join(selected) or "none",
  )
  return 0


def _cmd_rehearse(args: argparse.Namespace) -> int:
  start_ts = time.monotonic()
  repo = Path(args.repo).resolve()
  work_dir = Path(args.work_dir).resolve()
  work_dir.mkdir(parents=True, exist_ok=True)
  log_dir = Path(tempfile.mkdtemp(prefix="smr_logs_", dir=str(work_dir)))
  strict = os.environ.get("SMR_STRICT") == "1"

  try:
    base_sha, head_sha, merge_sha = _resolve_git_shas(repo, args.base, args.head)
    base_files, base_blobs, base_skip = _read_git_tree(repo, base_sha)
    head_files, head_blobs, head_skip = _read_git_tree(repo, merge_sha)
    loader = _make_git_loader(repo, base_blobs, head_blobs)
    plan = build_migration_plan(base_files, head_files, loader, base_skip + head_skip)

    chain_results: list[dict[str, Any]] = []
    all_findings: list[dict[str, Any]] = []

    if args.engine == "status":
      unsup_chains = [c for c in plan["chains"] if c["engine"] == "unsupported"]
      for uc in unsup_chains:
        chain_results.append({
          "root": uc["root"],
          "engine": "unsupported",
          "verdict": "SKIP_UNSUPPORTED",
          "base_applied": 0,
          "base_expected": len(uc["base_up"]),
          "pr_applied": 0,
          "pr_expected": len(uc["pr_up"]),
          "first_failed_file": "",
          "line": 0,
          "db_code": "UNSUPPORTED_DIALECT",
          "scenarios": {},
          "up_down": {"status": "NOT_APPLICABLE"},
          "skipped_checks": ["UNSUPPORTED_DIALECT"],
        })
    elif args.engine == "sqlite":
      deadline_epoch = _parse_deadline_epoch()
      sq_chains = [c for c in plan["chains"] if c["engine"] == "sqlite"]
      for ch in sq_chains:
        cres, cfinds = _rehearse_sqlite_chain(
          ch, loader, base_files, work_dir, log_dir, start_ts, strict, deadline_epoch=deadline_epoch
        )
        chain_results.append(cres)
        all_findings.extend(cfinds)
    elif args.engine == "postgres":
      deadline_epoch = _parse_deadline_epoch()
      pg_chains = [c for c in plan["chains"] if c["engine"] == "postgres"]
      for idx, ch in enumerate(pg_chains):
        cres, cfinds = _rehearse_postgres_chain(
          ch, idx, loader, base_files, work_dir, log_dir, start_ts, strict, deadline_epoch=deadline_epoch
        )
        chain_results.append(cres)
        all_findings.extend(cfinds)
    else:
      raise ValueError(f"Unknown engine: {args.engine}")

    out = format_check_output(
      engine=args.engine,
      base_sha=base_sha,
      head_sha=head_sha,
      merge_sha=merge_sha,
      chain_results=chain_results,
      findings=all_findings,
    )
    full_payload = {
      "engine": args.engine,
      "base_sha": base_sha,
      "head_sha": head_sha,
      "merge_sha": merge_sha,
      "verdict": out["verdict"],
      "exit_code": out["exit_code"],
      "chains": chain_results,
      "findings": all_findings,
      "excluded": plan["excluded"],
      "receipt": out["receipt"],
    }
    json_path = Path(args.json_out) if args.json_out else (work_dir / f"smr-receipt-{args.engine}.json")
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(full_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(out["tail_text"], flush=True)
    return int(out["exit_code"])
  except NotImplementedError:
    raise
  except Exception as exc:
    err_out = format_check_output(
      engine=args.engine,
      base_sha=str(args.base),
      head_sha=str(args.head),
      merge_sha=str(args.head),
      chain_results=[{
        "root": ".",
        "engine": args.engine,
        "verdict": "ERROR_RUNNER",
        "base_applied": 0,
        "base_expected": 0,
        "pr_applied": 0,
        "pr_expected": 0,
        "first_failed_file": "",
        "line": 0,
        "db_code": "ERROR_RUNNER",
      }],
      findings=[{
        "rule": "ERROR_RUNNER",
        "severity": "error",
        "blocking": True,
        "root": ".",
        "file": "",
        "line": 0,
        "db_code": "ERROR_RUNNER",
        "scenario": "runner",
        "target": args.engine,
        "message": _sanitize_text(str(exc)),
        "fix": "Inspect runner logs in /var/tmp and verify git base revision availability.",
      }],
    )
    print(err_out["tail_text"], flush=True)
    return 1
  finally:
    shutil.rmtree(log_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(prog="smr", description="Seeded Migration Rehearsal CLI")
  sub = parser.add_subparsers(dest="command", required=True)

  p_plan = sub.add_parser("plan", help="Inspect Git diff and emit CG_PLAN JSON")
  p_plan.add_argument("--repo", default=".")
  p_plan.add_argument("--base", default=os.environ.get("CHAINGUARD_BASE_REVISION", "HEAD~1"))
  p_plan.add_argument("--head", default="HEAD")
  p_plan.add_argument("--layout", choices=("directory", "single-sqlite", "single-postgres"), default="directory")
  p_plan.add_argument("--out", default=None)

  p_reh = sub.add_parser("rehearse", help="Run seeded migration rehearsal for an engine")
  p_reh.add_argument("--repo", default=".")
  p_reh.add_argument("--base", default=os.environ.get("CHAINGUARD_BASE_REVISION", "HEAD~1"))
  p_reh.add_argument("--head", default="HEAD")
  p_reh.add_argument("--engine", choices=("sqlite", "postgres", "status"), required=True)
  p_reh.add_argument("--work-dir", default=os.environ.get("TMPDIR", "/var/tmp"))
  p_reh.add_argument("--json-out", default=None)

  ns = parser.parse_args(argv)
  if ns.command == "plan":
    return _cmd_plan(ns)
  return _cmd_rehearse(ns)


if __name__ == "__main__":
  raise SystemExit(main(sys.argv[1:]))

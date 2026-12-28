#!/usr/bin/env python3
"""Record real `smr.py rehearse` runs of one NOT NULL migration for the static replay page."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from smr import _inspect_sqlite_schema, _seed_sqlite_database

REPO_ROOT = Path(__file__).resolve().parent.parent
SMR_SCRIPT = REPO_ROOT / "rehearsal" / "smr.py"

BASE_PATH = "migrations/001_create_users.sql"
BASE_SQL = "CREATE TABLE users (\n  id INTEGER PRIMARY KEY,\n  email TEXT NOT NULL\n);\n"
PR_PATH = "migrations/002_add_user_status.sql"
UNSAFE_SQL = "-- Give every user an account status.\nALTER TABLE users ADD COLUMN status TEXT NOT NULL;\n"
FIXED_SQL = "-- Give every user an account status.\nALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'active';\n"

PROVENANCE = "DETERMINISTIC_REPLAY"
# Fixed so that rebuilding yields the same commit SHAs, and so the same receipts.
COMMIT_DATE = "2027-01-01T00:00:00+00:00"


def _clean_env() -> dict[str, str]:
  """Drop caller settings that would change the recorded runs or point Git at another repo."""
  env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "SMR_", "CG_", "CHAINGUARD_"))}
  return {
    **env,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Replay Builder",
    "GIT_AUTHOR_EMAIL": "replay@example.invalid",
    "GIT_AUTHOR_DATE": COMMIT_DATE,
    "GIT_COMMITTER_NAME": "Replay Builder",
    "GIT_COMMITTER_EMAIL": "replay@example.invalid",
    "GIT_COMMITTER_DATE": COMMIT_DATE,
  }


def _git(repo: Path, *args: str) -> str:
  return subprocess.run(
    ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=_clean_env(),
  ).stdout


def _commit(repo: Path, path: str, sql: str, message: str) -> str:
  target = repo / path
  target.parent.mkdir(parents=True, exist_ok=True)
  target.write_text(sql, encoding="utf-8")
  _git(repo, "add", "--", path)
  _git(repo, "commit", "-m", message)
  return _git(repo, "rev-parse", "HEAD").strip()


def _rehearse(repo: Path, base: str, head: str, out_dir: Path) -> dict[str, Any]:
  json_out = out_dir / "receipt.json"
  proc = subprocess.run(
    [
      sys.executable, str(SMR_SCRIPT), "rehearse", "--repo", str(repo), "--base", base, "--head", head,
      "--engine", "sqlite", "--work-dir", str(out_dir / "work"), "--json-out", str(json_out),
    ],
    capture_output=True,
    text=True,
    env=_clean_env(),
  )
  if not json_out.exists():
    raise RuntimeError(f"rehearse wrote no receipt (exit {proc.returncode}):\n{proc.stdout}{proc.stderr}")
  result = json.loads(json_out.read_text(encoding="utf-8"))
  lines = proc.stdout.splitlines()
  summary_start = lines.index("::sandbox-summary::") + 1
  summary_end = lines.index("::end-sandbox-summary::", summary_start)
  return {
    "exitCode": proc.returncode,
    "verdict": result["verdict"],
    "scenarios": result["chains"][0]["scenarios"],
    "findings": result["findings"],
    "annotations": [ln for ln in lines if ln.startswith(("::error", "::warning", "::notice"))],
    "summary": "\n".join(lines[summary_start:summary_end]),
    "receipt": result["receipt"],
    "receiptLine": next(ln for ln in lines if ln.startswith("SMR_RECEIPT ")),
    "phaseLog": [ln for ln in lines if ln.startswith(("BEGIN ", "END "))],
  }


def _empty_case_only(run: dict[str, Any]) -> dict[str, Any]:
  """Keep what the run reports for its empty-database case.

  The CLI prints one exit code, verdict and receipt per run, so this case has none of its own.
  """
  begin = next(i for i, ln in enumerate(run["phaseLog"]) if ln.startswith("BEGIN ") and " case=empty " in ln)
  return {
    "exitCode": None,
    "verdict": None,
    "scenarios": {"empty": run["scenarios"]["empty"]},
    "findings": [],
    "annotations": [],
    "summary": None,
    "receipt": None,
    "receiptLine": None,
    "phaseLog": run["phaseLog"][begin:begin + 2],
  }


def _read_seeded_rows(tmp: Path) -> dict[str, Any]:
  """Read back the rows the engine's own seeder writes; the CLI output does not list them."""
  db_path = tmp / "seeded.sqlite"
  conn = sqlite3.connect(db_path)
  try:
    conn.executescript(BASE_SQL)
    seeded = _seed_sqlite_database(db_path, _inspect_sqlite_schema(conn), "clean")
    if seeded["status"] != "SEEDED":
      raise RuntimeError(f"seeding failed: {seeded['reason']}")
    cursor = conn.execute("SELECT * FROM users ORDER BY id")
    return {
      "table": "users",
      "columns": [c[0] for c in cursor.description],
      "rows": [list(row) for row in cursor.fetchall()],
    }
  finally:
    conn.close()


def _require_expected_story(unsafe: dict[str, Any], fixed: dict[str, Any], rows: dict[str, Any]) -> None:
  receipt = fixed["receipt"]
  checks = {
    "empty case passes": unsafe["scenarios"]["empty"]["status"] == "PASS",
    "seeded run is blocked": (unsafe["exitCode"], unsafe["verdict"]) == (1, "FAIL_PR_SQL"),
    "seeded run has one annotation": len(unsafe["annotations"]) == 1,
    "fixed run passes": (fixed["exitCode"], fixed["verdict"]) == (0, "PASS"),
    "fixed run applied the PR file": (receipt["pr_applied"], receipt["pr_expected"]) == (1, 1),
    "two rows are seeded": len(rows["rows"]) == 2,
  }
  broken = [name for name, ok in checks.items() if not ok]
  if broken:
    raise RuntimeError(f"recorded runs no longer show the scenario: {', '.join(broken)}")


def build_replay_data() -> dict[str, Any]:
  with tempfile.TemporaryDirectory(prefix="smr_replay_") as td:
    tmp = Path(td)
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    base = _commit(repo, BASE_PATH, BASE_SQL, "base schema")
    unsafe_sha = _commit(repo, PR_PATH, UNSAFE_SQL, "add user status")
    fixed_sha = _commit(repo, PR_PATH, FIXED_SQL, "give status a default")

    unsafe = _rehearse(repo, base, unsafe_sha, tmp / "unsafe")
    fixed = _rehearse(repo, base, fixed_sha, tmp / "fixed")
    rows = _read_seeded_rows(tmp)
    _require_expected_story(unsafe, fixed, rows)
    pr_diff = _git(repo, "diff", base, unsafe_sha)
    fix_diff = _git(repo, "diff", unsafe_sha, fixed_sha)

  def stage(stage_id: str, title: str, explanation: str, scenario: str, sql: str, diff: str, run: dict) -> dict:
    return {
      "id": stage_id,
      "title": title,
      "explanation": explanation,
      "provenance": PROVENANCE,
      "liveReceipt": None,
      "scenario": scenario,
      "sqlPath": PR_PATH,
      "sql": sql,
      "diff": diff,
      **run,
    }

  return {
    "provenance": PROVENANCE,
    "liveReceipt": None,
    "baseFile": {"path": BASE_PATH, "sql": BASE_SQL},
    "seededRows": rows,
    "stages": [
      stage(
        "empty-db", "Empty database",
        "This is what CI tests when it starts from a fresh database. The table has no rows, so nothing violates the new NOT NULL column.",
        "empty", UNSAFE_SQL, pr_diff, _empty_case_only(unsafe),
      ),
      stage(
        "seeded-rows", "Two existing rows",
        "The SQL is unchanged, but the users table now holds two rows. Neither has a status, so the database rejects the column.",
        "clean", UNSAFE_SQL, pr_diff, unsafe,
      ),
      stage(
        "fixed-sql", "Fixed SQL, same rows",
        "The pull request now sets a default. The same two rows get a valid status and the migration applies.",
        "clean", FIXED_SQL, fix_diff, fixed,
      ),
    ],
  }


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--out", type=Path, default=REPO_ROOT / "docs" / "replay-data.json")
  args = parser.parse_args()
  data = build_replay_data()
  args.out.parent.mkdir(parents=True, exist_ok=True)
  args.out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
  print(f"Wrote {len(data['stages'])} stages to {args.out.name}")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())

"""Ticket 03 acceptance suite: PostgreSQL 18 adapter, rolling-deploy scanner, deadline/disk guards, and dual-layout packager."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SMR_SCRIPT = REPO_ROOT / "rehearsal" / "smr.py"
PACKAGER_SCRIPT = REPO_ROOT / "rehearsal" / "package_checks.py"
PG_SERVICE_SCRIPT = REPO_ROOT / "rehearsal" / "migration-postgres.sh"


def _git(repo: Path, *args: str) -> str:
  proc = subprocess.run(
    ["git", "-C", str(repo), *args],
    check=True,
    capture_output=True,
    text=True,
  )
  return proc.stdout.strip()


def _init_git_repo(tmp: Path, base_files: dict[str, str], pr_files: dict[str, str]) -> tuple[Path, str, str]:
  repo = tmp / "repo"
  repo.mkdir(parents=True, exist_ok=True)
  _git(repo, "init", "-b", "main")
  _git(repo, "config", "user.name", "Test Bot")
  _git(repo, "config", "user.email", "test@example.invalid")
  for rel, content in base_files.items():
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
  _git(repo, "add", "-A")
  _git(repo, "commit", "-m", "base")
  base_sha = _git(repo, "rev-parse", "HEAD")
  for rel, content in pr_files.items():
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
  _git(repo, "add", "-A")
  _git(repo, "commit", "-m", "pr")
  head_sha = _git(repo, "rev-parse", "HEAD")
  _git(repo, "checkout", "--detach", head_sha)
  return repo, base_sha, head_sha


def _run_smr(args: list[str], env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
  env = os.environ.copy()
  if env_extra:
    env.update(env_extra)
  return subprocess.run(
    [sys.executable, str(SMR_SCRIPT), *args],
    capture_output=True,
    text=True,
    env=env,
  )


def _extract_receipt(stdout: str) -> dict:
  for line in reversed(stdout.splitlines()):
    if line.startswith("SMR_RECEIPT "):
      return json.loads(line[len("SMR_RECEIPT "):])
  raise AssertionError(f"Missing SMR_RECEIPT in stdout:\n{stdout[-1500:]}")


def _extract_annotations(stdout: str) -> list[str]:
  return [
    line for line in stdout.splitlines()
    if line.startswith(("::error", "::warning", "::notice"))
  ]


def _write_fake_psql(path: Path) -> None:
  """Write an OS-boundary fake psql matching PostgreSQL 18 CLI/SQLSTATE contracts (docs/18/app-psql.html)."""
  script = r'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

log_path = Path(os.environ["FAKE_PSQL_LOG"])
state_path = Path(os.environ["FAKE_PSQL_STATE"])
scenario = os.environ.get("FAKE_PSQL_SCENARIO", "ok")

argv = sys.argv[1:]
# Parse psql flags.
db = "postgres"
sql_file = None
inline_c = None
vars_set = {}
i = 0
while i < len(argv):
  tok = argv[i]
  if tok in ("-d", "--dbname") and i + 1 < len(argv):
    db = argv[i + 1]; i += 2
  elif tok in ("-f", "--file") and i + 1 < len(argv):
    sql_file = argv[i + 1]; i += 2
  elif tok in ("-c", "--command") and i + 1 < len(argv):
    inline_c = argv[i + 1]; i += 2
  elif tok in ("-v", "--set") and i + 1 < len(argv):
    kv = argv[i + 1]
    if "=" in kv:
      k, v = kv.split("=", 1)
      vars_set[k] = v
    i += 2
  elif tok in ("-h", "-p", "-U") and i + 1 < len(argv):
    i += 2
  else:
    i += 1

sql_text = Path(sql_file).read_text(encoding="utf-8") if sql_file else (inline_c or "")
with log_path.open("a", encoding="utf-8") as f:
  f.write(json.dumps({"argv": argv, "db": db, "file": sql_file, "vars": vars_set, "sql": sql_text}) + "\n")

if state_path.exists():
  state = json.loads(state_path.read_text(encoding="utf-8"))
else:
  state = {"dbs": {}, "dropped": [], "terminated": []}

def save_state():
  state_path.write_text(json.dumps(state), encoding="utf-8")

# Reject -1 / --single-transaction explicitly if CREATE INDEX CONCURRENTLY is executed.
if ("-1" in argv or "--single-transaction" in argv) and "CONCURRENTLY" in sql_text.upper():
  sys.stderr.write(f"psql:{sql_file}:1: ERROR:  25001: CREATE INDEX CONCURRENTLY cannot run inside a transaction block\n")
  sys.exit(3)

if scenario == "conn_drop_probe" and "SELECT 1" in sql_text:
  sys.stderr.write("psql: error: connection to server at \"127.0.0.1\", port 5432 failed: Connection refused\n")
  sys.exit(2)

if scenario == "conn_drop_pr" and db.startswith("smr_work_") and ("ALTER TABLE" in sql_text or "CREATE INDEX" in sql_text):
  sys.stderr.write("psql: error: server closed the connection unexpectedly\n")
  sys.exit(2)

if "SELECT 1" == sql_text.strip().rstrip(";"):
  print("1")
  sys.exit(0)

if "pg_terminate_backend" in sql_text:
  m = re.search(r"datname\s*=\s*'([^']+)'", sql_text)
  if m:
    state["terminated"].append(m.group(1))
    save_state()
  print("t")
  sys.exit(0)

m_cd = re.search(r'CREATE\s+DATABASE\s+"([^"]+)"(?:\s+TEMPLATE\s+"([^"]+)")?', sql_text, re.IGNORECASE)
if m_cd:
  new_db, tmpl = m_cd.group(1), m_cd.group(2)
  if tmpl:
    # Enforce PG 18 contract: base DB must be cloned from maintenance DB postgres after terminating backends.
    if db != "postgres":
      sys.stderr.write("psql: ERROR:  55006: must clone from maintenance database postgres\n")
      sys.exit(3)
    if tmpl not in state["terminated"]:
      sys.stderr.write(f"psql: ERROR:  55006: source database \"{tmpl}\" is being accessed by other users\n")
      sys.exit(3)
    src = state["dbs"].get(tmpl, {"cols": [["public", "users", "id"], ["public", "users", "email"]], "seeded": 0, "relfilenodes": {"16384": ["public", "users", 16384]}})
    state["dbs"][new_db] = json.loads(json.dumps(src))
  else:
    state["dbs"][new_db] = {"cols": [["public", "users", "id"], ["public", "users", "email"]], "seeded": 0, "relfilenodes": {"16384": ["public", "users", 16384]}}
  save_state()
  sys.exit(0)

m_dd = re.search(r'DROP\s+DATABASE\s+IF\s+EXISTS\s+"([^"]+)"', sql_text, re.IGNORECASE)
if m_dd:
  target_db = m_dd.group(1)
  state["dbs"].pop(target_db, None)
  state["dropped"].append(target_db)
  save_state()
  sys.exit(0)

if "SMR_PG_SCHEMA_QUERY" in sql_text:
  d = state["dbs"].get(db, {"cols": [["public", "users", "id"], ["public", "users", "email"]], "relfilenodes": {"16384": ["public", "users", 16384]}})
  cols_meta = [
    {"name": c[2], "type": "bigint" if c[2] == "id" else "text", "notnull": c[2] == "id", "default": None, "pk": 1 if c[2] == "id" else 0, "hidden": 0, "is_unique": c[2] == "id"}
    for c in d["cols"] if c[1] == "users"
  ]
  payload = {
    "tables": {
      "public.users": {
        "schema": "public",
        "table": "users",
        "columns": cols_meta,
        "fks": [],
        "unique_cols": ["id"],
        "check_in": {},
      }
    },
    "columns": d["cols"],
    "relfilenodes": d["relfilenodes"],
    "triggers": [],
    "indexes": [],
  }
  print(json.dumps(payload))
  sys.exit(0)

if "CREATE EVENT TRIGGER" in sql_text and "table_rewrite" in sql_text:
  sys.exit(0)

if "SMR_PG_SEED_INSERT" in sql_text:
  d = state["dbs"].setdefault(db, {"cols": [], "seeded": 0, "relfilenodes": {}})
  rows = 3 if "dirty" in sql_text else 2
  d["seeded"] = rows
  save_state()
  print(json.dumps({"status": "SEEDED", "tested": 1, "planned": 1, "skipped_tables": {}, "rows": {"public.users": rows}}))
  sys.exit(0)

if "SMR_PG_SEED_READBACK_ROWS" in sql_text:
  d = state["dbs"].get(db, {"seeded": 0})
  print(json.dumps({"public.users": d.get("seeded", 0)}))
  sys.exit(0)

# Execute base / PR SQL files.
if sql_file:
  d = state["dbs"].setdefault(db, {"cols": [["public", "users", "id"], ["public", "users", "email"]], "seeded": 0, "relfilenodes": {"16384": ["public", "users", 16384]}})
  if "BROKEN_BASE_SYNTAX" in sql_text:
    sys.stderr.write(f"psql:{sql_file}:2: ERROR:  42601: syntax error at or near \"BROKEN_BASE_SYNTAX\"\n")
    sys.exit(3)
  if "ADD COLUMN status TEXT NOT NULL" in sql_text and "DEFAULT" not in sql_text.upper():
    if d.get("seeded", 0) > 0:
      lines = sql_text.splitlines()
      ln = next((idx + 1 for idx, l in enumerate(lines) if "ADD COLUMN status" in l), 1)
      sys.stderr.write(f"psql:{sql_file}:{ln}: ERROR:  23502: column \"status\" of relation \"users\" contains null values\n")
      sys.exit(3)
  if "ALTER COLUMN email TYPE VARCHAR" in sql_text:
    sys.stderr.write("psql: NOTICE:  SMR_TABLE_REWRITE oid=16384 table=public.users reason=4\n")
    d["relfilenodes"]["16384"] = ["public", "users", 24576]
    save_state()
  if "DROP COLUMN email" in sql_text:
    d["cols"] = [c for c in d["cols"] if c != ["public", "users", "email"]]
    save_state()
  if "ADD COLUMN email TEXT" in sql_text:
    if ["public", "users", "email"] not in d["cols"]:
      d["cols"].append(["public", "users", "email"])
    save_state()
  if "BROKEN_DOWN_SQL" in sql_text or "FROM_ANOTHER_FOLDER" in sql_text:
    sys.stderr.write(f"psql:{sql_file}:1: ERROR:  42P01: relation \"missing_tbl\" does not exist\n")
    sys.exit(3)
  sys.exit(0)

sys.exit(0)
'''
  path.write_text(script, encoding="utf-8")
  path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestTicket03DualPackagerAndCoordination(unittest.TestCase):
  """AC1 & AC2: Dual-layout packager invariants, chainctl offline validation, and sibling coordination."""

  def test_packager_emits_both_layouts_passes_chainctl_validate_and_executes_single_file_bundle(self) -> None:
    # MIT-clean Postgres service script must exist and pass POSIX sh -n syntax check.
    self.assertTrue(PG_SERVICE_SCRIPT.exists(), f"Missing {PG_SERVICE_SCRIPT}")
    sh_check = subprocess.run(["sh", "-n", str(PG_SERVICE_SCRIPT)], capture_output=True, text=True)
    self.assertEqual(sh_check.returncode, 0, sh_check.stderr)
    sh_body = PG_SERVICE_SCRIPT.read_text(encoding="utf-8")
    # This repository runs its own Check, so the installed copy must not drift from the source.
    installed = REPO_ROOT / ".chainguard" / "ci" / "services" / "migration-postgres"
    for name in ("smr.py", "migration-postgres.sh"):
      self.assertTrue(
        (installed / name).read_bytes() == (REPO_ROOT / "rehearsal" / name).read_bytes(),
        f"{name}: run package_checks.py --layout directory --out .",
      )
    self.assertIn("/var/tmp/smr-pgdata", sh_body)
    self.assertIn("SELECT 1", sh_body)
    self.assertIn("::service-ready::", sh_body)
    self.assertIn("service=postgres phase=", sh_body)
    self.assertNotIn("/tmp/postgres", sh_body)

    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      # 1. Directory layout on blank repo + determinism check.
      dir_a = tmp / "dir_a"
      dir_b = tmp / "dir_b"
      rep_a = tmp / "report_a.json"
      for target, rep in ((dir_a, rep_a), (dir_b, tmp / "report_b.json")):
        target.mkdir()
        _git(target, "init", "-b", "main")
        p = subprocess.run(
          [sys.executable, str(PACKAGER_SCRIPT), "--layout", "directory", "--out", str(target), "--report-json", str(rep)],
          capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

      # Deterministic byte-for-byte output.
      for rel in (
        ".chainguard/ci/migration-rehearsal.yaml",
        ".chainguard/ci/services/migration-postgres/migration-postgres.yaml",
        ".chainguard/ci/services/migration-postgres/migration-postgres.sh",
        ".chainguard/ci/services/migration-postgres/smr.py",
      ):
        self.assertEqual((dir_a / rel).read_bytes(), (dir_b / rel).read_bytes(), f"Non-deterministic {rel}")

      # Restricted root has ZERO .py files.
      self.assertEqual(list((dir_a / ".chainguard" / "ci").glob("*.py")), [])
      report_dir = json.loads(rep_a.read_text(encoding="utf-8"))
      self.assertEqual(report_dir["py_files_in_restricted_roots"], [])
      self.assertEqual(report_dir["network_keys_found"], [])
      self.assertEqual(report_dir["reserved_var_prefixes_found"], [])
      self.assertLessEqual(report_dir["max_embedded_cmd_bytes"], 65536)

      # Validate with real chainctl on blank dir repo.
      # A trigger on .chainguard/** makes the platform refuse an uninstall ("Run creation failed").
      for installed_yaml in dir_a.glob(".chainguard/ci/*.yaml"):
        triggers = [ln.strip() for ln in installed_yaml.read_text(encoding="utf-8").splitlines() if "changed:" in ln]
        self.assertEqual(set(triggers), {'changed: ["**/*.sql", "*.sql"]'})
      v_blank = subprocess.run(["chainctl", "checks", "validate", str(dir_a)], capture_output=True, text=True)
      self.assertEqual(v_blank.returncode, 0, v_blank.stdout + v_blank.stderr)
      e_blank = subprocess.run(["chainctl", "checks", "explain", str(dir_a)], capture_output=True, text=True)
      self.assertEqual(e_blank.returncode, 0, e_blank.stdout + e_blank.stderr)

      # 2. Directory layout coexisting with existing .chainguard/ci/ + services/postgres/ + env/default.yaml.
      dir_exist = tmp / "dir_exist"
      dir_exist.mkdir()
      _git(dir_exist, "init", "-b", "main")
      (dir_exist / ".chainguard/ci/env").mkdir(parents=True)
      (dir_exist / ".chainguard/ci/services/postgres").mkdir(parents=True)
      (dir_exist / ".chainguard/ci/env/default.yaml").write_text("version: 1\nenvironment:\n  packages: [busybox]\n", encoding="utf-8")
      (dir_exist / ".chainguard/ci/services/postgres/postgres.yaml").write_text(
        "version: 1\nname: postgres\npackages: [busybox]\ncmd: [sh, -c, 'echo ::service-ready::; sleep 9']\n", encoding="utf-8"
      )
      (dir_exist / ".chainguard/ci/app.yaml").write_text("version: 1\nchecks:\n  unit:\n    cmd: echo hi\n", encoding="utf-8")
      p2 = subprocess.run(
        [sys.executable, str(PACKAGER_SCRIPT), "--layout", "directory", "--out", str(dir_exist)],
        capture_output=True, text=True,
      )
      self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
      v_exist = subprocess.run(["chainctl", "checks", "validate", str(dir_exist)], capture_output=True, text=True)
      self.assertEqual(v_exist.returncode, 0, v_exist.stdout + v_exist.stderr)
      # Existing services/postgres and env/default.yaml remained untouched.
      self.assertIn("packages: [busybox]", (dir_exist / ".chainguard/ci/env/default.yaml").read_text(encoding="utf-8"))

      # 3. Single-file compatible sibling YAMLs coexisting with existing .chainguard/ci.yaml.
      sf_repo, b_sha, h_sha = _init_git_repo(
        tmp / "single_file",
        base_files={
          ".chainguard/ci.yaml": "version: 1\nenvironment: {}\nchecks:\n  hello:\n    cmd: ls -la\n",
          "migrations/001_init.sql": "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT);\n",
        },
        pr_files={
          "migrations/002_bad.sql": "ALTER TABLE users ADD COLUMN status TEXT NOT NULL;\n",
        },
      )
      rep_sf = tmp / "report_sf.json"
      p3 = subprocess.run(
        [sys.executable, str(PACKAGER_SCRIPT), "--layout", "single-file", "--out", str(sf_repo), "--report-json", str(rep_sf)],
        capture_output=True, text=True,
      )
      self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
      self.assertEqual(list((sf_repo / ".chainguard").glob("*.py")), [])
      report_sf = json.loads(rep_sf.read_text(encoding="utf-8"))
      self.assertEqual(report_sf["py_files_in_restricted_roots"], [])
      self.assertEqual(report_sf["network_keys_found"], [])
      self.assertEqual(report_sf["reserved_var_prefixes_found"], [])
      self.assertLessEqual(report_sf["max_embedded_cmd_bytes"], 65536)
      self.assertLessEqual(report_sf["inline_service_def_bytes"], 8192)

      v_sf = subprocess.run(["chainctl", "checks", "validate", str(sf_repo)], capture_output=True, text=True)
      self.assertEqual(v_sf.returncode, 0, v_sf.stdout + v_sf.stderr)
      e_sf = subprocess.run(["chainctl", "checks", "explain", str(sf_repo), "-o", "json"], capture_output=True, text=True)
      self.assertEqual(e_sf.returncode, 0, e_sf.stdout + e_sf.stderr)
      explained = json.loads(e_sf.stdout)
      # Execute the actual lowered single-file SQLite check command against sf_repo to prove zero escaping/argv bugs!
      sqlite_cmd = explained["jobs"]["sqlite"]["steps"][0]["cmd"]
      env_exec = os.environ.copy()
      env_exec["CHAINGUARD_BASE_REVISION"] = b_sha
      env_exec["TMPDIR"] = str(tmp / "sf_work")
      Path(env_exec["TMPDIR"]).mkdir()
      run_sf = subprocess.run(sqlite_cmd, cwd=str(sf_repo), env=env_exec, capture_output=True, text=True)
      self.assertEqual(run_sf.returncode, 1, run_sf.stdout + run_sf.stderr)
      self.assertEqual(_extract_receipt(run_sf.stdout)["verdict"], "FAIL_PR_SQL")

  def test_service_that_stops_says_the_migration_is_not_at_fault(self) -> None:
    # The platform ends the Check as soon as its service exits, so smr.py cannot report it and the script must.
    ok, bad = "#!/bin/sh\nexit 0\n", "#!/bin/sh\nexit 1\n"
    for case, phase, ready, stubs in (
      ("initdb fails", "initdb", False, {"initdb": bad, "postgres": ok, "psql": bad}),
      ("daemon never starts", "exit", False, {"initdb": ok, "postgres": bad, "psql": bad}),
      ("daemon dies later", "exit", True, {"initdb": ok, "postgres": "#!/bin/sh\nsleep 1\nexit 1\n", "psql": "#!/bin/sh\necho 1\n"}),
    ):
      with self.subTest(case=case), tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for name, body in stubs.items():
          (tmp / name).write_text(body, encoding="utf-8")
          (tmp / name).chmod(0o755)
        proc = subprocess.run(
          ["sh", str(PG_SERVICE_SCRIPT)], capture_output=True, text=True, timeout=20,
          env={"PATH": f"{tmp}:/usr/bin:/bin", "PGDATA": str(tmp / "data"), "SMR_PG_LOG": str(tmp / "pg.log")},
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout, rf"service=postgres phase={phase} elapsed_ms=\d+ rc=1")
        self.assertEqual("::service-ready::" in proc.stdout, ready)
        summary = proc.stdout.split("::sandbox-summary::\n", 1)[-1].split("::end-sandbox-summary::")[0]
        self.assertIn("ERROR_SERVICE", summary)
        self.assertIn("before the rehearsal finished", summary)
        self.assertIn("::error::ERROR_SERVICE", proc.stdout)
        self.assertNotIn("FAIL_PR_SQL", proc.stdout)

  def test_single_file_sibling_planners_coordinate_without_contradictory_skip_no_sql(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      # Postgres-only PR.
      pg_repo, b_pg, h_pg = _init_git_repo(
        tmp / "pg_only",
        base_files={"db/migrations/001_init.sql": "CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email TEXT);\n"},
        pr_files={"db/migrations/002_add.sql": "ALTER TABLE users ADD COLUMN created_at TIMESTAMPTZ NOT NULL;\n"},
      )
      out_sq = tmp / "sq_plan.json"
      out_pg = tmp / "pg_plan.json"
      p_sq = _run_smr(["plan", "--repo", str(pg_repo), "--base", b_pg, "--head", h_pg, "--layout", "single-sqlite", "--out", str(out_sq)])
      p_pg = _run_smr(["plan", "--repo", str(pg_repo), "--base", b_pg, "--head", h_pg, "--layout", "single-postgres", "--out", str(out_pg)])
      self.assertEqual(p_sq.returncode, 0, p_sq.stderr)
      self.assertEqual(p_pg.returncode, 0, p_pg.stderr)
      # Postgres sibling runs; SQLite sibling emits empty sqlite AND empty status (no contradictory SKIP_NO_SQL!).
      self.assertEqual(json.loads(out_pg.read_text(encoding="utf-8")), {"postgres": [{"name": "run"}]})
      self.assertEqual(json.loads(out_sq.read_text(encoding="utf-8")), {"sqlite": [], "status": []})

      # No-SQL PR -> only single-sqlite status runs, single-postgres stays empty.
      no_repo, b_no, h_no = _init_git_repo(
        tmp / "no_sql",
        base_files={"README.md": "v1\n"},
        pr_files={"README.md": "v2\n"},
      )
      out_sq2 = tmp / "sq2.json"
      out_pg2 = tmp / "pg2.json"
      _run_smr(["plan", "--repo", str(no_repo), "--base", b_no, "--head", h_no, "--layout", "single-sqlite", "--out", str(out_sq2)])
      _run_smr(["plan", "--repo", str(no_repo), "--base", b_no, "--head", h_no, "--layout", "single-postgres", "--out", str(out_pg2)])
      self.assertEqual(json.loads(out_sq2.read_text(encoding="utf-8")), {"sqlite": [], "status": [{"name": "run"}]})
      self.assertEqual(json.loads(out_pg2.read_text(encoding="utf-8")), {"postgres": []})


class TestTicket03PostgresAdapterRollingDeployAndGuards(unittest.TestCase):
  """AC3, AC4, AC5: Postgres 18 adapter, rolling-deploy scanner, CG_DEADLINE & disk guards."""

  def test_postgres_adapter_contracts_concurrently_rewrite_line_offset_conn_drop_and_cleanup(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      fake_psql = tmp / "fake_psql"
      _write_fake_psql(fake_psql)

      # Case 1: Seeded NOT NULL failure with -- migrate:up line_offset, SQLSTATE 23502, template clone, and DB cleanup.
      pg_repo1, b1, h1 = _init_git_repo(
        tmp / "pg1",
        base_files={"db/migrations/001_init.sql": "CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email TEXT);\n"},
        pr_files={
          "db/migrations/002_status.sql": (
            "-- header line 1\n"
            "-- migrate:up\n"
            "CREATE INDEX CONCURRENTLY idx_users_email ON users(email);\n"
            "ALTER TABLE users ADD COLUMN status TEXT NOT NULL;\n"
            "-- migrate:down\n"
            "ALTER TABLE users DROP COLUMN status;\n"
          ),
        },
      )
      log1 = tmp / "psql1.jsonl"
      state1 = tmp / "state1.json"
      json1 = tmp / "res1.json"
      proc1 = _run_smr(
        ["rehearse", "--repo", str(pg_repo1), "--base", b1, "--head", h1, "--engine", "postgres", "--work-dir", str(tmp / "w1"), "--json-out", str(json1)],
        env_extra={"SMR_PSQL_BIN": str(fake_psql), "FAKE_PSQL_LOG": str(log1), "FAKE_PSQL_STATE": str(state1)},
      )
      self.assertEqual(proc1.returncode, 1, proc1.stdout + proc1.stderr)
      # Verify psql flags: -X, ON_ERROR_STOP=1, VERBOSITY=verbose, -f, and NEVER -1.
      calls = [json.loads(ln) for ln in log1.read_text(encoding="utf-8").splitlines()]
      file_calls = [c for c in calls if c["file"]]
      self.assertTrue(file_calls)
      for c in file_calls:
        self.assertIn("-X", c["argv"])
        self.assertNotIn("-1", c["argv"])
        self.assertNotIn("--single-transaction", c["argv"])
        self.assertEqual(c["vars"].get("ON_ERROR_STOP"), "1")
        self.assertEqual(c["vars"].get("VERBOSITY"), "verbose")
      # Error annotation remapped to line 4 and carries SQLSTATE 23502.
      errs = [a for a in _extract_annotations(proc1.stdout) if a.startswith("::error ")]
      self.assertTrue(errs, proc1.stdout)
      self.assertIn("file=db/migrations/002_status.sql,line=4::", errs[0])
      receipt1 = _extract_receipt(proc1.stdout)
      self.assertEqual(receipt1["db_code"], "23502")
      # PostgreSQL never says "NOT NULL" here, but the reader needs the same concrete fix as on SQLite.
      self.assertIn("Add a valid DEFAULT value", proc1.stdout)
      # Base DB & all work DBs were cleaned up in finally.
      st1 = json.loads(state1.read_text(encoding="utf-8"))
      self.assertEqual(st1["dbs"], {}, f"Leaked PG DBs: {st1['dbs']}")
      self.assertTrue(st1["terminated"], "Expected pg_terminate_backend before TEMPLATE clone")

      # Case 2: table_rewrite event + relfilenode change emits ::warning (exit 0), upgrades under SMR_STRICT=1.
      pg_repo2, b2, h2 = _init_git_repo(
        tmp / "pg2",
        base_files={"db/migrations/001_init.sql": "CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email TEXT);\n"},
        pr_files={"db/migrations/002_rewrite.sql": "ALTER TABLE users ALTER COLUMN email TYPE VARCHAR(120);\n"},
      )
      log2 = tmp / "psql2.jsonl"
      state2 = tmp / "state2.json"
      proc2 = _run_smr(
        ["rehearse", "--repo", str(pg_repo2), "--base", b2, "--head", h2, "--engine", "postgres", "--work-dir", str(tmp / "w2")],
        env_extra={"SMR_PSQL_BIN": str(fake_psql), "FAKE_PSQL_LOG": str(log2), "FAKE_PSQL_STATE": str(state2)},
      )
      self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
      warns2 = [a for a in _extract_annotations(proc2.stdout) if a.startswith("::warning ")]
      self.assertTrue(any("rewrite" in w.lower() for w in warns2), f"Expected table_rewrite warning: {proc2.stdout}")

      # Case 3: Connection drop (psql exit 2) yields ERROR_SERVICE (exit 1) distinct from FAIL_PR_SQL.
      log3 = tmp / "psql3.jsonl"
      state3 = tmp / "state3.json"
      proc3 = _run_smr(
        ["rehearse", "--repo", str(pg_repo2), "--base", b2, "--head", h2, "--engine", "postgres", "--work-dir", str(tmp / "w3")],
        env_extra={"SMR_PSQL_BIN": str(fake_psql), "FAKE_PSQL_LOG": str(log3), "FAKE_PSQL_STATE": str(state3), "FAKE_PSQL_SCENARIO": "conn_drop_probe"},
      )
      self.assertEqual(proc3.returncode, 1)
      self.assertEqual(_extract_receipt(proc3.stdout)["verdict"], "ERROR_SERVICE")

  def test_postgres_migration_that_needs_an_unseen_table_is_unverified(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      fake_psql = tmp / "fake_psql"
      _write_fake_psql(fake_psql)
      repo, base_sha, head_sha = _init_git_repo(
        tmp / "repo",
        base_files={"db/postgres/001_users.sql": "CREATE TABLE users (id BIGSERIAL PRIMARY KEY, email TEXT);\n"},
        pr_files={"db/postgres/002_orders.sql": "ALTER TABLE orders ADD COLUMN note TEXT; -- FROM_ANOTHER_FOLDER\n"},
      )
      args = ["rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha, "--engine", "postgres"]
      env = {
        "SMR_PSQL_BIN": str(fake_psql),
        "FAKE_PSQL_LOG": str(tmp / "psql.jsonl"),
        "FAKE_PSQL_STATE": str(tmp / "state.json"),
      }
      proc = _run_smr([*args, "--work-dir", str(tmp / "w1")], env_extra=env)
      self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
      self.assertEqual(_extract_receipt(proc.stdout)["verdict"], "SKIP_BASE_SQL")
      self.assertTrue(any(a.startswith("::warning ") and "NOT rehearsed" in a for a in _extract_annotations(proc.stdout)))
      self.assertEqual(json.loads((tmp / "state.json").read_text(encoding="utf-8"))["dbs"], {})
      strict = _run_smr([*args, "--work-dir", str(tmp / "w2")], env_extra={**env, "SMR_STRICT": "1"})
      self.assertEqual(strict.returncode, 1, strict.stdout + strict.stderr)

  def test_rolling_deploy_scanner_table_qualified_precision_and_symlink_safety(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      repo, base_sha, head_sha = _init_git_repo(
        tmp,
        base_files={
          "migrations/001_init.sql": (
            "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT);\n"
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, email TEXT);\n"
          ),
          "app/user_repo.py": (
            "def fetch():\n"
            "  return db.query('SELECT users.email FROM users WHERE id = ?')\n"
          ),
          "app/order_repo.py": (
            "def fetch_order():\n"
            "  return db.query('SELECT orders.email FROM orders WHERE id = ?')\n"
          ),
          "app/unrelated.py": (
            "email = 'literal_bare_var'\n"
          ),
        },
        pr_files={
          "migrations/002_drop_user_email.sql": (
            "-- remove legacy email\n"
            "ALTER TABLE users DROP COLUMN email;\n"
          ),
        },
      )
      # Add a symlink inside base/HEAD to ensure scanner ignores symlink mode 120000.
      _git(repo, "checkout", "-b", "symfix", head_sha)
      os.symlink("/etc/hosts", repo / "app/escape_link.py")
      _git(repo, "add", "app/escape_link.py")
      _git(repo, "commit", "-m", "add symlink")
      head_sym = _git(repo, "rev-parse", "HEAD")
      _git(repo, "checkout", "--detach", head_sym)

      json_out = tmp / "rd.json"
      proc = _run_smr([
        "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sym,
        "--engine", "sqlite", "--work-dir", str(tmp / "w"), "--json-out", str(json_out),
      ])
      self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
      full = json.loads(json_out.read_text(encoding="utf-8"))
      rd_findings = [f for f in full["findings"] if f["rule"] == "ROLLING_DEPLOY_CANDIDATE"]
      self.assertEqual(len(rd_findings), 1, f"Expected exactly 1 table-qualified hit: {rd_findings}")
      self.assertEqual(rd_findings[0]["file"], "migrations/002_drop_user_email.sql")
      self.assertEqual(rd_findings[0]["line"], 2)
      self.assertIn("app/user_repo.py:2", rd_findings[0]["message"])
      # Negative controls: orders.email and bare email must NOT trigger warnings.
      self.assertFalse(any("order_repo.py" in f["message"] or "unrelated.py" in f["message"] for f in rd_findings))

      # Under SMR_STRICT=1, rolling-deploy warning upgrades to blocking exit 1.
      proc_s = _run_smr(
        ["rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sym, "--engine", "sqlite", "--work-dir", str(tmp / "w2")],
        env_extra={"SMR_STRICT": "1"},
      )
      self.assertEqual(proc_s.returncode, 1)

  def test_cg_deadline_and_disk_guards_preserve_earlier_blocking_failure(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      repo, base_sha, head_sha = _init_git_repo(
        tmp,
        base_files={
          "a_fail/migrations/001_init.sql": "CREATE TABLE t1 (id INTEGER PRIMARY KEY, name TEXT);\n",
          "b_next/migrations/001_init.sql": "CREATE TABLE t2 (id INTEGER PRIMARY KEY, name TEXT);\n",
        },
        pr_files={
          "a_fail/migrations/002_bad.sql": "ALTER TABLE t1 ADD COLUMN req TEXT NOT NULL;\n",
          "b_next/migrations/002_ok.sql": "ALTER TABLE t2 ADD COLUMN opt TEXT;\n",
        },
      )
      # 1. CG_DEADLINE already inside the 20s reserve window -> clean cutoff with SKIP_BASE_SQL & exit 0.
      soon = (datetime.now(timezone.utc) + timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
      proc_dl = _run_smr(
        ["rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha, "--engine", "sqlite", "--work-dir", str(tmp / "wdl")],
        env_extra={"CG_DEADLINE": soon},
      )
      self.assertEqual(proc_dl.returncode, 0, proc_dl.stdout + proc_dl.stderr)
      rec_dl = _extract_receipt(proc_dl.stdout)
      self.assertEqual(rec_dl["verdict"], "SKIP_BASE_SQL")
      self.assertIn("DEADLINE_CUTOFF", rec_dl["skipped_checks"])

      # 2. Disk-low pre-check on /var/tmp -> clean SKIP_BASE_SQL & exit 0.
      proc_dk = _run_smr(
        ["rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha, "--engine", "sqlite", "--work-dir", str(tmp / "wdk")],
        env_extra={"SMR_MIN_FREE_MIB": "999999999"},
      )
      self.assertEqual(proc_dk.returncode, 0, proc_dk.stdout + proc_dk.stderr)
      rec_dk = _extract_receipt(proc_dk.stdout)
      self.assertEqual(rec_dk["verdict"], "SKIP_BASE_SQL")
      self.assertIn("DISK_LOW", rec_dk["skipped_checks"])

      # 3. Blocking (strict) collision in a_fail + disk low on base replay -> exit MUST remain 1 (monotonic P4).
      repo_col, bc, hc = _init_git_repo(
        tmp / "col",
        base_files={"a_fail/migrations/001_init.sql": "CREATE TABLE t1 (id INTEGER PRIMARY KEY);\n"},
        pr_files={
          "a_fail/migrations/002_a.sql": "ALTER TABLE t1 ADD COLUMN x TEXT;\n",
          "a_fail/migrations/002_b.sql": "ALTER TABLE t1 ADD COLUMN y TEXT;\n",
        },
      )
      proc_col = _run_smr(
        ["rehearse", "--repo", str(repo_col), "--base", bc, "--head", hc, "--engine", "sqlite", "--work-dir", str(tmp / "wcol")],
        env_extra={"SMR_MIN_FREE_MIB": "999999999", "SMR_STRICT": "1"},
      )
      self.assertEqual(proc_col.returncode, 1, proc_col.stdout + proc_col.stderr)
      self.assertEqual(_extract_receipt(proc_col.stdout)["verdict"], "FAIL_PR_SQL")


if __name__ == "__main__":
  unittest.main()

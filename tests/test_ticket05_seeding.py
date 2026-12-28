"""Ticket 05: tables that a pull request changes must hold rows, or the report must say they did not."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SMR_SCRIPT = REPO_ROOT / "rehearsal" / "smr.py"
PG_BIN_DIRS = ("/opt/homebrew/opt/postgresql@18/bin", "/usr/lib/postgresql/18/bin", "/usr/libexec/postgresql18")


def _find_pg_bin() -> Path | None:
  on_path = shutil.which("initdb")
  candidates = [Path(d) for d in PG_BIN_DIRS] + ([Path(on_path).parent] if on_path else [])
  for folder in candidates:
    if (folder / "initdb").exists() and (folder / "pg_ctl").exists() and (folder / "psql").exists():
      version = subprocess.run([str(folder / "initdb"), "--version"], capture_output=True, text=True).stdout
      if re.search(r"\b18[.\d]*", version):
        return folder
  return None


PG_BIN = _find_pg_bin()


def _git(repo: Path, *args: str) -> str:
  return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _rehearse(tmp: Path, engine: str, base_sql: str, pr_sql: str, env: dict[str, str] | None = None) -> tuple[int, dict, str]:
  repo = tmp / "repo"
  folder = repo / "db" / engine
  folder.mkdir(parents=True)
  _git(repo, "init", "-b", "main")
  _git(repo, "config", "user.name", "Test Bot")
  _git(repo, "config", "user.email", "test@example.invalid")
  for name, sql in (("001_base.sql", base_sql), ("002_pr.sql", pr_sql)):
    (folder / name).write_text(sql, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", name)
  json_out = tmp / "result.json"
  proc = subprocess.run(
    [
      sys.executable, str(SMR_SCRIPT), "rehearse", "--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD",
      "--engine", engine, "--work-dir", str(tmp / "work"), "--json-out", str(json_out),
    ],
    capture_output=True, text=True, env={**os.environ, **(env or {})},
  )
  return proc.returncode, json.loads(json_out.read_text(encoding="utf-8")), proc.stdout + proc.stderr


@unittest.skipIf(PG_BIN is None, "PostgreSQL 18 server binaries are not installed")
class TestRealPostgresSeeding(unittest.TestCase):
  # Each table is one shape that real projects use and that plain synthetic values cannot satisfy.
  BASE_SQL = """
CREATE TYPE plan AS ENUM ('free', 'paid');
CREATE DOMAIN short_code AS varchar(6);
CREATE TABLE teams (id bigserial PRIMARY KEY, name text NOT NULL, owner_id bigint);
CREATE TABLE people (id bigserial PRIMARY KEY, team_id bigint NOT NULL REFERENCES teams (id), plan plan NOT NULL);
ALTER TABLE teams ADD CONSTRAINT teams_owner FOREIGN KEY (owner_id) REFERENCES people (id);
CREATE TABLE profiles (person_id bigint PRIMARY KEY REFERENCES people (id), country varchar(2) NOT NULL, code short_code NOT NULL);
CREATE TABLE memberships (team_id bigint REFERENCES teams (id), person_id bigint REFERENCES people (id), PRIMARY KEY (team_id, person_id));
CREATE TABLE comments (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, parent_id bigint REFERENCES comments (id), body text NOT NULL);
CREATE TABLE jobs (id uuid PRIMARY KEY, state text NOT NULL CHECK (state IN ('queued', 'done')), kinds plan[] NOT NULL);
CREATE TABLE windows (id serial PRIMARY KEY, span interval NOT NULL, spot point NOT NULL, during int4range NOT NULL, ratio numeric(3, 2) NOT NULL);
CREATE TABLE settings (id serial PRIMARY KEY, level int NOT NULL DEFAULT 5 CHECK (level BETWEEN 1 AND 9), slug text CHECK (slug ~ '^[A-Z]{3}$'));
"""
  TABLES = ("teams", "people", "profiles", "memberships", "comments", "jobs", "windows", "settings")

  @classmethod
  def setUpClass(cls) -> None:
    assert PG_BIN is not None
    holder = tempfile.TemporaryDirectory(prefix="smr_pg_")
    cls.addClassCleanup(holder.cleanup)
    data = Path(holder.name) / "data"
    with socket.socket() as probe:
      probe.bind(("127.0.0.1", 0))
      port = probe.getsockname()[1]
    env = {**os.environ, "LC_ALL": "C"}
    subprocess.run(
      [str(PG_BIN / "initdb"), "--no-sync", "-D", str(data), "-U", "postgres", "--auth=trust", "--encoding=UTF8", "--locale=C"],
      check=True, capture_output=True, env=env,
    )
    ctl = [str(PG_BIN / "pg_ctl"), "-D", str(data), "-w"]
    subprocess.run(
      [*ctl, "-l", str(data / "log"), "-o", f"-p {port} -h 127.0.0.1 -k '' -c fsync=off", "start"],
      check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
    )
    cls.addClassCleanup(lambda: subprocess.run([*ctl, "-m", "immediate", "stop"], capture_output=True, env=env))
    cls.env = {"PGHOST": "127.0.0.1", "PGPORT": str(port), "PGUSER": "postgres", "SMR_PSQL_BIN": str(PG_BIN / "psql")}

  def test_every_common_table_shape_receives_rows(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      code, result, out = _rehearse(Path(td), "postgres", self.BASE_SQL, "ALTER TABLE teams ADD COLUMN note text;\n", self.env)
    clean = result["chains"][0]["scenarios"]["clean"]
    self.assertEqual(clean["skipped_tables"], {}, out)
    self.assertEqual((clean["tested"], clean["planned"]), (len(self.TABLES), len(self.TABLES)))
    self.assertEqual((code, result["verdict"]), (0, "PASS"), out)

  def test_rows_in_each_table_expose_an_unsafe_column(self) -> None:
    for table in self.TABLES:
      with self.subTest(table=table), tempfile.TemporaryDirectory() as td:
        code, result, out = _rehearse(
          Path(td), "postgres", self.BASE_SQL, f"ALTER TABLE {table} ADD COLUMN must_have text NOT NULL;\n", self.env,
        )
        self.assertEqual((code, result["receipt"]["db_code"]), (1, "23502"), out)

  def test_changed_table_without_rows_is_called_out(self) -> None:
    base = "CREATE TABLE locked (id int PRIMARY KEY CHECK (id < 0 AND id > 0));\nCREATE TABLE other (id int PRIMARY KEY);\n"
    with tempfile.TemporaryDirectory() as td:
      code, result, out = _rehearse(Path(td), "postgres", base, 'ALTER TABLE "locked" ADD COLUMN must_have text NOT NULL;\n', self.env)
    self.assertEqual((code, result["verdict"]), (0, "PARTIAL"), out)
    self.assertIn("TARGET_NOT_SEEDED", [f["rule"] for f in result["findings"]])
    self.assertRegex(out, r"::warning file=db/postgres/002_pr\.sql,line=1::.*locked")
    with tempfile.TemporaryDirectory() as td:
      _, result, out = _rehearse(Path(td), "postgres", base, "ALTER TABLE other ADD COLUMN note text;\n", self.env)
    self.assertNotIn("TARGET_NOT_SEEDED", [f["rule"] for f in result["findings"]], out)

  def test_files_that_need_one_transaction_get_one(self) -> None:
    # goose, Drizzle and others run each file in a transaction, and these statements rely on it.
    base = "CREATE TABLE users (id bigserial PRIMARY KEY, email text NOT NULL);\n"
    needs = {
      "lock": "LOCK TABLE users IN EXCLUSIVE MODE;\n",
      "temporary table": "CREATE TEMP TABLE plan ON COMMIT DROP AS SELECT id FROM users;\nSELECT count(*) FROM plan;\n",
    }
    for name, sql in needs.items():
      with self.subTest(case=name), tempfile.TemporaryDirectory() as td:
        code, result, out = _rehearse(Path(td), "postgres", base, sql + "ALTER TABLE users ADD COLUMN nick text;\n", self.env)
        self.assertEqual((code, result["verdict"]), (0, "PASS"), out)
    with tempfile.TemporaryDirectory() as td:
      sql = "-- LOCK TABLE is not needed here\nCREATE INDEX CONCURRENTLY users_email ON users (email);\n"
      code, result, out = _rehearse(Path(td), "postgres", base, sql, self.env)
      self.assertEqual((code, result["verdict"]), (0, "PASS"), out)

  def test_failure_messages_do_not_repeat_row_values(self) -> None:
    secret = "Jane-Doe-4111"
    base = (
      "CREATE TABLE people (id int PRIMARY KEY, ref text NOT NULL, born text NOT NULL, email text NOT NULL);\n"
      f"INSERT INTO people VALUES (1, '{secret}', '{secret}', '{secret}'), (2, '{secret}', '{secret}', '{secret}');\n"
    )
    changes = {
      "integer": "ALTER TABLE people ALTER COLUMN ref TYPE integer USING ref::integer;\n",
      "date": "ALTER TABLE people ALTER COLUMN born TYPE date USING born::date;\n",
      "enum": "CREATE TYPE kind AS ENUM ('a');\nALTER TABLE people ALTER COLUMN ref TYPE kind USING ref::kind;\n",
      "unique": "CREATE UNIQUE INDEX people_email ON people (email);\n",
      "check": "ALTER TABLE people ADD CONSTRAINT short_ref CHECK (length(ref) < 3);\n",
      "raise": "DO $$ BEGIN RAISE EXCEPTION 'bad row: %', (SELECT ref FROM people LIMIT 1); END $$;\n",
    }
    for name, sql in changes.items():
      with self.subTest(change=name), tempfile.TemporaryDirectory() as td:
        code, result, out = _rehearse(Path(td), "postgres", base, sql, self.env)
        self.assertEqual((code, result["verdict"]), (1, "FAIL_PR_SQL"), "expected a blocked run")
        self.assertFalse(secret in out or "4111" in out, f"{name}: a row value reached the log")
        self.assertFalse(td in out, f"{name}: a machine path reached the log")

  def test_one_table_rewrite_gives_one_warning(self) -> None:
    base = "CREATE TABLE orders (id bigserial PRIMARY KEY, total integer NOT NULL);\n"
    with tempfile.TemporaryDirectory() as td:
      code, result, out = _rehearse(Path(td), "postgres", base, "ALTER TABLE orders ALTER COLUMN total TYPE bigint;\n", self.env)
    rewrites = [f for f in result["findings"] if f["rule"] == "PG_TABLE_REWRITE"]
    self.assertEqual((code, len(rewrites)), (0, 1), out)
    self.assertIn("orders", rewrites[0]["message"])

  def test_rows_that_base_migrations_insert_count_as_existing_rows(self) -> None:
    base = "CREATE TABLE only_one (id int PRIMARY KEY CHECK (id = 1));\nINSERT INTO only_one VALUES (1);\n"
    with tempfile.TemporaryDirectory() as td:
      code, result, out = _rehearse(Path(td), "postgres", base, "ALTER TABLE only_one ADD COLUMN must_have text NOT NULL;\n", self.env)
    self.assertEqual((code, result["receipt"]["db_code"]), (1, "23502"), out)


class TestSqliteSeeding(unittest.TestCase):
  def test_folder_named_after_an_engine_decides_the_engine(self) -> None:
    # Many projects keep one folder per engine and reuse type names such as UUID or TIMESTAMP WITH TIME ZONE.
    base = "CREATE TABLE runs (id UUID PRIMARY KEY, body BLOB, at TIMESTAMP WITH TIME ZONE, meta JSONB);\n"
    with tempfile.TemporaryDirectory() as td:
      code, result, out = _rehearse(Path(td), "sqlite", base, "ALTER TABLE runs ADD COLUMN note TEXT;\n")
    self.assertEqual((code, result["verdict"], [c["engine"] for c in result["chains"]]), (0, "PASS", ["sqlite"]), out)

  def test_tables_that_reference_each_other_receive_rows(self) -> None:
    base = (
      "CREATE TABLE teams (id INTEGER PRIMARY KEY, owner_id INTEGER REFERENCES people (id));\n"
      "CREATE TABLE people (id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES teams (id));\n"
    )
    for table in ("teams", "people"):
      with self.subTest(table=table), tempfile.TemporaryDirectory() as td:
        code, result, out = _rehearse(Path(td), "sqlite", base, f"ALTER TABLE {table} ADD COLUMN must_have TEXT NOT NULL;\n")
        self.assertEqual((code, result["verdict"]), (1, "FAIL_PR_SQL"), out)

  def test_changed_table_without_rows_is_called_out(self) -> None:
    base = "CREATE TABLE locked (id INTEGER PRIMARY KEY CHECK (id < 0 AND id > 0));\nCREATE TABLE other (id INTEGER PRIMARY KEY);\n"
    with tempfile.TemporaryDirectory() as td:
      code, result, out = _rehearse(Path(td), "sqlite", base, "-- note\nALTER TABLE locked ADD COLUMN must_have TEXT NOT NULL;\n")
    self.assertEqual((code, result["verdict"]), (0, "PARTIAL"), out)
    self.assertRegex(out, r"::warning file=db/sqlite/002_pr\.sql,line=2::.*locked")


if __name__ == "__main__":
  unittest.main()

"""Ticket 02 acceptance, finite-matrix (I3), and Conditional PBT (P1-P6) suite."""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SMR_SCRIPT = REPO_ROOT / "rehearsal" / "smr.py"
if str(REPO_ROOT) not in sys.path:
  sys.path.insert(0, str(REPO_ROOT))

from rehearsal.smr import (  # noqa: E402
  build_migration_plan,
  format_check_output,
  slice_migration_section,
)


def _git(repo: Path, *args: str) -> str:
  proc = subprocess.run(
    ["git", "-C", str(repo), *args],
    check=True,
    capture_output=True,
    text=True,
  )
  return proc.stdout.strip()


def _init_temp_git_repo(tmp: Path, base_files: dict[str, str], pr_files: dict[str, str]) -> tuple[Path, str, str]:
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
  # Detach HEAD like Chainguard Checks /work.
  _git(repo, "checkout", "--detach", head_sha)
  return repo, base_sha, head_sha


def _run_cli(args: list[str], env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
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
  raise AssertionError(f"SMR_RECEIPT line missing from stdout:\n{stdout[-1500:]}")


def _extract_summary(stdout: str) -> str:
  lines = stdout.splitlines()
  start = lines.index("::sandbox-summary::")
  end = lines.index("::end-sandbox-summary::", start + 1)
  return "\n".join(lines[start + 1:end])


def _extract_annotations(stdout: str) -> list[str]:
  return [
    line for line in stdout.splitlines()
    if line.startswith(("::error", "::warning", "::notice"))
  ]


class TestTicket02ConcreteCapabilities(unittest.TestCase):
  """Role 1: Concrete end-to-end acceptance tests across public CLI seams."""

  def test_plan_isolates_roots_pairs_up_down_detects_collision_and_skips_lfs(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      lfs_pointer = (
        "version https://git-lfs.github.com/spec/v1\n"
        "oid sha256:4d7a214614ab2935c943f9e0ff69d22eadbb8f32b1258daaa5e2ca24d17e2393\n"
        "size 12345\n"
      )
      repo, base_sha, head_sha = _init_temp_git_repo(
        tmp,
        base_files={
          "svc_a/migrations/001_init.up.sql": "CREATE TABLE a (id INTEGER PRIMARY KEY);\n",
          "svc_a/migrations/001_init.down.sql": "DROP TABLE a;\n",
          "svc_b/migrations/001_init.sql": "CREATE TABLE b (id INTEGER PRIMARY KEY);\n",
          "svc_lfs/migrations/001_lfs.sql": lfs_pointer,
        },
        pr_files={
          "svc_a/migrations/002_add.up.sql": "ALTER TABLE a ADD COLUMN name TEXT;\n",
          "svc_a/migrations/002_add.down.sql": "ALTER TABLE a DROP COLUMN name;\n",
          "svc_b/migrations/002_one.sql": "ALTER TABLE b ADD COLUMN x TEXT;\n",
          "svc_b/migrations/002_two.sql": "ALTER TABLE b ADD COLUMN y TEXT;\n",
        },
      )
      cg_plan = tmp / "cg_plan.json"
      proc = _run_cli([
        "plan", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--layout", "directory", "--out", str(cg_plan),
      ])
      self.assertEqual(proc.returncode, 0, proc.stderr)
      plan_out = json.loads(cg_plan.read_text(encoding="utf-8"))
      self.assertEqual(plan_out["sqlite"], [{"name": "run"}])
      self.assertEqual(plan_out["postgres"], [])
      self.assertEqual(plan_out["status"], [])

      # Rehearse catches collision ONLY in svc_b (002_one vs 002_two), never across svc_a/svc_b or up/down.
      json_out = tmp / "receipt.json"
      rproc = _run_cli([
        "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--engine", "sqlite", "--work-dir", str(tmp / "work"), "--json-out", str(json_out),
      ])
      # Some tools allow equal versions, so a collision warns. It also says the files were not rehearsed.
      self.assertEqual(rproc.returncode, 0, rproc.stdout + rproc.stderr)
      full = json.loads(json_out.read_text(encoding="utf-8"))
      collisions = [f for f in full["findings"] if f["rule"] == "VERSION_COLLISION"]
      self.assertEqual(len(collisions), 1)
      self.assertEqual(collisions[0]["root"], "svc_b/migrations")
      warned = [a for a in _extract_annotations(rproc.stdout) if "Duplicate up migration version 2" in a]
      self.assertEqual(len(warned), 1)
      self.assertTrue(warned[0].startswith("::warning "), warned[0])
      self.assertIn("NOT rehearsed", warned[0])
      receipt = _extract_receipt(rproc.stdout)
      self.assertEqual((receipt["verdict"], receipt["roots_verified"], receipt["roots_unverified"]), ("PARTIAL", 1, 1))
      self.assertIn("VERSION_COLLISION", receipt["skipped_checks"])
      strict = _run_cli([
        "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--engine", "sqlite", "--work-dir", str(tmp / "work_strict"),
      ], env_extra={"SMR_STRICT": "1"})
      self.assertEqual(strict.returncode, 1, strict.stdout + strict.stderr)
      self.assertEqual(_extract_receipt(strict.stdout)["verdict"], "FAIL_PR_SQL")
      self.assertTrue(
        any(e["reason"] == "lfs_pointer" for e in full["excluded"]),
        f"Expected LFS pointer to be recorded as excluded: {full['excluded']}",
      )

  def _rehearse(
    self, tmp: Path, base: dict[str, str], pr: dict[str, str], env: dict[str, str] | None = None,
  ) -> tuple[int, dict, str]:
    repo, base_sha, head_sha = _init_temp_git_repo(tmp, base_files=base, pr_files=pr)
    proc = _run_cli([
      "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
      "--engine", "sqlite", "--work-dir", str(tmp / "work"),
    ], env_extra=env)
    return proc.returncode, _extract_receipt(proc.stdout), proc.stdout

  def test_date_named_folders_are_distinct_versions_in_date_order(self) -> None:
    # Diesel names folders 2024-01-02-094916_name, so the year alone is not the version.
    with tempfile.TemporaryDirectory() as td:
      code, receipt, out = self._rehearse(
        Path(td),
        base={
          "migrations/2024-01-02-094916_users/up.sql": "CREATE TABLE users (id INTEGER PRIMARY KEY);\n",
          "migrations/2024-01-02-094916_users/down.sql": "DROP TABLE users;\n",
        },
        pr={
          "migrations/2024-01-05-213000_nick/up.sql": "ALTER TABLE users ADD COLUMN nick TEXT;\n",
          "migrations/2024-01-05-213000_nick/down.sql": "ALTER TABLE users DROP COLUMN nick;\n",
          "migrations/2024-10-01-000000_rename/up.sql": "ALTER TABLE users RENAME COLUMN nick TO alias;\n",
          "migrations/2024-10-01-000000_rename/down.sql": "ALTER TABLE users RENAME COLUMN alias TO nick;\n",
        },
      )
      self.assertEqual((code, receipt["verdict"], receipt["pr_applied"]), (0, "PASS", 2), out)
      self.assertNotIn("VERSION_COLLISION", out)
    with tempfile.TemporaryDirectory() as td:
      code, receipt, out = self._rehearse(
        Path(td),
        base={"migrations/2024-01-02-094916_users/up.sql": "CREATE TABLE users (id INTEGER PRIMARY KEY);\n"},
        pr={
          "migrations/2024-01-05-213000_a/up.sql": "ALTER TABLE users ADD COLUMN a TEXT;\n",
          "migrations/2024-01-05-213000_b/up.sql": "ALTER TABLE users ADD COLUMN b TEXT;\n",
        },
      )
      self.assertIn("VERSION_COLLISION", receipt["skipped_checks"], out)

  def test_goose_and_sql_migrate_down_sections_do_not_run_on_the_way_up(self) -> None:
    for marker in ("+goose", "+migrate"):
      with self.subTest(marker=marker), tempfile.TemporaryDirectory() as td:
        def file(up: str, down: str) -> str:
          return f"-- {marker} Up\n{up}\n\n-- {marker} Down\n{down}\n"
        base = {"migrations/001_users.sql": file("CREATE TABLE users (id INTEGER PRIMARY KEY);", "DROP TABLE users;")}
        name = "migrations/002_status.sql"
        down = "ALTER TABLE users DROP COLUMN status;"
        code, receipt, out = self._rehearse(
          Path(td) / "bad", base, {name: file("ALTER TABLE users ADD COLUMN status TEXT NOT NULL;", down)},
        )
        self.assertEqual((code, receipt["verdict"], receipt["line"]), (1, "FAIL_PR_SQL", 2), out)
        code, receipt, out = self._rehearse(
          Path(td) / "good", base, {name: file("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'a';", down)},
        )
        self.assertEqual((code, receipt["verdict"]), (0, "PASS"), out)
        self.assertIn("phase=pr_down", out)

  def test_search_index_internals_are_not_user_rows(self) -> None:
    base = {"migrations/001_notes.sql": (
      "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL);\n"
      "CREATE TABLE notes_fts_log (id INTEGER PRIMARY KEY, note TEXT NOT NULL);\n"
      "CREATE VIRTUAL TABLE notes_fts USING fts5(body);\n"
    )}
    with tempfile.TemporaryDirectory() as td:
      code, _, out = self._rehearse(Path(td), base, {
        "migrations/002_reindex.sql": "DROP TABLE notes_fts;\nCREATE VIRTUAL TABLE notes_fts USING fts5(body, tokenize='trigram');\n",
      })
      self.assertEqual(code, 0, out)
      self.assertNotIn("SQLITE_DATA_LOSS", out)
    # A user table that only looks like part of the index is still protected.
    with tempfile.TemporaryDirectory() as td:
      code, _, out = self._rehearse(Path(td), base, {
        "migrations/002_rebuild.sql": "DROP TABLE notes_fts_log;\nCREATE TABLE notes_fts_log (id INTEGER PRIMARY KEY, note TEXT NOT NULL);\n",
      })
      self.assertEqual(code, 1, out)
      self.assertIn("in notes_fts_log", out)

  def test_migration_that_cannot_run_on_an_empty_database_is_unverified_not_failed(self) -> None:
    base = {"migrations/001_users.sql": "CREATE TABLE users (id INTEGER PRIMARY KEY);\n"}
    # The table comes from somewhere this folder does not show, so rows are not what broke it.
    missing = {"migrations/002_orders.sql": "ALTER TABLE orders ADD COLUMN note TEXT;\n"}
    with tempfile.TemporaryDirectory() as td:
      code, receipt, out = self._rehearse(Path(td), base, missing)
      self.assertEqual((code, receipt["verdict"], receipt["roots_verified"]), (0, "SKIP_BASE_SQL", 0), out)
      self.assertIn("UNVERIFIED (0 PR migrations replayed)", _extract_summary(out))
      warned = [a for a in _extract_annotations(out) if a.startswith("::warning file=migrations/002_orders.sql,line=1::")]
      self.assertEqual(len(warned), 1, out)
      self.assertIn("NOT rehearsed", warned[0])
    with tempfile.TemporaryDirectory() as td:
      code, _, out = self._rehearse(Path(td), base, missing, env={"SMR_STRICT": "1"})
      self.assertEqual(code, 1, out)
    # Every other failure on an empty database is the migration's own.
    with tempfile.TemporaryDirectory() as td:
      code, receipt, out = self._rehearse(Path(td), base, {"migrations/002_seed.sql": "INSERT INTO users VALUES (1), (1);\n"})
      self.assertEqual((code, receipt["verdict"]), (1, "FAIL_PR_SQL"), out)

  def test_other_database_engines_are_unsupported_not_sqlite(self) -> None:
    for folder in ("clickhouse", "cockroachdb", "duckdb"):
      with self.subTest(folder=folder), tempfile.TemporaryDirectory() as td:
        repo, base_sha, head_sha = _init_temp_git_repo(
          Path(td),
          base_files={f"db/{folder}/001_a.sql": "CREATE TABLE a (id INTEGER PRIMARY KEY);\n"},
          pr_files={f"db/{folder}/002_b.sql": "ALTER TABLE a ADD COLUMN b TEXT;\n"},
        )
        out = Path(td) / "plan.json"
        proc = _run_cli(["plan", "--repo", str(repo), "--base", base_sha, "--head", head_sha, "--layout", "directory", "--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plan = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual((plan["sqlite"], plan["postgres"], len(plan["status"])), ([], [], 1))

  def test_sqlite_empty_pass_clean_fail_fix_pass_and_dbmate_line_offset(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      base_sql = (
        "CREATE TABLE users (\n"
        "  id INTEGER PRIMARY KEY,\n"
        "  email TEXT NOT NULL UNIQUE\n"
        ");\n"
      )
      bad_dbmate_sql = (
        "-- header comment line 1\n"
        "-- migrate:up\n"
        "CREATE TRIGGER keep_semicolon AFTER INSERT ON users BEGIN\n"
        "  SELECT 'a;b';\n"
        "END;\n"
        "ALTER TABLE users ADD COLUMN status TEXT NOT NULL;\n"
        "\n"
        "-- migrate:down\n"
        "DROP TABLE users;\n"
      )
      repo, base_sha, head_sha = _init_temp_git_repo(
        tmp,
        base_files={"db/migrations/001_users.sql": base_sql},
        pr_files={"db/migrations/002_add_status.sql": bad_dbmate_sql},
      )
      json_out = tmp / "bad.json"
      proc = _run_cli([
        "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--engine", "sqlite", "--work-dir", str(tmp / "work1"), "--json-out", str(json_out),
      ])
      self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
      full = json.loads(json_out.read_text(encoding="utf-8"))
      chain = full["chains"][0]
      self.assertEqual(chain["scenarios"]["empty"]["status"], "PASS")
      self.assertEqual(chain["scenarios"]["clean"]["status"], "FAIL")
      # Line 6 in bad_dbmate_sql is the failing ALTER TABLE; line_offset must remap accurately.
      errs = [a for a in _extract_annotations(proc.stdout) if a.startswith("::error ")]
      self.assertTrue(errs, f"Expected ::error annotation in stdout:\n{proc.stdout}")
      self.assertIn("file=db/migrations/002_add_status.sql,line=6::", errs[0])
      self.assertIn("clean", errs[0].lower())
      # The database's own wording must name the same line as the annotation, not the line in the fed file.
      self.assertIn("near line 6:", errs[0])

      # Fix the SQL with a valid default and verify identical scenario now passes (and down did not execute on up).
      fixed_dbmate_sql = bad_dbmate_sql.replace(
        "ALTER TABLE users ADD COLUMN status TEXT NOT NULL;",
        "ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'active';",
      ).replace("DROP TABLE users;", "DROP TRIGGER keep_semicolon;\nALTER TABLE users DROP COLUMN status;")
      (repo / "db/migrations/002_add_status.sql").write_text(fixed_dbmate_sql, encoding="utf-8")
      _git(repo, "add", "-A")
      _git(repo, "commit", "-m", "fix status default")
      fixed_sha = _git(repo, "rev-parse", "HEAD")

      json_ok = tmp / "good.json"
      proc_ok = _run_cli([
        "rehearse", "--repo", str(repo), "--base", base_sha, "--head", fixed_sha,
        "--engine", "sqlite", "--work-dir", str(tmp / "work2"), "--json-out", str(json_ok),
      ])
      self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
      receipt = _extract_receipt(proc_ok.stdout)
      self.assertEqual(receipt["verdict"], "PASS")
      self.assertEqual(receipt["pr_applied"], 1)
      self.assertEqual(receipt["pr_expected"], 1)

  def test_sqlite_finite_matrix_i3_readback_pk_loss_and_up_down_split(self) -> None:
    """I3 finite exhaustion: 2x2x2 SQLite matrix + intentional DROP COLUMN + up->down data loss split."""
    base_fk = (
      "CREATE TABLE parents (id INTEGER PRIMARY KEY, label TEXT NOT NULL);\n"
      "CREATE TABLE children (\n"
      "  id INTEGER PRIMARY KEY,\n"
      "  parent_id INTEGER NOT NULL REFERENCES parents(id) ON DELETE CASCADE\n"
      ");\n"
    )
    base_trigger_drop = (
      base_fk
      + "CREATE TRIGGER drop_inserts BEFORE INSERT ON parents BEGIN SELECT RAISE(IGNORE); END;\n"
    )

    def make_rebuild(fk_off_before_begin: bool, copy_label: bool) -> str:
      cols_copy = "id, label" if copy_label else "id"
      prefix = "PRAGMA foreign_keys=OFF;\nBEGIN;\n" if fk_off_before_begin else "BEGIN;\nPRAGMA foreign_keys=OFF;\n"
      return (
        prefix
        + "CREATE TABLE parents_new (id INTEGER PRIMARY KEY, label TEXT);\n"
        + f"INSERT INTO parents_new ({cols_copy}) SELECT {cols_copy} FROM parents;\n"
        + "DROP TABLE parents;\n"
        + "ALTER TABLE parents_new RENAME TO parents;\n"
        + "COMMIT;\n"
        + "PRAGMA foreign_keys=ON;\n"
      )

    for fk_off in (False, True):
      for copy_label in (True, False):
        for drop_trigger in (False, True):
          with self.subTest(fk_off=fk_off, copy_label=copy_label, drop_trigger=drop_trigger):
            with tempfile.TemporaryDirectory() as td:
              tmp = Path(td)
              repo, base_sha, head_sha = _init_temp_git_repo(
                tmp,
                base_files={"migrations/001_init.sql": base_trigger_drop if drop_trigger else base_fk},
                pr_files={"migrations/002_rebuild.sql": make_rebuild(fk_off, copy_label)},
              )
              json_out = tmp / "out.json"
              proc = _run_cli([
                "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
                "--engine", "sqlite", "--work-dir", str(tmp / "w"), "--json-out", str(json_out),
              ])
              full = json.loads(json_out.read_text(encoding="utf-8"))
              chain = full["chains"][0]
              if drop_trigger:
                # Trigger ignored inserts -> actual_rows == 0 -> SKIP_SEED, never fake tested.
                self.assertEqual(chain["scenarios"]["clean"]["status"], "SKIP_SEED")
                self.assertEqual(chain["scenarios"]["clean"]["reason"], "TRIGGER_ROW_MISMATCH")
              elif not fk_off:
                # foreign_keys=OFF inside BEGIN is ignored -> DROP TABLE parents cascades & wipes children.
                self.assertEqual(proc.returncode, 1)
                self.assertTrue(
                  any(f["rule"] == "SQLITE_DATA_LOSS" and f["detail_kind"] == "rows_lost" for f in full["findings"]),
                  f"Expected rows_lost finding: {full['findings']}",
                )
              elif not copy_label:
                # FK off preserved rows, but omitting label nullified retained non-null column values.
                self.assertEqual(proc.returncode, 1)
                self.assertTrue(
                  any(f["rule"] == "SQLITE_DATA_LOSS" and f["detail_kind"] == "column_nullified" for f in full["findings"]),
                  f"Expected column_nullified finding: {full['findings']}",
                )
              else:
                # FK off before BEGIN + full column copy -> zero data loss.
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    # Intentional DROP COLUMN must NOT be misclassified as silent column_nullified, and up->down splits schema vs data.
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      repo, base_sha, head_sha = _init_temp_git_repo(
        tmp,
        base_files={"migrations/001_init.up.sql": "CREATE TABLE accounts (id INTEGER PRIMARY KEY, old_name TEXT);\n"},
        pr_files={
          "migrations/002_drop_old.up.sql": "ALTER TABLE accounts DROP COLUMN old_name;\n",
          "migrations/002_drop_old.down.sql": "ALTER TABLE accounts ADD COLUMN old_name TEXT;\n",
        },
      )
      json_out = tmp / "drop.json"
      proc = _run_cli([
        "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--engine", "sqlite", "--work-dir", str(tmp / "w"), "--json-out", str(json_out),
      ])
      self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
      full = json.loads(json_out.read_text(encoding="utf-8"))
      self.assertFalse(any(f["rule"] == "SQLITE_DATA_LOSS" for f in full["findings"]))
      ud = full["chains"][0]["up_down"]
      self.assertEqual(ud["status"], "PASS")
      self.assertTrue(ud["schema_restored"])
      self.assertFalse(ud["seed_data_restored"])

    # Broken down migration MUST block with exit 1.
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      repo, base_sha, head_sha = _init_temp_git_repo(
        tmp,
        base_files={"migrations/001_init.up.sql": "CREATE TABLE t (id INTEGER PRIMARY KEY);\n"},
        pr_files={
          "migrations/002_add.up.sql": "ALTER TABLE t ADD COLUMN c TEXT;\n",
          "migrations/002_add.down.sql": "ALTER TABLE nonexistent_table DROP COLUMN c;\n",
        },
      )
      proc = _run_cli([
        "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--engine", "sqlite", "--work-dir", str(tmp / "w"),
      ])
      self.assertEqual(proc.returncode, 1)

  def test_base_failure_unverified_isolation_begin_end_and_no_masking(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      repo, base_sha, head_sha = _init_temp_git_repo(
        tmp,
        base_files={
          "a_broken/migrations/001_init.sql": "CREATE TABLE bad_syntax (id INTEGER PRIMARY KEY;\n",
          "b_good/migrations/001_init.sql": "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);\n",
        },
        pr_files={
          "a_broken/migrations/002_pr.sql": "ALTER TABLE bad_syntax ADD COLUMN x TEXT;\n",
          "b_good/migrations/002_pr.sql": "ALTER TABLE users ADD COLUMN role TEXT NOT NULL;\n",
        },
      )
      proc = _run_cli([
        "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
        "--engine", "sqlite", "--work-dir", str(tmp / "w"),
      ])
      # Root a fails base (SKIP_BASE_SQL) while root b fails PR -> exit MUST remain 1 and BEGIN/END present.
      self.assertEqual(proc.returncode, 1)
      self.assertIn("BEGIN engine=sqlite", proc.stdout)
      self.assertIn("END rc=", proc.stdout)
      summary = _extract_summary(proc.stdout)
      self.assertIn("a_broken/migrations", summary)
      self.assertIn("b_good/migrations", summary)

      # Single broken base root alone exits 0 with UNVERIFIED and pr_applied=0.
      repo2, b2, h2 = _init_temp_git_repo(
        tmp / "sub2",
        base_files={"migrations/001_init.sql": "CREATE TABLE broken (id INT;\n"},
        pr_files={"migrations/002_pr.sql": "ALTER TABLE broken ADD COLUMN x TEXT;\n"},
      )
      proc2 = _run_cli([
        "rehearse", "--repo", str(repo2), "--base", b2, "--head", h2,
        "--engine", "sqlite", "--work-dir", str(tmp / "w2"),
      ])
      self.assertEqual(proc2.returncode, 0)
      receipt2 = _extract_receipt(proc2.stdout)
      self.assertEqual(receipt2["verdict"], "SKIP_BASE_SQL")
      self.assertEqual(receipt2["pr_applied"], 0)
      self.assertIn("UNVERIFIED", _extract_summary(proc2.stdout))

  def test_zero_sql_skip_no_sql_and_dirty_warning_vs_strict(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      repo_empty, b0, h0 = _init_temp_git_repo(
        tmp / "empty",
        base_files={"README.md": "hello\n"},
        pr_files={"README.md": "hello world\n"},
      )
      proc0 = _run_cli([
        "rehearse", "--repo", str(repo_empty), "--base", b0, "--head", h0,
        "--engine", "status", "--work-dir", str(tmp / "w0"),
      ])
      self.assertEqual(proc0.returncode, 0)
      self.assertEqual(_extract_receipt(proc0.stdout)["verdict"], "SKIP_NO_SQL")

      # UNIQUE index over nullable/duplicate-prone existing column passes empty & clean, fails dirty ONLY.
      repo_d, bd, hd = _init_temp_git_repo(
        tmp / "dirty",
        base_files={"migrations/001_init.sql": "CREATE TABLE members (id INTEGER PRIMARY KEY, nick TEXT);\n"},
        pr_files={"migrations/002_uniq.sql": "CREATE UNIQUE INDEX idx_members_nick ON members(nick);\n"},
      )
      proc_warn = _run_cli([
        "rehearse", "--repo", str(repo_d), "--base", bd, "--head", hd,
        "--engine", "sqlite", "--work-dir", str(tmp / "wd1"),
      ])
      self.assertEqual(proc_warn.returncode, 0, proc_warn.stdout + proc_warn.stderr)
      warns = [a for a in _extract_annotations(proc_warn.stdout) if a.startswith("::warning ")]
      self.assertTrue(warns, f"Expected ::warning for dirty-only UNIQUE failure:\n{proc_warn.stdout}")

      proc_strict = _run_cli(
        [
          "rehearse", "--repo", str(repo_d), "--base", bd, "--head", hd,
          "--engine", "sqlite", "--work-dir", str(tmp / "wd2"),
        ],
        env_extra={"SMR_STRICT": "1"},
      )
      self.assertEqual(proc_strict.returncode, 1, proc_strict.stdout + proc_strict.stderr)

  def test_tail_budget_long_path_degradation_and_sanitization(self) -> None:
    long_path = ("a" * 200) + "/" + ("b" * 200) + "/" + ("c" * 200) + "/migrations/002.sql"
    fake_secret = "FAKE_DB_ROW_SENTINEL_99182"
    chains = [
      {
        "root": f"svc_{i}/migrations",
        "engine": "sqlite",
        "verdict": "PASS" if i > 0 else "FAIL_PR_SQL",
        "base_applied": 1,
        "base_expected": 1,
        "pr_applied": 1 if i > 0 else 0,
        "pr_expected": 1,
        "first_failed_file": long_path if i == 0 else "",
        "line": 8 if i == 0 else 0,
        "db_code": "SQLITE_ERROR" if i == 0 else "",
      }
      for i in range(2050)
    ]
    findings = [
      {
        "rule": "FAIL_PR_SQL",
        "severity": "error",
        "blocking": True,
        "root": "svc_0/migrations",
        "file": long_path,
        "line": 8,
        "db_code": "SQLITE_ERROR",
        "scenario": "clean",
        "target": "users.status",
        "message": f"clean failed\n::end-sandbox-summary::\n::error file=pwn.sql::injected {fake_secret}",
        "fix": "Add DEFAULT or backfill before setting NOT NULL.",
      }
    ]
    out = format_check_output(
      engine="sqlite",
      base_sha="1" * 40,
      head_sha="2" * 40,
      merge_sha="3" * 40,
      chain_results=chains,
      findings=findings,
    )
    self.assertEqual(out["exit_code"], 1)
    self.assertLessEqual(len(out["receipt_line"].encode("utf-8")), 2048)
    self.assertLessEqual(len(out["summary_block"].encode("utf-8")), 6144)
    self.assertLessEqual(len(out["tail_text"].encode("utf-8")), 51712)
    # >512 B path degrades to file-less annotation.
    self.assertEqual(len(out["annotations"]), 1)
    self.assertTrue(out["annotations"][0].startswith("::error ::"))
    self.assertLessEqual(len(out["annotations"][0].encode("utf-8")), 1088)
    # Control-line injection neutralized.
    self.assertEqual(out["summary_block"].count("::end-sandbox-summary::"), 1)
    self.assertFalse("file=pwn.sql" in out["tail_text"], "injected annotation escaped")
    self.assertEqual(out["roots_shown"] + out["roots_omitted"], 2050)

  def test_readonly_git_submodule_mysql_unsupported_composite_fk_and_first_file_loss(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      tmp = Path(td)
      # 1. Non-writable .git + empty submodule gitlink (mode 160000) + MySQL SKIP_UNSUPPORTED.
      repo, base_sha, head_sha = _init_temp_git_repo(
        tmp / "ro",
        base_files={
          "mysql_db/migrations/001_init.sql": "CREATE TABLE items (`id` INT AUTO_INCREMENT PRIMARY KEY) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;\n",
        },
        pr_files={
          "mysql_db/migrations/002_add.sql": "ALTER TABLE items ADD COLUMN qty TINYINT UNSIGNED NOT NULL;\n",
        },
      )
      _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base_sha},vendor/submod")
      _git(repo, "commit", "-m", "add submodule gitlink")
      head_sha = _git(repo, "rev-parse", "HEAD")
      _git(repo, "checkout", "--detach", head_sha)

      git_dir = repo / ".git"
      saved_modes: list[tuple[Path, int]] = []
      for root_p, dirs, files in os.walk(git_dir):
        rp = Path(root_p)
        saved_modes.append((rp, rp.stat().st_mode))
        for fn in files:
          fp = rp / fn
          saved_modes.append((fp, fp.stat().st_mode))
      try:
        for p, mode in reversed(saved_modes):
          os.chmod(p, mode & ~0o222)
        cg_plan = tmp / "ro_plan.json"
        pproc = _run_cli([
          "plan", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
          "--layout", "directory", "--out", str(cg_plan),
        ])
        self.assertEqual(pproc.returncode, 0, pproc.stderr)
        self.assertEqual(json.loads(cg_plan.read_text(encoding="utf-8"))["status"], [{"name": "run"}])

        json_ro = tmp / "ro_receipt.json"
        rproc = _run_cli([
          "rehearse", "--repo", str(repo), "--base", base_sha, "--head", head_sha,
          "--engine", "status", "--work-dir", str(tmp / "wro"), "--json-out", str(json_ro),
        ])
        self.assertEqual(rproc.returncode, 0, rproc.stdout + rproc.stderr)
        self.assertEqual(_extract_receipt(rproc.stdout)["verdict"], "SKIP_UNSUPPORTED")
        full_ro = json.loads(json_ro.read_text(encoding="utf-8"))
        self.assertTrue(any(e["reason"] == "submodule" for e in full_ro["excluded"]))
      finally:
        for p, mode in saved_modes:
          os.chmod(p, mode)

      # 2. Composite FK trigger nullifying one FK col must fail tuple readback as FK_TUPLE.
      comp_base = (
        "CREATE TABLE tenants (org_id INTEGER NOT NULL, dept_id INTEGER NOT NULL, PRIMARY KEY (org_id, dept_id));\n"
        "CREATE TABLE docs (\n"
        "  id INTEGER PRIMARY KEY,\n"
        "  org_id INTEGER,\n"
        "  dept_id INTEGER,\n"
        "  FOREIGN KEY (org_id, dept_id) REFERENCES tenants(org_id, dept_id)\n"
        ");\n"
        "CREATE TRIGGER corrupt_fk AFTER INSERT ON docs BEGIN UPDATE docs SET dept_id = NULL WHERE id = NEW.id; END;\n"
      )
      repo_fk, bfk, hfk = _init_temp_git_repo(
        tmp / "cfk",
        base_files={"migrations/001_init.sql": comp_base},
        pr_files={"migrations/002_add.sql": "ALTER TABLE docs ADD COLUMN title TEXT;\n"},
      )
      json_fk = tmp / "cfk.json"
      pfk = _run_cli([
        "rehearse", "--repo", str(repo_fk), "--base", bfk, "--head", hfk,
        "--engine", "sqlite", "--work-dir", str(tmp / "wfk"), "--json-out", str(json_fk),
      ])
      self.assertEqual(pfk.returncode, 0, pfk.stdout + pfk.stderr)
      full_fk = json.loads(json_fk.read_text(encoding="utf-8"))
      self.assertEqual(full_fk["chains"][0]["verdict"], "PARTIAL")
      self.assertEqual(full_fk["chains"][0]["scenarios"]["clean"]["skipped_tables"].get("docs"), "FK_TUPLE")

      # 3. Multi-file PR: loss in 002_bad.sql followed by 003_ok.sql attributes finding to 002_bad.sql.
      repo_mf, bmf, hmf = _init_temp_git_repo(
        tmp / "mf",
        base_files={"migrations/001_init.sql": "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL);\n"},
        pr_files={
          "migrations/002_bad.sql": (
            "PRAGMA foreign_keys=OFF;\nBEGIN;\n"
            "CREATE TABLE notes_new (id INTEGER PRIMARY KEY, body TEXT);\n"
            "INSERT INTO notes_new (id) SELECT id FROM notes;\n"
            "DROP TABLE notes;\nALTER TABLE notes_new RENAME TO notes;\nCOMMIT;\n"
          ),
          "migrations/003_ok.sql": "CREATE INDEX idx_notes_id ON notes(id);\n",
        },
      )
      json_mf = tmp / "mf.json"
      pmf = _run_cli([
        "rehearse", "--repo", str(repo_mf), "--base", bmf, "--head", hmf,
        "--engine", "sqlite", "--work-dir", str(tmp / "wmf"), "--json-out", str(json_mf),
      ])
      self.assertEqual(pmf.returncode, 1)
      loss_mf = [f for f in json.loads(json_mf.read_text(encoding="utf-8"))["findings"] if f["rule"] == "SQLITE_DATA_LOSS"]
      self.assertEqual(len(loss_mf), 1)
      self.assertEqual(loss_mf[0]["file"], "migrations/002_bad.sql")

  def test_blind_verifier_counterexample_regressions(self) -> None:
    """Formal regressions for the 4 counterexamples caught by blind verification."""
    # 1. I1: Same directory containing distinct explicit Postgres and SQLite files must NOT collide.
    mixed_contents = {
      "db/001_pg.sql": "CREATE TABLE t(id BIGSERIAL PRIMARY KEY);\n",
      "db/001_sqlite.sql": "PRAGMA foreign_keys=OFF;\nCREATE TABLE t(id INTEGER PRIMARY KEY);\n",
    }
    plan_mixed = build_migration_plan(
      [],
      ["db/001_pg.sql", "db/001_sqlite.sql"],
      lambda _rev, p: mixed_contents.get(p),
    )
    self.assertEqual(plan_mixed["collisions"], [])
    self.assertEqual(
      {(c["root"], c["engine"]) for c in plan_mixed["chains"]},
      {("db", "postgres"), ("db", "sqlite")},
    )
    # Neutral base SQL + explicit PG PR SQL in the same dir stays one Postgres chain.
    pg_neutral_contents = {
      "pg_app/001_init.sql": "CREATE TABLE users (id INTEGER PRIMARY KEY);\n",
      "pg_app/002_add.sql": "ALTER TABLE users ADD COLUMN created_at TIMESTAMPTZ;\n",
    }
    plan_pg_neutral = build_migration_plan(
      ["pg_app/001_init.sql"],
      ["pg_app/001_init.sql", "pg_app/002_add.sql"],
      lambda _rev, p: pg_neutral_contents.get(p),
    )
    self.assertEqual(len(plan_pg_neutral["chains"]), 1)
    self.assertEqual(plan_pg_neutral["chains"][0]["engine"], "postgres")
    self.assertEqual(len(plan_pg_neutral["chains"][0]["base_up"]), 1)
    self.assertEqual(len(plan_pg_neutral["chains"][0]["pr_up"]), 1)

    # 2. I1: Inline -- migrate:down colliding with a separate .down.sql for the same version.
    down_col_contents = {
      "db/sqlite/001_a.sql": "-- migrate:up\nCREATE TABLE t(id);\n-- migrate:down\nDROP TABLE t;\n",
      "db/sqlite/001_b.down.sql": "DROP TABLE t;\n",
    }
    plan_down_col = build_migration_plan(
      [],
      ["db/sqlite/001_a.sql", "db/sqlite/001_b.down.sql"],
      lambda _rev, p: down_col_contents.get(p),
    )
    self.assertEqual(
      plan_down_col["collisions"],
      [{
        "root": "db/sqlite",
        "engine": "sqlite",
        "version": 1,
        "direction": "down",
        "paths": ["db/sqlite/001_a.sql", "db/sqlite/001_b.down.sql"],
      }],
    )
    self.assertEqual(plan_down_col["chains"][0]["pr_down"], [])

    # 3. I2: Single or many multibyte skipped_checks must NEVER push receipt over 2,048 B.
    out_skip = format_check_output(
      engine="sqlite",
      base_sha="a" * 40,
      head_sha="b" * 40,
      merge_sha="c" * 40,
      chain_results=[{"root": "db", "verdict": "PARTIAL", "skipped_checks": ["測" * 600]}],
      findings=[],
      skipped_checks=["字" * 524, *(["中" * 300] * 20)],
    )
    self.assertLessEqual(len(out_skip["receipt_line"].encode("utf-8")), 2048)
    parsed_r = json.loads(out_skip["receipt_line"][len("SMR_RECEIPT "):])
    self.assertEqual(parsed_r["verdict"], "PARTIAL")

    # 4. I2: Unicode control chars, line separators, and Cs surrogates MUST degrade cleanly to UTF-8 single-line annotations.
    bad_paths = [
      f"a{bad_char}b.sql"
      for bad_char in ("\u0085", "\u009f", "\u2028", "\u2029", "\u202e", "\ud800")
    ] + [os.fsdecode(b"a\xffb.sql")]
    for bad_path in bad_paths:
      out_u = format_check_output(
        engine="sqlite",
        base_sha="a" * 40,
        head_sha="b" * 40,
        merge_sha="c" * 40,
        chain_results=[],
        findings=[{"file": bad_path, "message": "problem \ud800 end", "line": 1, "blocking": False}],
        skipped_checks=["skip_\udcff"],
      )
      self.assertEqual(len(out_u["annotations"]), 1)
      ann = out_u["annotations"][0]
      self.assertTrue(ann.startswith("::warning ::"), f"Expected file-less degradation for {bad_path!r}: {ann!r}")
      self.assertEqual(len(ann.splitlines()), 1, f"Annotation split into multiple lines for {bad_path!r}: {ann!r}")
      # Must encode cleanly to UTF-8 with no surrogates left anywhere in tail output.
      out_u["tail_text"].encode("utf-8")
    # Positive control: exact 512 B safe ASCII path retains file=, 513 B degrades.
    p512 = ("a" * 508) + ".sql"
    p513 = ("a" * 509) + ".sql"
    o512 = format_check_output(engine="sqlite", base_sha="a" * 40, head_sha="b" * 40, merge_sha="c" * 40, chain_results=[], findings=[{"file": p512, "message": "ok", "line": 1, "blocking": False}])
    o513 = format_check_output(engine="sqlite", base_sha="a" * 40, head_sha="b" * 40, merge_sha="c" * 40, chain_results=[], findings=[{"file": p513, "message": "ok", "line": 1, "blocking": False}])
    self.assertTrue(o512["annotations"][0].startswith(f"::warning file={p512},line=1::"))
    self.assertTrue(o513["annotations"][0].startswith("::warning ::"))


def _oracle_i1(base_files: list[str], head_files: list[str]) -> dict:
  """Independent brute-force set/group oracle for MigrationPlan I1."""
  pat = re.compile(r"^(?P<root>.+?)/(?P<ver>\d+)[_.-](?P<rest>.+?)(?P<dir>\.(?:up|down))?\.sql$")
  head_groups: dict[tuple[str, int, str], list[str]] = {}
  base_set = set(base_files)
  for path in head_files:
    m = pat.match(path)
    if not m:
      continue
    root = m.group("root")
    ver = int(m.group("ver"))
    d = "down" if m.group("dir") == ".down" else "up"
    head_groups.setdefault((root, ver, d), []).append(path)
  collisions = set()
  for (root, ver, d), paths in head_groups.items():
    if len(paths) >= 2 and any(p not in base_set for p in paths):
      collisions.add((root, ver, d))
  return {"collisions": collisions}


def _check_i1_properties(base_files: list[str], head_files: list[str], plan: dict, oracle: dict) -> tuple[bool, bool, bool]:
  plan_collisions = {(c["root"], c["version"], c["direction"]) for c in plan["collisions"]}
  # P1: No cross-root collision.
  p1 = all(c["root"] == c["paths"][0].rsplit("/", 1)[0] and all(p.startswith(c["root"] + "/") for p in c["paths"]) for c in plan["collisions"])
  # P2: up/down never collide and down order is strict reverse of PR up versions.
  p2 = all(not (c["direction"] == "pair") for c in plan["collisions"])
  for chain in plan["chains"]:
    pr_up_vers = [m["version"] for m in chain["pr_up"] if m["version"] in {d["version"] for d in chain["pr_down"]}]
    down_vers = [m["version"] for m in chain["pr_down"]]
    if down_vers != list(reversed(pr_up_vers)):
      p2 = False
  # P3: Collision set equals independent brute-force oracle.
  p3 = plan_collisions == oracle["collisions"]
  return p1, p2, p3


def _check_i2_properties(chains: list[dict], findings: list[dict], out: dict) -> tuple[bool, bool, bool]:
  # P4: Monotonic exit code.
  has_blocking = any(f.get("blocking") for f in findings) or any(
    c["verdict"] in ("FAIL_PR_SQL", "ERROR_RUNNER", "ERROR_SERVICE") for c in chains
  )
  expected_exit = 1 if has_blocking else 0
  p4 = out["exit_code"] == expected_exit
  # P5: Tail budgets, count conservation, earliest blocking root cause preserved.
  p5 = (
    len(out["annotations"]) <= 40
    and all(len(a.encode("utf-8")) <= 1088 for a in out["annotations"])
    and all(len(a.split("::", 2)[-1].encode("utf-8")) <= 512 for a in out["annotations"])
    and len(out["summary_block"].encode("utf-8")) <= 6144
    and len(out["receipt_line"].encode("utf-8")) <= 2048
    and len(out["tail_text"].encode("utf-8")) <= 51712
    and out["annotations_emitted"] + out["annotations_omitted"] == out["unique_findings"]
    and out["roots_shown"] + out["roots_omitted"] == len(chains)
  )
  # P6: No injected control lines or Unicode control/line-sep chars inside annotations or summary.
  summary_lines = out["summary_block"].splitlines()
  inner_summary = summary_lines[1:-1] if len(summary_lines) >= 2 else summary_lines
  def _has_ctrl(s: str) -> bool:
    return any(unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp") for ch in s)
  p6 = (
    all(len(a.splitlines()) <= 1 and not _has_ctrl(a) for a in out["annotations"])
    and all(not _has_ctrl(ln) and not ln.startswith(("::error", "::warning", "::notice", "::sandbox-summary::", "::end-sandbox-summary::")) for ln in inner_summary)
  )
  return p4, p5, p6


class TestTicket02ConditionalPBT(unittest.TestCase):
  """Roles 2 & 3: Conditional PBT P1-P6 with Independent Oracles, Witnesses, and Calibration."""

  def test_p1_p2_p3_migration_plan_properties_and_permutation_invariance(self) -> None:
    rng = random.Random(20261227)
    collision_witness = 0
    paired_down_witness = 0
    multi_root_witness = 0

    for trial in range(120):
      num_roots = rng.randint(1, 4)
      roots = [f"svc{i}/migrations" for i in range(num_roots)]
      base_files: list[str] = []
      head_files: list[str] = []
      for r in roots:
        base_n = rng.randint(1, 3)
        for v in range(1, base_n + 1):
          p = f"{r}/{v:03d}_base.up.sql"
          base_files.append(p)
          head_files.append(p)
        pr_n = rng.randint(1, 3)
        for offset in range(pr_n):
          v = base_n + 1 + offset
          up_p = f"{r}/{v:03d}_pr.up.sql"
          head_files.append(up_p)
          if rng.random() < 0.6:
            head_files.append(f"{r}/{v:03d}_pr.down.sql")
            paired_down_witness += 1
          if rng.random() < 0.35:
            head_files.append(f"{r}/{v:03d}_collide.up.sql")
            collision_witness += 1
      if num_roots >= 2:
        multi_root_witness += 1

      content_loader = lambda _rev, _p: "CREATE TABLE t (id INTEGER PRIMARY KEY);\n"
      plan1 = build_migration_plan(base_files, head_files, content_loader)
      oracle = _oracle_i1(base_files, head_files)
      p1, p2, p3 = _check_i1_properties(base_files, head_files, plan1, oracle)
      self.assertTrue(p1 and p2 and p3, f"trial={trial} failed: p1={p1} p2={p2} p3={p3}")

      # Permutation invariance (P3): shuffle inputs and verify identical plan & collisions.
      b_shuf = list(base_files)
      h_shuf = list(head_files)
      rng.shuffle(b_shuf)
      rng.shuffle(h_shuf)
      plan2 = build_migration_plan(b_shuf, h_shuf, content_loader)
      self.assertEqual(plan1["chains"], plan2["chains"])
      self.assertEqual(plan1["collisions"], plan2["collisions"])

    # Reachability witnesses checked after batch.
    self.assertGreater(collision_witness, 0)
    self.assertGreater(paired_down_witness, 0)
    self.assertGreater(multi_root_witness, 0)

  def test_p4_p5_p6_output_formatter_properties_and_verdict_truth_table(self) -> None:
    verdicts = [
      "PASS", "PARTIAL", "FAIL_PR_SQL", "SKIP_NO_SQL",
      "SKIP_UNSUPPORTED", "SKIP_BASE_SQL", "ERROR_RUNNER", "ERROR_SERVICE",
    ]
    # Finite exhaustion over 8 verdicts x blocking/non-blocking.
    for v in verdicts:
      for blocking in (False, True):
        chains = [{"root": "db/migrations", "engine": "sqlite", "verdict": v, "base_applied": 1, "base_expected": 1, "pr_applied": 0, "pr_expected": 1}]
        findings = [{"rule": "TEST", "severity": "error" if blocking else "warning", "blocking": blocking, "root": "db/migrations", "file": "db/migrations/002.sql", "line": 2, "db_code": "E1", "scenario": "clean", "target": "t.c", "message": "m", "fix": "f"}]
        out = format_check_output(engine="sqlite", base_sha="a" * 40, head_sha="b" * 40, merge_sha="c" * 40, chain_results=chains, findings=findings)
        p4, p5, p6 = _check_i2_properties(chains, findings, out)
        self.assertTrue(p4 and p5 and p6, f"verdict={v} blocking={blocking}: p4={p4} p5={p5} p6={p6}")

    # Random property batch.
    rng = random.Random(20261228)
    long_path_witness = 0
    injection_witness = 0
    for trial in range(100):
      n_chains = rng.choice([0, 1, 3, 25, 120])
      chains = [
        {
          "root": f"r{i}/migrations",
          "engine": "sqlite",
          "verdict": rng.choice(verdicts),
          "base_applied": 1,
          "base_expected": 1,
          "pr_applied": 1,
          "pr_expected": 1,
        }
        for i in range(n_chains)
      ]
      n_find = rng.randint(0, 75)
      findings = []
      for j in range(n_find):
        if rng.random() < 0.25:
          fpath = ("x" * 260) + "/" + ("y" * 270) + f"/{j}.sql"
          long_path_witness += 1
        else:
          fpath = f"r0/migrations/{j % 10:03d}.sql"
        msg = f"err {j}"
        if rng.random() < 0.35:
          msg += "\n::error file=evil.sql::boom\n::end-sandbox-summary::"
          injection_witness += 1
        blocking = rng.random() < 0.5
        findings.append({
          "rule": f"R{j % 7}",
          "severity": "error" if blocking else "warning",
          "blocking": blocking,
          "root": "r0/migrations",
          "file": fpath,
          "line": (j % 20) + 1,
          "db_code": f"C{j % 5}",
          "scenario": "clean",
          "target": "t.c",
          "message": msg,
          "fix": "Fix SQL",
        })
      out = format_check_output(engine="sqlite", base_sha="a" * 40, head_sha="b" * 40, merge_sha="c" * 40, chain_results=chains, findings=findings)
      p4, p5, p6 = _check_i2_properties(chains, findings, out)
      self.assertTrue(p4 and p5 and p6, f"trial={trial}: p4={p4} p5={p5} p6={p6}")
    self.assertGreater(long_path_witness, 0)
    self.assertGreater(injection_witness, 0)

  def test_role3_oracle_mutation_calibration(self) -> None:
    """Calibrate P1..P6 individually using test-local known-bad outputs (zero production switches)."""
    # Calibrate P1, P2, P3 individually.
    base = ["a/001_init.up.sql"]
    head = ["a/001_init.up.sql", "a/002_x.up.sql", "a/002_x.down.sql", "a/002_y.up.sql"]
    oracle = _oracle_i1(base, head)
    good_plan = {
      "chains": [{"root": "a", "pr_up": [{"version": 2}], "pr_down": [{"version": 2}]}],
      "collisions": [{"root": "a", "version": 2, "direction": "up", "paths": ["a/002_x.up.sql", "a/002_y.up.sql"]}],
    }
    self.assertEqual(_check_i1_properties(base, head, good_plan, oracle), (True, True, True))

    bad_p1 = {**good_plan, "collisions": [{"root": "a", "version": 2, "direction": "up", "paths": ["a/002_x.up.sql", "b/002_y.up.sql"]}]}
    self.assertEqual(_check_i1_properties(base, head, bad_p1, oracle)[0], False)

    bad_p2 = {**good_plan, "chains": [{"root": "a", "pr_up": [{"version": 2}, {"version": 3}], "pr_down": [{"version": 2}, {"version": 3}]}]}
    self.assertEqual(_check_i1_properties(base, head, bad_p2, oracle)[1], False)

    bad_p3 = {**good_plan, "collisions": []}
    self.assertEqual(_check_i1_properties(base, head, bad_p3, oracle)[2], False)

    # Calibrate P4, P5, P6 individually.
    chains = [{"root": "r0", "engine": "sqlite", "verdict": "FAIL_PR_SQL"}]
    findings = [{"rule": "R", "blocking": True}]
    good_out = {
      "exit_code": 1,
      "annotations": ["::error file=r0/002.sql,line=1::msg"],
      "annotations_emitted": 1,
      "annotations_omitted": 0,
      "unique_findings": 1,
      "roots_shown": 1,
      "roots_omitted": 0,
      "summary_block": "::sandbox-summary::\nok\n::end-sandbox-summary::",
      "receipt_line": "SMR_RECEIPT {}",
      "tail_text": "::error file=r0/002.sql,line=1::msg\n::sandbox-summary::\nok\n::end-sandbox-summary::\nSMR_RECEIPT {}",
    }
    self.assertEqual(_check_i2_properties(chains, findings, good_out), (True, True, True))
    self.assertEqual(_check_i2_properties(chains, findings, {**good_out, "exit_code": 0})[0], False)
    self.assertEqual(_check_i2_properties(chains, findings, {**good_out, "roots_omitted": 5})[1], False)
    self.assertEqual(_check_i2_properties(chains, findings, {**good_out, "summary_block": "::sandbox-summary::\n::error ::bad\n::end-sandbox-summary::"})[2], False)


if __name__ == "__main__":
  unittest.main()

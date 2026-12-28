"""Ticket 04 acceptance suite: replay-data builder parity, static-page honesty, and rendered stage behaviour."""

from __future__ import annotations

import copy
import functools
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SMR_SCRIPT = REPO_ROOT / "rehearsal" / "smr.py"
BUILDER_SCRIPT = REPO_ROOT / "rehearsal" / "build_replay_data.py"
DOCS_DIR = REPO_ROOT / "docs"
DATA_FILE = DOCS_DIR / "replay-data.json"

PR_FILE = "migrations/002_add_user_status.sql"
PARITY_KEYS = (
  "verdict", "exit", "first_failed_file", "line", "db_code",
  "pr_applied", "pr_expected", "base_applied", "base_expected", "skipped_checks",
)

try:
  from playwright.sync_api import Error as PlaywrightError, sync_playwright
except ImportError:
  sync_playwright = None


def _git(repo: Path, *args: str) -> str:
  proc = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
  return proc.stdout.strip()


def _load_data() -> dict:
  return json.loads(DATA_FILE.read_text(encoding="utf-8"))


def _stage(data: dict, stage_id: str) -> dict:
  return next(s for s in data["stages"] if s["id"] == stage_id)


def _without_timings(value: object) -> object:
  return json.loads(re.sub(r"elapsed_ms=\d+", "elapsed_ms=N", json.dumps(value)))


def _rehearse_directly(tmp: Path, base_file: dict, pr_sql: str) -> tuple[int, str, dict]:
  """Run the public CLI on a repo built here, independently of the builder."""
  repo = tmp / "repo"
  repo.mkdir(parents=True)
  _git(repo, "init", "-b", "main")
  _git(repo, "config", "user.name", "Test Bot")
  _git(repo, "config", "user.email", "test@example.invalid")
  for path, sql, message in ((base_file["path"], base_file["sql"], "base"), (PR_FILE, pr_sql, "pr")):
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(sql, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
  json_out = tmp / "receipt.json"
  proc = subprocess.run(
    [
      sys.executable, str(SMR_SCRIPT), "rehearse", "--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD",
      "--engine", "sqlite", "--work-dir", str(tmp / "work"), "--json-out", str(json_out),
    ],
    capture_output=True,
    text=True,
  )
  return proc.returncode, proc.stdout, json.loads(json_out.read_text(encoding="utf-8"))


class TestReplayDataMatchesCli(unittest.TestCase):
  def test_seeded_and_fixed_stages_match_direct_cli_runs_verbatim(self) -> None:
    data = _load_data()
    expectations = {
      "seeded-rows": {"exit": 1, "verdict": "FAIL_PR_SQL", "first_failed_file": PR_FILE},
      "fixed-sql": {"exit": 0, "verdict": "PASS", "first_failed_file": ""},
    }
    for stage_id, expected in expectations.items():
      with self.subTest(stage=stage_id), tempfile.TemporaryDirectory() as td:
        stage = _stage(data, stage_id)
        code, stdout, result = _rehearse_directly(Path(td), data["baseFile"], stage["sql"])
        for key, value in expected.items():
          self.assertEqual(result["receipt"][key], value)
        self.assertEqual(stage["exitCode"], code)
        self.assertEqual(stage["verdict"], result["verdict"])
        for key in PARITY_KEYS:
          self.assertEqual(stage["receipt"][key], result["receipt"][key], key)
        cli_annotations = [ln for ln in stdout.splitlines() if ln.startswith(("::error", "::warning", "::notice"))]
        self.assertEqual(stage["annotations"], cli_annotations)
        self.assertEqual(stage["findings"], result["findings"])
        self.assertEqual(stage["scenarios"], result["chains"][0]["scenarios"])
        self.assertTrue(stage["summary"] in stdout, "summary block is not verbatim CLI output")
        self.assertEqual(json.loads(stage["receiptLine"].removeprefix("SMR_RECEIPT ")), stage["receipt"])

    failed = _stage(data, "seeded-rows")
    self.assertEqual(len(failed["annotations"]), 1)
    line = failed["receipt"]["line"]
    self.assertTrue(failed["annotations"][0].startswith(f"::error file={PR_FILE},line={line}::"))
    self.assertTrue("ADD COLUMN status TEXT NOT NULL" in failed["sql"].splitlines()[line - 1])

  def test_empty_stage_is_the_empty_case_of_the_same_failing_run(self) -> None:
    data = _load_data()
    empty, failed = _stage(data, "empty-db"), _stage(data, "seeded-rows")
    self.assertEqual(empty["scenarios"], {"empty": {"status": "PASS", "applied": 1}})
    self.assertEqual(empty["scenarios"]["empty"], failed["scenarios"]["empty"])
    self.assertEqual(empty["sql"], failed["sql"])
    self.assertEqual(empty["annotations"], [])
    # The CLI gives one exit code and receipt per run, so this case must not claim its own.
    self.assertIsNone(empty["verdict"])
    self.assertIsNone(empty["exitCode"])
    self.assertIsNone(empty["receipt"])
    self.assertEqual(len(empty["phaseLog"]), 2)
    self.assertTrue(all(ln in failed["phaseLog"] for ln in empty["phaseLog"]))
    self.assertTrue(empty["phaseLog"][1].startswith("END rc=0 "))

  def test_fix_changes_only_the_default_and_keeps_the_same_two_rows(self) -> None:
    data = _load_data()
    failed, fixed = _stage(data, "seeded-rows"), _stage(data, "fixed-sql")
    self.assertEqual(fixed["sql"].replace(" DEFAULT 'active'", ""), failed["sql"])
    self.assertNotEqual(fixed["sql"], failed["sql"])
    self.assertEqual(fixed["receipt"]["base_sha"], failed["receipt"]["base_sha"])
    rows = data["seededRows"]
    self.assertEqual(rows["table"], "users")
    self.assertEqual(rows["columns"], ["id", "email"])
    self.assertEqual(len(rows["rows"]), 2)
    self.assertEqual(len({tuple(r) for r in rows["rows"]}), 2)
    self.assertTrue("(2 seeded rows)" in failed["annotations"][0])

  def test_provenance_is_deterministic_replay_with_empty_live_slot(self) -> None:
    data = _load_data()
    self.assertEqual([s["id"] for s in data["stages"]], ["empty-db", "seeded-rows", "fixed-sql"])
    for holder in (data, *data["stages"]):
      self.assertEqual(holder["provenance"], "DETERMINISTIC_REPLAY")
      self.assertIn("liveReceipt", holder)
      self.assertIsNone(holder["liveReceipt"])

  def test_builder_reproduces_the_committed_file(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      out = Path(td) / "nested" / "replay-data.json"
      # A caller's strict mode or Git hook environment must not leak into the recorded runs.
      env = {**os.environ, "SMR_STRICT": "1", "CG_DEADLINE": "1", "GIT_DIR": str(Path(td) / "nowhere")}
      proc = subprocess.run(
        [sys.executable, str(BUILDER_SCRIPT), "--out", str(out)], capture_output=True, text=True, env=env,
      )
      self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
      fresh = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual(_without_timings(fresh), _without_timings(_load_data()))


class TestStaticBundle(unittest.TestCase):
  # Matches anything the browser would fetch from another host.
  EXTERNAL_RE = re.compile(
    r"""(?:src|href)\s*=\s*["'](?:https?:)?//|@import|url\(\s*["']?(?:https?:)?//|(?:fetch|import)\(\s*["'`](?:https?:)?//""",
    re.IGNORECASE,
  )
  LOCAL_PATH_RE = re.compile(r"/Users/|/home/|/private/|/var/folders|/var/tmp|[A-Za-z0-9._%+-]+@(?!example\b)[A-Za-z0-9-]+\.[a-z]{2,}")

  def test_page_assets_have_no_external_dependency(self) -> None:
    for sample in (
      '<link href="https://fonts.googleapis.com/x">', '<script src="//cdn.example/x.js">',
      "@import 'x.css'", "url(https://x/y.woff2)", "fetch('https://x')",
    ):
      self.assertIsNotNone(self.EXTERNAL_RE.search(sample), sample)
    for name in ("index.html", "styles.css", "app.js"):
      text = (DOCS_DIR / name).read_text(encoding="utf-8")
      self.assertIsNone(self.EXTERNAL_RE.search(text), name)

  def test_public_files_hold_no_local_paths_or_addresses(self) -> None:
    self.assertIsNotNone(self.LOCAL_PATH_RE.search("/Users/someone/x"))
    self.assertIsNotNone(self.LOCAL_PATH_RE.search("someone@mail.test"))
    for path in (*sorted(DOCS_DIR.iterdir()), BUILDER_SCRIPT):
      self.assertFalse(bool(self.LOCAL_PATH_RE.search(path.read_text(encoding="utf-8"))), path.name)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
  def log_message(self, *args: object) -> None:
    pass


def _launch_chromium(pw):
  """Use the matching browser, else any cached headless shell, else installed Chrome."""
  attempts = [{}]
  for cache in (Path.home() / "Library/Caches/ms-playwright", Path.home() / ".cache/ms-playwright"):
    shells = sorted(cache.glob("chromium_headless_shell-*/*/*headless*shell"), reverse=True)
    attempts += [{"executable_path": str(s)} for s in shells]
  attempts.append({"channel": "chrome"})
  for kwargs in attempts:
    try:
      return pw.chromium.launch(**kwargs)
    except PlaywrightError:
      continue
  return None


@unittest.skipIf(sync_playwright is None, "Playwright for Python is not installed")
class TestRenderedPage(unittest.TestCase):
  @classmethod
  def setUpClass(cls) -> None:
    cls.pw = sync_playwright().start()
    cls.addClassCleanup(cls.pw.stop)
    cls.browser = _launch_chromium(cls.pw)
    if cls.browser is None:
      raise unittest.SkipTest("no Chromium build could be launched")
    cls.addClassCleanup(cls.browser.close)
    handler = functools.partial(_QuietHandler, directory=str(DOCS_DIR))
    cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=cls.server.serve_forever, daemon=True).start()
    cls.addClassCleanup(cls.server.server_close)
    cls.addClassCleanup(cls.server.shutdown)
    cls.origin = f"http://127.0.0.1:{cls.server.server_address[1]}"

  def open_page(self, data: object = None, *, width: int = 1280, wait: bool = True):
    """Open the page; `data` replaces the served replay JSON (a str is sent as is)."""
    page = self.browser.new_page(viewport={"width": width, "height": 900})
    page.set_default_timeout(5000)
    self.addCleanup(page.close)
    self.errors: list[str] = []
    self.requests: list[str] = []
    page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: self.errors.append(str(e)))
    page.on("request", lambda r: self.requests.append(r.url))
    if data is not None:
      body = data if isinstance(data, str) else json.dumps(data)
      page.route("**/replay-data.json", lambda r: r.fulfill(body=body, content_type="application/json"))
    page.goto(self.origin + "/")
    if wait:
      page.wait_for_selector("#stage-panel[data-stage]")
    return page

  def show(self, page, index: int) -> str:
    page.get_by_role("tab").nth(index).click()
    return page.locator("#stage-panel").inner_text()

  def assert_clean_pass(self, page, stage_id: str) -> None:
    panel = page.locator("#stage-panel")
    self.assertEqual(panel.get_attribute("data-stage"), stage_id)
    self.assertEqual(panel.get_attribute("data-tone"), "pass")
    self.assertEqual(page.locator(".is-error-line").count(), 0)
    self.assertEqual(page.locator(".annotation").count(), 0)
    text = panel.inner_text()
    for stale in ("::error", "SQLITE_ERROR", "Cannot add a NOT NULL column", "exit 1"):
      self.assertFalse(stale in text, f"{stale!r} leaked into {stage_id}")

  def assert_failing_stage(self, page) -> None:
    stage = _stage(_load_data(), "seeded-rows")
    panel = page.locator("#stage-panel")
    self.assertEqual(panel.get_attribute("data-stage"), "seeded-rows")
    self.assertEqual(panel.get_attribute("data-tone"), "fail")
    self.assertEqual(page.locator(".is-error-line").count(), 1)
    self.assertEqual(page.locator(".is-error-line").get_attribute("data-line"), str(stage["receipt"]["line"]))
    self.assertTrue("ADD COLUMN status TEXT NOT NULL" in page.locator(".is-error-line").inner_text())
    text = panel.inner_text()
    finding = stage["findings"][0]
    for expected in (
      "FAIL_PR_SQL", "exit 1", f"{PR_FILE}:{stage['receipt']['line']}", "SQLITE_ERROR",
      finding["message"], finding["fix"], stage["annotations"][0],
    ):
      self.assertTrue(expected in text, f"missing {expected!r}")
    self.assertEqual(page.locator("[data-raw=summary]").text_content(), stage["summary"])
    self.assertEqual(page.locator("[data-raw=receipt]").text_content(), stage["receiptLine"])

  def test_three_stages_switch_without_stale_failure_state(self) -> None:
    page = self.open_page()
    self.assertEqual(page.get_by_role("tab").count(), 3)
    self.show(page, 1)
    self.assert_failing_stage(page)
    self.show(page, 2)
    self.assert_clean_pass(page, "fixed-sql")
    self.assertTrue("exit 0" in page.locator("#stage-panel").inner_text())
    self.assertTrue("1/1" in page.locator("#stage-panel").inner_text())
    self.assertTrue("DEFAULT 'active'" in page.locator("#stage-panel").inner_text())
    self.show(page, 0)
    self.assert_clean_pass(page, "empty-db")
    self.show(page, 1)
    self.assert_failing_stage(page)
    # Same sequence inside one task, faster than any user could click.
    page.evaluate("""() => {
      const tabs = document.querySelectorAll('[role=tab]');
      for (let i = 0; i < 30; i += 1) [1, 2, 0].forEach((n) => tabs[n].click());
    }""")
    self.assert_clean_pass(page, "empty-db")
    self.assertEqual(self.errors, [])

  def test_tabs_work_from_the_keyboard(self) -> None:
    page = self.open_page()
    page.get_by_role("tab").nth(0).focus()
    page.keyboard.press("ArrowRight")
    self.assert_failing_stage(page)
    self.assertEqual(page.evaluate("document.activeElement.getAttribute('aria-selected')"), "true")
    page.keyboard.press("End")
    self.assert_clean_pass(page, "fixed-sql")

  def test_every_stage_shows_replay_badge_and_no_control_claims_to_run_a_check(self) -> None:
    page = self.open_page()
    for index in range(3):
      self.show(page, index)
      self.assertEqual(page.locator("#stage-panel .badge").all_inner_texts(), ["DETERMINISTIC_REPLAY"])
      self.assertEqual(page.locator("button:not([role=tab]), input, form, select, textarea").count(), 0)
    names = " ".join(page.get_by_role("tab").all_inner_texts())
    run_re = re.compile(r"\b(run|execute|launch|start|try|live)\b", re.IGNORECASE)
    self.assertIsNotNone(run_re.search("Run live check"))
    self.assertIsNone(run_re.search(names))
    self.assertTrue(self.requests)
    self.assertTrue(all(u.startswith((self.origin + "/", "data:")) for u in self.requests), self.requests)

  def test_live_receipt_labels_only_the_stage_that_has_a_valid_one(self) -> None:
    data = _load_data()
    live = {
      "provenance": "LIVE_CHECKS_RECEIPT",
      "commitSha": "0123456789abcdef0123456789abcdef01234567",
      "prUrl": "https://github.com/example/repo/pull/7",
    }
    _stage(data, "seeded-rows")["liveReceipt"] = live
    # Incomplete or unsafe receipts must stay labelled as a replay.
    _stage(data, "fixed-sql")["liveReceipt"] = {**live, "prUrl": "javascript:alert(1)"}
    page = self.open_page(data)
    self.show(page, 1)
    self.assertEqual(
      page.locator("#stage-panel .badge").all_inner_texts(), ["DETERMINISTIC_REPLAY", "LIVE_CHECKS_RECEIPT"],
    )
    link = page.locator("#stage-panel .live-receipt a")
    self.assertEqual(link.get_attribute("href"), live["prUrl"])
    self.assertTrue(live["commitSha"][:12] in page.locator("#stage-panel .live-receipt").inner_text())
    for index in (0, 2):
      self.show(page, index)
      self.assertEqual(page.locator("#stage-panel .badge").all_inner_texts(), ["DETERMINISTIC_REPLAY"])
      self.assertEqual(page.locator("#stage-panel a").count(), 0)
    self.assertEqual(self.errors, [])

  def test_package_level_live_receipt_does_not_relabel_stages(self) -> None:
    data = _load_data()
    data["liveReceipt"] = {
      "provenance": "LIVE_CHECKS_RECEIPT", "commitSha": "ab" * 20, "prUrl": "https://github.com/example/repo/pull/7",
    }
    page = self.open_page(data)
    self.assertEqual(page.locator("header .live-receipt a").get_attribute("href"), data["liveReceipt"]["prUrl"])
    for index in range(3):
      self.show(page, index)
      self.assertEqual(page.locator("#stage-panel .badge").all_inner_texts(), ["DETERMINISTIC_REPLAY"])

  def test_missing_optional_fields_still_render(self) -> None:
    data = _load_data()
    del data["liveReceipt"], data["seededRows"]
    for stage in data["stages"]:
      for key in ("liveReceipt", "annotations", "findings", "scenarios", "summary", "phaseLog", "diff"):
        del stage[key]
      for key in ("skipped_checks", "db_code"):
        (stage["receipt"] or {}).pop(key, None)
    page = self.open_page(data)
    tones = []
    for index in range(3):
      text = self.show(page, index)
      self.assertFalse(bool(re.search(r"\bundefined\b|\bnull\b|\bNaN\b|\[object", text)), text)
      tones.append(page.locator("#stage-panel").get_attribute("data-tone"))
    # With its only result removed, stage 1 is unknown rather than a pass.
    self.assertEqual(tones, ["unknown", "fail", "pass"])
    self.assertEqual(self.errors, [])

  def test_each_optional_field_can_be_missing_or_null_on_its_own(self) -> None:
    original = _load_data()
    paths = [("data", k) for k in original] + [("stage", k) for k in original["stages"][1]]
    paths += [("receipt", k) for k in original["stages"][1]["receipt"]]
    for scope, key in paths:
      for mode in ("missing", "null"):
        with self.subTest(scope=scope, key=key, mode=mode):
          data = copy.deepcopy(original)
          holders = {
            "data": [data], "stage": data["stages"], "receipt": [s["receipt"] for s in data["stages"] if s["receipt"]],
          }[scope]
          for holder in holders:
            if mode == "missing":
              del holder[key]
            else:
              holder[key] = None
          page = self.open_page(data, wait=False)
          page.wait_for_selector("#stage-panel[data-stage], #load-error:not([hidden])")
          for index in range(page.get_by_role("tab").count()):
            text = self.show(page, index)
            self.assertFalse(bool(re.search(r"\bundefined\b|\bNaN\b|\[object", text)), text)
          self.assertTrue(len(page.locator("main").inner_text()) > 80)
          self.assertEqual(self.errors, [])
          page.close()

  def test_slow_data_load_renders_after_early_clicks(self) -> None:
    page = self.browser.new_page()
    page.set_default_timeout(5000)
    self.addCleanup(page.close)
    held: list = []
    page.route("**/replay-data.json", lambda r: held.append(r))
    page.goto(self.origin + "/")
    page.wait_for_function("document.querySelector('[role=tablist]') !== null")
    page.evaluate("document.querySelectorAll('[role=tab]').forEach((t) => t.click())")
    self.assertEqual(page.locator("#stage-panel[data-stage]").count(), 0)
    held[0].fulfill(body=DATA_FILE.read_text(encoding="utf-8"), content_type="application/json")
    page.wait_for_selector("#stage-panel[data-stage]")
    self.show(page, 1)
    self.assert_failing_stage(page)

  def test_unreadable_data_shows_a_message_instead_of_a_blank_page(self) -> None:
    for body in ("not json", "null", '{"stages": []}'):
      with self.subTest(body=body):
        page = self.open_page(body, wait=False)
        page.wait_for_selector("#load-error:not([hidden])")
        self.assertTrue("replay-data.json" in page.locator("#load-error").inner_text())
        self.assertEqual(self.errors, [])

  def test_no_horizontal_overflow_on_phone_or_desktop(self) -> None:
    for width in (320, 375, 768, 1280):
      page = self.open_page(width=width)
      for index in range(3):
        self.show(page, index)
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertEqual(overflow, 0, f"width={width} stage={index}")


class TestEarlierTicketsStayGreen(unittest.TestCase):
  def test_ticket_02_and_03_suites_pass(self) -> None:
    for name in ("test_ticket02_core.py", "test_ticket03_postgres_and_packager.py"):
      with self.subTest(suite=name):
        proc = subprocess.run([sys.executable, str(REPO_ROOT / "tests" / name)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])


if __name__ == "__main__":
  unittest.main()

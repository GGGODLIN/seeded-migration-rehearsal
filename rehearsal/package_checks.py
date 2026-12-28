#!/usr/bin/env python3
"""Deterministic dual-layout Chainguard Checks packager for Seeded Migration Rehearsal."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import stat
import sys
import zlib
from pathlib import Path
from typing import Any

DEFAULT_SMR_SOURCE = Path(__file__).resolve().with_name("smr.py")
DEFAULT_PG_SCRIPT = Path(__file__).resolve().with_name("migration-postgres.sh")

MAX_EMBEDDED_CMD_BYTES = 65536
MAX_INLINE_SERVICE_BYTES = 8192
# Do not add .chainguard/**: the platform would then refuse the pull request that uninstalls this Check.
WHEN_CHANGED_PATTERNS = ["**/*.sql", "*.sql"]

NETWORK_KEY_RE = re.compile(r"^\s*network\s*:", re.MULTILINE)
RESERVED_VAR_RE = re.compile(r"^\s+(?:CHAINGUARD_|CG_)[A-Za-z0-9_]*\s*:", re.MULTILINE)


def _yaml_double_quote(text: str) -> str:
  return json.dumps(text, ensure_ascii=True)


def _build_embedded_py_cmd(smr_bytes: bytes, cli_args: list[str]) -> tuple[str, int]:
  compressed_b64 = base64.b64encode(zlib.compress(smr_bytes, level=9)).decode("ascii")
  bootstrap = (
    "import base64,sys,zlib;"
    "ns={'__name__':'__smr__'};"
    f"exec(zlib.decompress(base64.b64decode('{compressed_b64}')),ns);"
    "raise SystemExit(ns['main'](sys.argv[1:]))"
  )
  cmd_items = ["python3", "-c", bootstrap, *cli_args]
  cmd_yaml = "[" + ", ".join(_yaml_double_quote(item) for item in cmd_items) + "]"
  return cmd_yaml, len(bootstrap.encode("utf-8"))


def _render_directory_workflow() -> str:
  when_yaml = "[" + ", ".join(_yaml_double_quote(p) for p in WHEN_CHANGED_PATTERNS) + "]"
  smr_rel = ".chainguard/ci/services/migration-postgres/smr.py"
  return (
    "version: 1\n"
    "plans:\n"
    "  migrations:\n"
    "    environment:\n"
    "      packages: [git, python-3.13]\n"
    f"    cmd: [python3, {smr_rel}, plan, --layout, directory]\n"
    "checks:\n"
    "  sqlite:\n"
    "    foreach: plans.migrations.sqlite\n"
    "    when:\n"
    f"      changed: {when_yaml}\n"
    "    environment:\n"
    "      packages: [git, python-3.13, sqlite]\n"
    "      vars:\n"
    "        TMPDIR: /var/tmp\n"
    f"    cmd: [python3, {smr_rel}, rehearse, --engine, sqlite]\n"
    "  postgres:\n"
    "    foreach: plans.migrations.postgres\n"
    "    when:\n"
    f"      changed: {when_yaml}\n"
    "    environment:\n"
    "      packages: [git, python-3.13, postgresql-18-client]\n"
    "      vars:\n"
    "        TMPDIR: /var/tmp\n"
    "      services: [migration-postgres]\n"
    f"    cmd: [python3, {smr_rel}, rehearse, --engine, postgres]\n"
    "  status:\n"
    "    foreach: plans.migrations.status\n"
    "    when:\n"
    f"      changed: {when_yaml}\n"
    "    environment:\n"
    "      packages: [git, python-3.13]\n"
    "      vars:\n"
    "        TMPDIR: /var/tmp\n"
    f"    cmd: [python3, {smr_rel}, rehearse, --engine, status]\n"
  )


def _render_directory_service_yaml() -> str:
  return (
    "version: 1\n"
    "name: migration-postgres\n"
    "packages: [busybox, pgvector-18, postgresql-18, postgresql-18-client, postgresql-18-contrib, su-exec]\n"
    "cmd: [sh, ./migration-postgres.sh]\n"
    "timeout: 90s\n"
    "exports:\n"
    "  PGHOST: 127.0.0.1\n"
    "  PGPORT: \"5432\"\n"
    "  PGUSER: postgres\n"
    "  PGDATA: /var/tmp/smr-pgdata\n"
  )


def _render_single_file_sqlite(smr_bytes: bytes) -> tuple[str, int]:
  when_yaml = "[" + ", ".join(_yaml_double_quote(p) for p in WHEN_CHANGED_PATTERNS) + "]"
  plan_cmd, b1 = _build_embedded_py_cmd(smr_bytes, ["plan", "--layout", "single-sqlite"])
  sq_cmd, b2 = _build_embedded_py_cmd(smr_bytes, ["rehearse", "--engine", "sqlite"])
  st_cmd, b3 = _build_embedded_py_cmd(smr_bytes, ["rehearse", "--engine", "status"])
  content = (
    "version: 1\n"
    "environment:\n"
    "  packages: [git, python-3.13, sqlite]\n"
    "  vars:\n"
    "    TMPDIR: /var/tmp\n"
    "plans:\n"
    "  migrations:\n"
    "    environment:\n"
    "      packages: [git, python-3.13]\n"
    f"    cmd: {plan_cmd}\n"
    "checks:\n"
    "  sqlite:\n"
    "    foreach: plans.migrations.sqlite\n"
    "    when:\n"
    f"      changed: {when_yaml}\n"
    f"    cmd: {sq_cmd}\n"
    "  status:\n"
    "    foreach: plans.migrations.status\n"
    "    when:\n"
    f"      changed: {when_yaml}\n"
    f"    cmd: {st_cmd}\n"
  )
  return content, max(b1, b2, b3)


def _render_single_file_postgres(smr_bytes: bytes, pg_sh_text: str) -> tuple[str, int, int]:
  when_yaml = "[" + ", ".join(_yaml_double_quote(p) for p in WHEN_CHANGED_PATTERNS) + "]"
  plan_cmd, b1 = _build_embedded_py_cmd(smr_bytes, ["plan", "--layout", "single-postgres"])
  pg_cmd, b2 = _build_embedded_py_cmd(smr_bytes, ["rehearse", "--engine", "postgres"])
  svc_cmd = f"[sh, -eu, -c, {_yaml_double_quote(pg_sh_text)}]"
  inline_service_block = (
    "    - name: migration-postgres\n"
    "      packages: [busybox, pgvector-18, postgresql-18, postgresql-18-client, postgresql-18-contrib, su-exec]\n"
    f"      cmd: {svc_cmd}\n"
    "      timeout: 90s\n"
    "      exports:\n"
    "        PGHOST: 127.0.0.1\n"
    "        PGPORT: \"5432\"\n"
    "        PGUSER: postgres\n"
    "        PGDATA: /var/tmp/smr-pgdata\n"
  )
  content = (
    "version: 1\n"
    "environment:\n"
    "  packages: [git, python-3.13, postgresql-18-client]\n"
    "  vars:\n"
    "    TMPDIR: /var/tmp\n"
    "  services:\n"
    f"{inline_service_block}"
    "plans:\n"
    "  migrations:\n"
    "    environment:\n"
    "      packages: [git, python-3.13]\n"
    f"    cmd: {plan_cmd}\n"
    "checks:\n"
    "  postgres:\n"
    "    foreach: plans.migrations.postgres\n"
    "    when:\n"
    f"      changed: {when_yaml}\n"
    f"    cmd: {pg_cmd}\n"
  )
  return content, max(b1, b2, len(pg_sh_text.encode("utf-8"))), len(inline_service_block.encode("utf-8"))


def _write_file(path: Path, data: bytes, *, executable: bool = False) -> dict[str, Any]:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_bytes(data)
  if executable:
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
  return {"path": str(path), "bytes": len(data)}


def package_checks(
  out_dir: Path,
  layout: str = "directory",
  *,  # noqa: D400
  smr_source: Path | None = None,
  pg_script_source: Path | None = None,
) -> dict[str, Any]:
  """Emit deterministic Chainguard Checks layouts from the single Python & POSIX shell SSOT."""
  if layout not in ("directory", "single-file", "both"):
    raise ValueError(f"Unsupported layout: {layout}")

  smr_path = (smr_source or DEFAULT_SMR_SOURCE).resolve()
  pg_path = (pg_script_source or DEFAULT_PG_SCRIPT).resolve()
  smr_bytes = smr_path.read_bytes()
  pg_bytes = pg_path.read_bytes()
  pg_text = pg_bytes.decode("utf-8")

  out_root = out_dir.resolve()
  files_written: list[dict[str, Any]] = []
  yaml_files: list[Path] = []
  max_cmd_bytes = 0
  inline_service_bytes = 0

  if layout in ("directory", "both"):
    dir_base = out_root if layout == "directory" else (out_root / "directory-layout")
    wf_path = dir_base / ".chainguard" / "ci" / "migration-rehearsal.yaml"
    svc_dir = dir_base / ".chainguard" / "ci" / "services" / "migration-postgres"
    svc_yaml = svc_dir / "migration-postgres.yaml"
    svc_sh = svc_dir / "migration-postgres.sh"
    svc_smr = svc_dir / "smr.py"
    files_written.append(_write_file(wf_path, _render_directory_workflow().encode("utf-8")))
    files_written.append(_write_file(svc_yaml, _render_directory_service_yaml().encode("utf-8")))
    files_written.append(_write_file(svc_sh, pg_bytes, executable=True))
    files_written.append(_write_file(svc_smr, smr_bytes, executable=True))
    yaml_files.extend([wf_path, svc_yaml])

  if layout in ("single-file", "both"):
    sf_base = out_root if layout == "single-file" else (out_root / "single-file-layout")
    sq_yaml = sf_base / ".chainguard" / "migration-rehearsal-sqlite.yaml"
    pg_yaml = sf_base / ".chainguard" / "migration-rehearsal-postgres.yaml"
    sq_txt, sq_cmd_b = _render_single_file_sqlite(smr_bytes)
    pg_txt, pg_cmd_b, svc_b = _render_single_file_postgres(smr_bytes, pg_text)
    max_cmd_bytes = max(max_cmd_bytes, sq_cmd_b, pg_cmd_b)
    inline_service_bytes = svc_b
    files_written.append(_write_file(sq_yaml, sq_txt.encode("utf-8")))
    files_written.append(_write_file(pg_yaml, pg_txt.encode("utf-8")))
    yaml_files.extend([sq_yaml, pg_yaml])

  # Self-audit all emitted YAMLs and restricted root directories against Spec I4 invariants.
  py_in_restricted: list[str] = []
  restricted_dirs: list[Path] = []
  if layout == "directory":
    restricted_dirs.append(out_root / ".chainguard" / "ci")
  elif layout == "single-file":
    restricted_dirs.append(out_root / ".chainguard")
  else:
    restricted_dirs.extend([
      out_root / "directory-layout" / ".chainguard" / "ci",
      out_root / "single-file-layout" / ".chainguard",
    ])
  for rdir in restricted_dirs:
    if rdir.exists():
      for pyf in sorted(rdir.glob("*.py")):
        py_in_restricted.append(str(pyf))

  network_keys_found: list[str] = []
  reserved_vars_found: list[str] = []
  for yf in yaml_files:
    ytxt = yf.read_text(encoding="utf-8")
    if NETWORK_KEY_RE.search(ytxt):
      network_keys_found.append(str(yf))
    if RESERVED_VAR_RE.search(ytxt):
      reserved_vars_found.append(str(yf))

  report = {
    "layout": layout,
    "out_dir": str(out_root),
    "smr_source_bytes": len(smr_bytes),
    "max_embedded_cmd_bytes": max_cmd_bytes,
    "inline_service_def_bytes": inline_service_bytes,
    "py_files_in_restricted_roots": py_in_restricted,
    "network_keys_found": network_keys_found,
    "reserved_var_prefixes_found": reserved_vars_found,
    "files_written": files_written,
  }

  # Enforce Spec I4 hard ceilings before declaring packaging success.
  if py_in_restricted:
    raise RuntimeError(f"Forbidden .py files in restricted roots: {py_in_restricted}")
  if network_keys_found:
    raise RuntimeError(f"Forbidden network key found in: {network_keys_found}")
  if reserved_vars_found:
    raise RuntimeError(f"Forbidden CHAINGUARD_/CG_ custom var found in: {reserved_vars_found}")
  if max_cmd_bytes > MAX_EMBEDDED_CMD_BYTES:
    raise RuntimeError(f"Embedded cmd exceeds 64 KiB cap: {max_cmd_bytes} B")
  if inline_service_bytes > MAX_INLINE_SERVICE_BYTES:
    raise RuntimeError(f"Inline service def exceeds 8 KiB cap: {inline_service_bytes} B")
  return report


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="Package Seeded Migration Rehearsal Chainguard Checks")
  parser.add_argument("--layout", choices=("directory", "single-file", "both"), default="directory")
  parser.add_argument("--out", required=True, help="Target repository root or output directory")
  parser.add_argument("--smr-source", default=None)
  parser.add_argument("--pg-script", default=None)
  parser.add_argument("--report-json", default=None)
  ns = parser.parse_args(argv)

  report = package_checks(
    Path(ns.out),
    ns.layout,
    smr_source=Path(ns.smr_source) if ns.smr_source else None,
    pg_script_source=Path(ns.pg_script) if ns.pg_script else None,
  )
  encoded = json.dumps(report, indent=2, ensure_ascii=False)
  if ns.report_json:
    rp = Path(ns.report_json)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(encoded + "\n", encoding="utf-8")
  print(encoded)
  return 0


if __name__ == "__main__":
  raise SystemExit(main(sys.argv[1:]))

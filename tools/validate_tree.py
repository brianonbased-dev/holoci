#!/usr/bin/env python3
"""Tree validation leg of the HoloCI gates (stdlib only).

Checks the public tree is structurally what it claims to be:

  - the furniture exists (LICENSE is the Apache-2.0 text, README
    present, the daemon / broker / mesh / baby entry points in
    place);
  - every Python file in the tree compiles;
  - config.example.json parses and carries the keys the daemon
    reads, and baselines/example.json parses with the baseline
    shape;
  - mesh/schema.sql defines the core tables;
  - no operational file (live state, ledgers, markers, a real
    config.json) is present anywhere in the tree.

Run directly:  python tools/validate_tree.py [root]   (default ".")
Self-test:     python tools/validate_tree.py --selftest
An exception to a check is a change to this file, reviewed like
any other code — never a silent skip.
"""
import json
import sys
import tempfile
from pathlib import Path

REQUIRED = ["LICENSE", "README.md", "config.example.json",
            "baselines/example.json", "mesh/schema.sql",
            "holoci.py", "broker/gh_broker.py", "mesh/store.py",
            "mesh/node_agent.py", "baby/baby.py", "tools/gates.py"]
FORBIDDEN_NAMES = {"PAUSED.json", "state.json", "config.json",
                   "call-ledger.jsonl", "budget-state.json",
                   "agent-state.json", "shadow-state.json",
                   "resurrect-state.json", "cured-deaths.jsonl",
                   "pending-death.json"}
CORE_TABLES = ["work", "claims", "results", "nodes",
               "agreements", "baselines"]
REPO_KEYS = {"name", "slug", "branch", "baseline_file", "python",
             "report_dir", "reports_local_dir", "status_context",
             "suites"}


def _walk(root: Path):
    for p in sorted(root.rglob("*")):
        if ".git" in p.parts or "__pycache__" in p.parts:
            continue
        yield p


def check(root: Path):
    findings = []
    for rel in REQUIRED:
        if not (root / rel).is_file():
            findings.append(f"missing required file: {rel}")
    lic = root / "LICENSE"
    if lic.is_file():
        text = lic.read_text(errors="replace")
        if "Apache License" not in text or "Version 2.0" not in text:
            findings.append("LICENSE is not the Apache-2.0 text")
    for p in _walk(root):
        if p.is_file() and p.suffix == ".py":
            try:
                compile(p.read_text(errors="replace"), str(p), "exec")
            except SyntaxError as e:
                findings.append(
                    f"does not compile: {p.relative_to(root)}: {e}")
    cfg_p = root / "config.example.json"
    if cfg_p.is_file():
        try:
            cfg = json.loads(cfg_p.read_text())
            repos = cfg.get("repos") or []
            if not repos:
                findings.append("config.example.json: no repos")
            else:
                missing = REPO_KEYS - set(repos[0])
                if missing:
                    findings.append(
                        "config.example.json: repo missing keys "
                        f"{sorted(missing)}")
            for key in ("runs_dir", "state_path"):
                if key not in cfg:
                    findings.append(
                        f"config.example.json: missing {key}")
        except Exception as e:
            findings.append(f"config.example.json unparsable: {e}")
    base_p = root / "baselines/example.json"
    if base_p.is_file():
        try:
            base = json.loads(base_p.read_text())
            if not isinstance(base.get("failed_ids"), list):
                findings.append(
                    "baselines/example.json: failed_ids not a list")
            if "repo" not in base:
                findings.append("baselines/example.json: no repo key")
        except Exception as e:
            findings.append(f"baselines/example.json unparsable: {e}")
    schema_p = root / "mesh/schema.sql"
    if schema_p.is_file():
        sql = schema_p.read_text(errors="replace").lower()
        if "create table" not in sql:
            findings.append("schema.sql: no CREATE TABLE found")
        for t in CORE_TABLES:
            if t not in sql:
                findings.append(f"schema.sql: core table {t} not found")
    for p in _walk(root):
        if p.is_file() and p.name in FORBIDDEN_NAMES:
            findings.append(
                f"operational file present: {p.relative_to(root)}")
    return findings


def selftest() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        assert check(root), "empty tree passed validation"
        for rel in REQUIRED:
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x = 1\n")
        (root / "LICENSE").write_text(
            "Apache License\nVersion 2.0\n")
        (root / "config.example.json").write_text(json.dumps({
            "runs_dir": "runs", "state_path": "state.json",
            "repos": [{k: "x" for k in REPO_KEYS}]}))
        (root / "baselines/example.json").write_text(json.dumps(
            {"repo": "owner/example-repo", "failed_ids": []}))
        (root / "mesh" / "schema.sql").write_text(
            "\n".join(f"create table {t} (id int);"
                      for t in CORE_TABLES))
        good = check(root)
        assert not good, f"minimal tree failed validation: {good}"
        (root / "state.json").write_text("{}")
        assert check(root), "operational file was not caught"
        (root / "state.json").unlink()
        (root / "mesh" / "schema.sql").write_text("select 1;")
        assert check(root), "schema without core tables passed"
    print("validate_tree selftest: PASS")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = Path(args[0]) if args else Path(".")
    findings = check(root)
    if findings:
        for f in findings:
            print("validate:", f)
        print(f"validate_tree: RED ({len(findings)} findings)")
        return 1
    print("validate_tree: GREEN")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

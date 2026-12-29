#!/usr/bin/env python3
"""Commit files to a branch and (optionally) open a PR — NEVER merges.

Usage: branch_files.py <branch> <title> <body> <root> <file1,file2,...> [--pr]
Branch is created from main when missing. Files whose blob sha already
matches the branch are skipped.
"""
import base64
import hashlib
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import github_guard

# The target repo is the operator's own: HOLOCI_REPO_SLUG=owner/repo.
REPO = os.environ.get("HOLOCI_REPO_SLUG", "")
API = "https://api.github.com"


def call(method, path, payload=None):
    # Broker-adopted (2026-12-13): pause gate before any route,
    # writes rechecked, ledgered/throttled; merges keep the merge
    # reserve. 403/429 stop-dead propagates (never an ordinary miss).
    pri = "merge" if method == "PUT" and path.endswith("/merge") else "ci"
    return github_guard.broker_call(method, path, payload, priority=pri,
                                    caller="branch_files")


def blob_sha(content: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


def main():
    args = [a for a in sys.argv[1:] if a != "--pr"]
    want_pr = "--pr" in sys.argv
    if not REPO:
        print("branch_files: set HOLOCI_REPO_SLUG=owner/repo",
              file=sys.stderr)
        return 2
    branch, title, body, root, files = args[:5]
    files = [f.strip() for f in files.split(",") if f.strip()]
    main_sha = call("GET", f"/repos/{REPO}/git/ref/heads/main")["object"]["sha"]
    try:
        call("GET", f"/repos/{REPO}/git/ref/heads/{branch}")
    except Exception:
        call("POST", f"/repos/{REPO}/git/refs",
             {"ref": f"refs/heads/{branch}", "sha": main_sha})
    changed = 0
    for rel in files:
        with open(f"{root}/{rel}", "rb") as fh:
            content = fh.read()
        payload = {"message": title, "branch": branch,
                   "content": base64.b64encode(content).decode()}
        try:
            existing = call("GET", f"/repos/{REPO}/contents/{rel}?ref={branch}")
            if existing.get("sha") == blob_sha(content):
                print(f"skip (identical on branch): {rel}")
                continue
            payload["sha"] = existing["sha"]
        except Exception:
            pass
        call("PUT", f"/repos/{REPO}/contents/{rel}", payload)
        changed += 1
        print(f"put: {rel}")
    print("changed:", changed)
    if want_pr:
        prs = call("GET", f"/repos/{REPO}/pulls?state=open&head={REPO.split('/')[0]}:{branch}")
        if prs:
            print("PR already open:", prs[0]["number"], prs[0]["html_url"])
        else:
            pr = call("POST", f"/repos/{REPO}/pulls",
                      {"title": title, "body": body, "head": branch, "base": "main"})
            print("PR:", pr["number"], pr["html_url"])


if __name__ == "__main__":
    raise SystemExit(main())

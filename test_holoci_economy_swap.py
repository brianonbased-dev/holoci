"""HoloCI economy core swap fault proof (2026-12-13). Synthetic only:
urllib.request.urlopen is a counting fake in every test; no network.
Plants: standing/malformed/broken-symlink marker = zero transport on
poll, checkout and write paths; absent marker proceeds; audit retry
never marks partial audited; warm checkout refetches nothing; 403
records the repeat-failure event once and stops dead; install.sh
refuses under a marker without touching systemctl."""
import base64
import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import holoci  # noqa: E402
import gh_broker as gb  # noqa: E402

MAIN = "a" * 40
REPO = {"name": "t", "slug": "x/y", "branch": "main",
        "report_dir": "reports/ci", "status_context": "HoloCI",
        "enforce_from": "2026-12-08T01:22:00Z"}
CFG = {"runs_dir": "/tmp", "poll_seconds": 1}


class _Resp:
    def __init__(self, body, headers=None, status=200):
        self._b = json.dumps(body).encode(); self.headers = headers or {}
        self.status = status
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return self._b


class FakeWire:
    def __init__(self):
        self.calls = []            # (method, path)
        self.blobs = {}            # sha -> bytes
        self.tree = []
        self.closed = []
        self.status_payload = {"statuses": [{"context": "HoloCI",
                                              "state": "success"}]}
        self.status_error = None
        self.fail_403 = False
        self.registry_sha = None

    def add_blob(self, path, data):
        sha = gb.git_blob_sha(data); self.blobs[sha] = data
        return {"path": path, "type": "blob", "sha": sha,
                "size": len(data), "mode": "100644"}

    def __call__(self, req, timeout=None):
        method, url = req.get_method(), req.full_url
        path = url[len(holoci.API):]
        self.calls.append((method, path))
        if self.fail_403:
            raise urllib.error.HTTPError(
                url, 403, "Forbidden", {"Retry-After": "60"},
                io.BytesIO(b'{"message":"rate limit"}'))
        etag = {"ETag": '"v1"'}
        if req.get_header("If-none-match") == '"v1"':
            raise urllib.error.HTTPError(url, 304, "Not Modified",
                                         {}, io.BytesIO(b""))
        if "/git/ref/heads/" in path:
            return _Resp({"object": {"sha": MAIN}}, etag)
        if "pulls?state=open" in path:
            return _Resp([], etag)
        if "pulls?state=closed" in path:
            return _Resp(self.closed)
        if "/git/trees/" in path:
            return _Resp({"tree": self.tree})
        if "/git/blobs/" in path:
            sha = path.rsplit("/", 1)[-1]
            return _Resp({"content": base64.b64encode(
                self.blobs[sha]).decode()})
        if path.endswith("/status"):
            if self.status_error:
                raise urllib.error.HTTPError(url, self.status_error, "x",
                                             {}, io.BytesIO(b"{}"))
            return _Resp(self.status_payload)
        if "/comments" in path:
            return _Resp([])
        if "/commits/" in path:
            return _Resp({"files": [{"filename": "reports/ci/r.md"}]})
        if method == "POST" and "/statuses/" in path:
            return _Resp({"id": 1})
        raise AssertionError(f"unexpected synthetic call {method} {path}")

    def count(self, needle):
        return sum(1 for _, p in self.calls if needle in p)


@pytest.fixture
def wire(monkeypatch):
    w = FakeWire()

    class _Dc:
        def add_surrogate_to_request(self, req, cred, allowed_hosts=None):
            req.add_header("X-Surrogate", cred)
    monkeypatch.setattr(holoci, "dc", _Dc())
    monkeypatch.setattr(holoci.urllib.request, "urlopen", w)
    broker, _ = holoci._get_broker()
    broker.min_interval = 0        # synthetic: throttle proven in broker tests
    return w


def _state(tmp_path):
    return holoci.State(tmp_path / "state.json")


@pytest.mark.parametrize("kind", ["valid", "malformed", "broken-symlink"])
def test_marker_zero_transport_poll_checkout_write(wire, tmp_path, kind):
    if kind == "valid":
        holoci.PAUSE_MARKER.write_text(json.dumps({"reason": "403"}))
    elif kind == "malformed":
        holoci.PAUSE_MARKER.write_text("{torn")
    else:
        holoci.PAUSE_MARKER.symlink_to(tmp_path / "gone.json")
    state = _state(tmp_path)
    with pytest.raises(gb.RateLimitStop):
        holoci.poll_repo(CFG, REPO, state)
    with pytest.raises(gb.RateLimitStop):
        holoci.checkout("x/y", MAIN, tmp_path / "tree")
    with pytest.raises(gb.RateLimitStop):
        holoci.post_status(REPO, MAIN, "GREEN", "x")
    with pytest.raises(gb.RateLimitStop):
        holoci.gh("GET", "/repos/x/y")
    assert wire.calls == []


def test_absent_poll_conditional_and_audit_only_on_move(wire, tmp_path):
    state = _state(tmp_path)
    assert holoci.poll_repo(CFG, REPO, state) == []
    first_closed = wire.count("state=closed")
    assert first_closed == 1
    assert state.repo("t")["last_audited_main"] == MAIN
    n = len(wire.calls)
    holoci.poll_repo(CFG, REPO, state)   # same main: 304s, no audit list
    assert wire.count("state=closed") == 1
    assert len(wire.calls) > n           # conditional polls did go out
    ledger = [json.loads(x) for x in
              (holoci.BROKER_ROOT / "call-ledger.jsonl").read_text().splitlines()]
    assert any(r.get("status") == 304 for r in ledger)


def test_audit_partial_retry_owed_persisted_then_complete(wire, tmp_path):
    wire.closed = [{"number": 123, "merged_at": "2026-12-09T00:00:00Z",
                    "head": {"sha": "b" * 40},
                    "merge_commit_sha": "c" * 40}]
    wire.status_error = 500
    state = _state(tmp_path)
    holoci.poll_repo(CFG, REPO, state)
    rs = json.loads((tmp_path / "state.json").read_text())["repos"]["t"]
    assert "last_audited_main" not in rs
    assert rs["audit_retry_owed"]["items"] == [
        {"pr": 123, "reason": "unreadable"}]
    wire.status_error = None
    holoci.poll_repo(CFG, REPO, state)   # same main, due again
    rs = json.loads((tmp_path / "state.json").read_text())["repos"]["t"]
    assert rs["last_audited_main"] == MAIN and "audit_retry_owed" not in rs
    assert wire.count("state=closed") == 2


def test_checkout_warm_and_changed_blob_only(wire, tmp_path):
    wire.tree = [wire.add_blob(f"f{i}.py", f"x={i}\n".encode())
                 for i in range(3)]
    assert holoci.checkout("x/y", MAIN, tmp_path / "a") == (3, [])
    assert wire.count("/git/blobs/") == 3 and wire.count("/git/trees/") == 1
    assert holoci.checkout("x/y", MAIN, tmp_path / "b") == (3, [])
    assert wire.count("/git/blobs/") == 3        # warm: tree only
    assert (tmp_path / "b" / "f1.py").read_text() == "x=1\n"
    wire.tree[1] = wire.add_blob("f1.py", b"x=99\n")
    holoci.checkout("x/y", "d" * 40, tmp_path / "c")
    assert wire.count("/git/blobs/") == 4        # one changed blob


def test_registry_via_cache_blob_once(wire, tmp_path):
    reg = {"entries": [{"id": "demo"}]}
    wire.tree = [wire.add_blob("ops/fix-registry.json",
                               json.dumps(reg).encode())]
    assert holoci.load_registry("x/y") == reg
    assert holoci.load_registry("x/y") == reg
    assert wire.count("/git/blobs/") == 1


def test_status_write_merge_priority_reads_ci(wire, tmp_path):
    holoci.gh("GET", "/repos/x/y/git/ref/heads/main")
    holoci.post_status(REPO, MAIN, "GREEN", "ok")
    ledger = [json.loads(x) for x in
              (holoci.BROKER_ROOT / "call-ledger.jsonl").read_text().splitlines()
              if json.loads(x).get("kind") == "call"]
    assert [(r["method"], r["priority"]) for r in ledger] == [
        ("GET", "ci"), ("POST", "merge")]


def test_403_marker_recording_once_stop_dead(wire, tmp_path):
    wire.fail_403 = True
    with pytest.raises(gb.RateLimitStop):
        holoci.gh("GET", "/repos/x/y")
    assert holoci.PAUSE_MARKER.exists()
    marker = json.loads(holoci.PAUSE_MARKER.read_text())
    assert marker["status"] == 403 and marker["rate_limit"]["retry_after_seconds"] == 60
    reg = json.loads((holoci.REPAIR_ROOT / "failure-registry.json").read_text())
    events = reg["github-403"]["failures"]
    assert len(events) == 1 and events[0]["event_id"].startswith("broker:403:GET:/repos/x/y:")
    n = len(wire.calls)
    with pytest.raises(gb.RateLimitStop):
        holoci.gh("GET", "/repos/x/y")
    assert len(wire.calls) == n                  # no retry on the wire


def test_recorder_failure_never_loses_stop_dead(tmp_path):
    def bad(*a, **k):
        raise OSError("registry gone")
    b = gb.Broker(lambda *a: (429, {}, None), tmp_path / "b",
                  tmp_path / "PAUSED.json", min_interval=0,
                  failure_recorder=bad)
    with pytest.raises(gb.RateLimitStop):
        b.call("GET", "/x")
    assert (tmp_path / "PAUSED.json").exists()
    assert "failure-record-error" in (tmp_path / "b" / "call-ledger.jsonl").read_text()


def test_daemon_and_once_skip_paused(wire, tmp_path, monkeypatch):
    cfg = {"runs_dir": str(tmp_path / "runs"),
           "state_path": str(tmp_path / "state.json"),
           "poll_seconds": 1, "repos": [REPO]}
    (tmp_path / "cfg.json").write_text(json.dumps(cfg))
    holoci.PAUSE_MARKER.write_text("{malformed")
    monkeypatch.setattr(sys, "argv",
                        ["holoci.py", "--config", str(tmp_path / "cfg.json"),
                         "--once"])
    with pytest.raises(SystemExit) as e:
        holoci.main()
    assert e.value.code == 3 and wire.calls == []

    def stop(_s):
        raise KeyboardInterrupt
    monkeypatch.setattr(holoci.time, "sleep", stop)
    monkeypatch.setattr(sys, "argv",
                        ["holoci.py", "--config", str(tmp_path / "cfg.json"),
                         "--daemon"])
    with pytest.raises(KeyboardInterrupt):
        holoci.main()
    assert wire.calls == []          # daemon skipped the cycle


@pytest.mark.parametrize("content", ['{"reason":"403"}', "{torn"])
def test_install_refuses_under_marker(tmp_path, content):
    marker = tmp_path / "PAUSED.json"; marker.write_text(content)
    fakebin = tmp_path / "bin"; fakebin.mkdir()
    log = tmp_path / "systemctl.log"
    (fakebin / "systemctl").write_text(f'#!/bin/sh\necho called >> {log}\n')
    (fakebin / "systemctl").chmod(0o755)
    here = Path(__file__).parent
    env = dict(os.environ, HOLOCI_PAUSE_MARKER=str(marker),
               PATH=f"{fakebin}:{os.environ['PATH']}")
    r = subprocess.run(["/bin/sh", str(here / "install.sh")],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 3 and "REFUSED" in r.stderr
    assert not log.exists()          # systemd never touched
    # service carries the same gate before ExecStart
    svc = (here / "holoci.service").read_text()
    assert svc.index("ExecStartPre=") < svc.index("ExecStart=/usr/bin/python3")
    assert "github_pause_gate.py" in svc and "RestartPreventExitStatus=3" in svc
    # gate itself: absent is the only CLEAR
    r = subprocess.run([sys.executable, str(here / "github_pause_gate.py"),
                        "--marker", str(tmp_path / "absent.json")],
                       capture_output=True, text=True)
    assert r.returncode == 0

"""The Railway auth path (2026-12-08): the daemon must start and poll
from a token in HOLOCI_GITHUB_TOKEN where no Muse surrogate exists,
and must keep the surrogate path untouched where it does exist.
The plants are the point — no token and no surrogate must fail
loudly at the call, never as a silent unauthenticated request."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import holoci


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"{}"


def _capture(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["req"] = req
        return _Resp()

    monkeypatch.setattr(holoci.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_token_auth_sets_bearer_when_no_surrogate(monkeypatch):
    monkeypatch.setattr(holoci, "dc", None)
    monkeypatch.setenv("HOLOCI_GITHUB_TOKEN", "tok-test-123")
    seen = _capture(monkeypatch)
    assert holoci.gh("GET", "/repos/x/y") == {}
    assert seen["req"].get_header("Authorization") == "Bearer tok-test-123"


def test_no_auth_fails_loudly_not_silently(monkeypatch):
    monkeypatch.setattr(holoci, "dc", None)
    monkeypatch.delenv("HOLOCI_GITHUB_TOKEN", raising=False)
    _capture(monkeypatch)
    try:
        holoci.gh("GET", "/repos/x/y")
    except RuntimeError as e:
        assert "HOLOCI_GITHUB_TOKEN" in str(e)
    else:
        raise AssertionError("gh() without auth must raise, not call unauthenticated")


def test_surrogate_still_wins_where_it_exists(monkeypatch):
    class _Dc:
        def __init__(self):
            self.used = False

        def add_surrogate_to_request(self, req, cred, allowed_hosts=None):
            self.used = True
            req.add_header("X-Surrogate", cred)

    dc = _Dc()
    monkeypatch.setattr(holoci, "dc", dc)
    monkeypatch.setenv("HOLOCI_GITHUB_TOKEN", "tok-must-not-be-used")
    seen = _capture(monkeypatch)
    assert holoci.gh("GET", "/repos/x/y") == {}
    assert dc.used
    assert seen["req"].get_header("Authorization") is None
    # get_header canonicalizes to "X-surrogate"; the value is what matters.
    assert seen["req"].get_header("X-surrogate") == "custom.github"

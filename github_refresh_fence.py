#!/usr/bin/env python3
"""Refresh fence: no ungated in-repo GitHub copy gets installed or run.

2026-12-13 review adoption fault: the workspace callers were
broker-adopted, but the repo still ships direct-to-api.github.com
copies (ops/fetch_tree.py 8 workers, push_any, ci_scope_probe,
ship_pr, tools/repo_doctor, tools/fault_grade), and a cron refresh
from main can overwrite a gated local copy with an ungated one.
A body that says "install only if a gate is present" is prose; this
is the machine check that sentence needs. Run it on the STAGED
refreshed file(s), before install and before execution:

    github_refresh_fence.py <file.py> [...]   # exit 0 green, 2 red

Verdicts, AST-based (comments and docstrings never count, so a
gate mentioned in a comment adopts nothing):
- RED  any direct route, even beside an adopted one: an
  api.github / custom.github / dynamic_credentials string or
  import, a GitHub token env name, or a parallel worker pool
  around a GitHub route. Dead helpers count — a dead surrogate
  helper is one call from live.
- RED  a GitHub route shape (/repos/...) with no adopted call.
- RED  unparseable Python.
- RED  any non-adopted transport call OR reference, variable path
  included (any use of urllib.request/http.client/requests,
  socket.create_connection/socket, subprocess/os/posix/nt
  curl/wget, simple assignment aliases and abspath included,
  fence5; fence6, generalized per the operator's direction: a
  command-position curl/wget literal anywhere in the file beside
  process execution — list/string/append/concat/f-string variables
  included, no constant propagation. Docstrings, comments, help
  prose, and URLs are not command position and stay green; a
  command-shaped error string beside a process call is RED on
  purpose; fence7: process roots and shell shapes enumerated
  realistically once — subprocess, asyncio subprocess and loop
  subprocess_exec/shell methods, pty, pexpect, os/posix/nt, calls
  and executor references (map/Thread target) alike; shell segments
  split on ; & | newline backtick () {} so $(...), <(...), subshells,
  and case branches count, leading keywords/assignments/redirects
  are stripped, and a known wrapper or shell at the head of a
  segment (timeout/sudo/env/xargs/nice/flock/ssh/docker/busybox/
  bash -lc and kin, options and arguments included) or find -exec
  makes a later curl/wget token command position; fence8:
  the command tools themselves enumerated realistically once,
  not curl/wget alone — gh generally (any subcommand, list/string/
  variable/abspath/.exe), hub, the house gh-api CLI, github, ghq,
  HTTP and transfer fetchers (aria2c/axel/xh/http/https/curlie/
  wget2/lynx/w3m/elinks/nc/ncat/netcat/socat/telnet/scp/sftp/ftp/
  lftp/rsync, python -m urllib.request), remote git and openssl
  s_client by cheap file-level pairing (a command-position git
  beside a clone/fetch/pull/push/ls-remote/pack/update token, so
  list form counts; local git status/log/diff/commit and openssl
  hashing stay green, and a remote-shaped label beside local git
  is RED on purpose, as is a bare 'gh'/'https' literal beside a
  process call). Unlisted tools join unlisted wrappers in the
  honest bound below) — a URL that
  arrives in a variable, or a transport
  function assigned/passed instead of called, adopts nothing
  (interim/fence4, 2026-12-13). urllib.error/parse and an
  unused import stay green; transport has no exact position.
  Consequence, plainly: a legitimate non-GitHub network tool
  (pull_house_record's curl to a CLI --url) is RED too; it refreshes
  only under an exact-hash reviewed exception outside this tool.
- RED  a parallel worker pool beside an adopted call, variable path
  included: the adopted call is itself the GitHub route, so no
  /repos/ literal is needed (final, 2026-12-13). Any code
  reference to Thread/ProcessPoolExecutor counts, aliased or not.
- RED  an adopted import shadowed by any non-import binding —
  assignment (plain/tuple/annotated/augmented/attribute/walrus),
  def/class, parameter, for/with/except/comprehension/match target,
  TypeAlias/type parameter, or del — or by a conflicting import.
  Shadowing is RED in itself, never merely un-adopted into a green
  no-route (final). File-wide and order-blind on purpose: a
  refreshed tool has no business rebinding its guard.
- RED  an adopted module or name anywhere except an exact position
  (fence2/fence3, generalized): the only adopted imports are the
  two modules, broker_call/checkout/gh_call.call,
  github_guard.require_unpaused, and GithubPaused; the only uses
  are a direct route/gate call or GithubPaused as an except type.
  A module passed, listed, assigned, inspected, chained, or used
  for any other attribute is RED, as is every other adopted import.
  RED any star import (names unresolvable, evil or typing), and any
  relative or lookalike guard (from .github_guard,
  pkg.github_guard, github_guard.sub) — the adopted guard is the
  exact top-level module only.
- RED  a concurrency, deferred-execution, process, or dynamic-
  execution/reflection class beside a route, by class rather than
  member: threading/_thread, multiprocessing, concurrent, asyncio
  or async syntax, subprocess/pty/os process calls, sched/signal/
  atexit, known parallel libraries; eval/exec/compile/__import__/
  reflection builtins, importlib/runpy/pkgutil/zipimport/code,
  pickle/marshal/ctypes/inspect/operator/ast/types/builtins,
  sys.modules however imported, functools.partial, and dunder
  reflection (attributes and Names). os process calls count under
  posix/nt too. A route-bearing local function likewise may only
  be called directly — never referenced, decorated, hidden in a
  lambda, or deferred in a generator/generator expression.
- GREEN adopted: an exact adopted call resolved through its import
  (github_guard.broker_call/checkout, gh_call.call, or those names
  imported from those modules, aliases included, never shadowed),
  with no direct route. A local function or another object's method
  merely NAMED broker_call/checkout/call adopts nothing (interim
  name-loose fault).
- GREEN no-github-route.

Threat model (the operator's, 2026-12-13): this fence guards refreshed
house tools against drift and accident, not adversarial Python —
the broker's lock/budget/ledger is the runtime defense, and no
static fence closes every disguise. Honest bounds: static analysis
of this file. Deliberate obfuscation (builtins/dunder/sys.modules
tricks beyond the cheap direct shapes above, unlisted libraries,
helpers, process roots, shell wrappers, or command tools,
  hosts built from
chr()/env/decoded bytes), a route-bearing
class method or external caller dispatching or parallelizing an
imported tool, and non-Python files are outside it, and the
canonical broker/guard/service-gate files
themselves carry the host by design — they are never refreshed
through this fence, they are reviewed at exact hash. A hard-gated
direct probe (ci_scope_probe shape) is RED here on purpose: the
repo cure is broker, refuse-legacy, or an exact-hash reviewed
exception outside this tool, never a comment.

— Systems Ops desk · Harbor (Muse)
"""
import ast
import json
import re
import sys
from pathlib import Path

DIRECT_STRINGS = ("api.github", "custom.github", "dynamic_credentials",
                  "BACKUP_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN")
ADOPTED = {"github_guard.broker_call", "github_guard.checkout", "gh_call.call"}
# Transport has no exact position: any reference to these modules
# or under them is RED (urllib.error/parse are not transport), plus
# socket's connection constructors (gethostname etc. stay green).
TRANSPORT_MODULES = ("urllib.request", "http.client", "requests")
TRANSPORT = {"socket.create_connection", "socket.socket"}
POOLS = {"ThreadPoolExecutor", "ProcessPoolExecutor", "Pool", "Thread",
         "Process", "Timer", "start_new_thread"}
ADOPTED_MODULES = {"github_guard", "gh_call"}
DIRECT_CALLS = ADOPTED | {"github_guard.require_unpaused"}
EXCEPTIONS = {"github_guard.GithubPaused", "gh_call.GithubPaused"}
ADOPTED_IMPORTS = ADOPTED_MODULES | DIRECT_CALLS | EXCEPTIONS
CONCURRENCY = {"threading", "_thread", "multiprocessing", "concurrent",
               "asyncio", "subprocess", "pty", "sched", "signal", "atexit",
               "gevent", "eventlet", "greenlet", "trio", "anyio", "joblib",
               "dask", "ray", "celery", "apscheduler"}
DYNAMIC_MODULES = {"importlib", "runpy", "pkgutil", "zipimport", "code",
                   "codeop", "pickle", "marshal", "dill", "cloudpickle",
                   "ctypes", "cffi", "inspect", "types", "operator", "ast",
                   "shelve", "builtins"}
DYNAMIC_BUILTINS = {"eval", "exec", "compile", "__import__", "getattr",
                    "setattr", "delattr", "hasattr", "globals", "locals",
                    "vars", "dir", "breakpoint"}
OS_PROCESS = {"fork", "forkpty", "posix_spawn", "posix_spawnp", "system",
              "popen", "startfile"}


SUBPROCESS_EXECUTORS = {"run", "Popen", "call", "check_call",
                        "check_output", "getoutput", "getstatusoutput"}
PROCESS_METHODS = {"subprocess_exec", "subprocess_shell",
                   "create_subprocess_exec", "create_subprocess_shell"}
SHELLS = {"sh", "bash", "zsh", "dash", "ash", "ksh", "fish", "csh", "tcsh"}
# A known wrapper at the head of a shell segment runs what follows,
# options and arguments included (timeout 5, sudo -u bob, flock f).
WRAPPERS = {"sudo", "doas", "env", "command", "exec", "time", "nohup",
            "xargs", "timeout", "gtimeout", "nice", "stdbuf", "setsid",
            "ionice", "chrt", "taskset", "flock", "watch", "parallel",
            "busybox", "strace", "ltrace", "valgrind", "systemd-run",
            "nsenter", "unshare", "firejail", "bwrap", "chroot",
            "fakeroot", "setarch", "arch", "prlimit", "numactl",
            "runcon", "xvfb-run", "dbus-run-session", "script",
            "caffeinate", "ssh", "runuser", "su", "docker", "podman",
            "kubectl", "uv", "poetry", "pipenv", "npx", "bunx",
            "direnv", "mise", "nix"} | SHELLS
SHELL_KEYWORDS = {"!", "if", "then", "else", "elif", "while", "until",
                  "do", "coproc"}
# fence8: realistic command-position GitHub/network tools, once.
# gh is barred generally, not by subcommand; local git and openssl
# crypto are paired below instead, since both have honest local use.
COMMAND_TOOLS = {"curl", "wget", "wget2", "gh", "hub", "gh-api",
                 "github", "ghq", "aria2c", "axel", "xh", "http",
                 "https", "httpie", "curlie", "lynx", "w3m", "elinks",
                 "nc", "ncat", "netcat", "socat", "telnet", "scp",
                 "sftp", "ftp", "lftp", "rsync"}
GIT_REMOTE = {"clone", "fetch", "pull", "push", "ls-remote",
              "send-pack", "receive-pack", "upload-pack",
              "upload-archive", "update"}


def _process_call(name, called=True):
    """Process execution roots, enumerated once (fence6/fence7):
    subprocess (any call; executor references too, so map/Thread
    target counts), asyncio subprocess, pty.spawn/fork, pexpect, or
    an os/posix/nt process call — os.path, asyncio.sleep, and
    subprocess.PIPE alone never. Loop subprocess_exec/shell methods
    are matched by attribute name in check()."""
    if not name:
        return False
    parts = name.split(".")
    if parts[0] == "subprocess":
        return called or (len(parts) == 2
                          and parts[1] in SUBPROCESS_EXECUTORS)
    if parts[0] == "asyncio":
        return any("subprocess" in x for x in parts[1:])
    if name in ("pty.spawn", "pty.fork") or parts[0] == "pexpect":
        return True
    return parts[0] in ("os", "posix", "nt") and len(parts) == 2 and (
        parts[1] in OS_PROCESS or parts[1].startswith(("exec", "spawn")))


def _command_candidates(s):
    """Command-position basenames in one non-docstring string.
    Segments split on ; & | newline backtick () {} (so $(...),
    `...`, <(...), subshells, brace groups, case branches count);
    leading keywords/assignments/redirects are stripped; the head
    token by basename counts, and a known wrapper/shell head or
    find -exec makes the tokens after it command position too.
    Prose ('the gh tool', 'echo timeout curl', 'find . -name gh'),
    'gh:' errors, curly, and URLs are not."""
    def base(t):
        if "://" in t:
            return None
        t = t.rsplit("/", 1)[-1]
        return t[:-4] if t.endswith(".exe") else t
    found = set()
    for segment in re.split(r"[;&|\n\r`(){}]+", s):
        tokens = [t.strip("\"'") for t in segment.split()]
        tokens = [t for t in tokens if t]
        while tokens:
            t = tokens[0]
            if t in SHELL_KEYWORDS or ("=" in t
                                      and t.split("=", 1)[0].isidentifier()):
                tokens = tokens[1:]
            elif re.match(r"^\d*[<>]", t):
                bare = re.fullmatch(r"\d*(?:>>|>|<<|<)", t)
                tokens = tokens[2 if bare else 1:]
            else:
                break
        if not tokens:
            continue
        head, rest = base(tokens[0]), tokens[1:]
        found.add(head)
        if head == "find":
            rest = rest[next((i for i, t in enumerate(rest)
                              if t in ("-exec", "-execdir")), len(rest)):]
        elif head not in WRAPPERS:
            continue
        found.update(base(t) for t in rest)
    return found - {None}


def _command_literal(s):
    """A barred GitHub/network tool in command position (fence8),
    or the urllib.request module CLI named in a string."""
    return bool(_command_candidates(s) & COMMAND_TOOLS) or \
        "urllib.request" in re.findall(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", s)

def _target_names(node):
    """Local names a binding target rebinds; an attribute/subscript
    target counts against its root (github_guard.broker_call = x)."""
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        return set().union(*(_target_names(e) for e in node.elts)) if node.elts else set()
    if isinstance(node, ast.Starred):
        return _target_names(node.value)
    if isinstance(node, (ast.Attribute, ast.Subscript)):
        while isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        return {node.id} if isinstance(node, ast.Name) else set()
    return set()


def _arg_names(args):
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    return names | {a.arg for a in (args.vararg, args.kwarg) if a}


def _docstring_ids(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and \
                    isinstance(first.value, ast.Constant) and \
                    isinstance(first.value.value, str):
                ids.add(id(first.value))
    return ids


def check(path):
    p = Path(path)
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except Exception as e:
        return {"file": str(p), "verdict": "RED",
                "reasons": [f"unparseable: {type(e).__name__}"]}
    docs = _docstring_ids(tree)
    strings, imports, imported_modules = [], set(), set()
    import_targets, bound, call_nodes = {}, set(), []
    star_any, pool_ref, import_reasons = False, False, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) \
                and isinstance(node.value, (str, bytes)) \
                and id(node) not in docs:
            strings.append(node.value if isinstance(node.value, str)
                           else node.value.decode("utf-8", "ignore"))
        elif isinstance(node, ast.Import):
            for a in node.names:
                imports.add(a.name.split(".")[0]); imported_modules.add(a.name)
                if ADOPTED_MODULES & set(a.name.split(".")) \
                        and a.name not in ADOPTED_MODULES:
                    import_reasons.add(f"lookalike adopted module: {a.name}")
                import_targets.setdefault(a.asname or a.name.split(".")[0], set()).add(
                    a.name if a.asname else a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod:
                imports.add(mod.split(".")[0])
                if not node.level:
                    imported_modules.add(mod)
            if ADOPTED_MODULES & set(mod.split(".")) \
                    and (node.level or mod not in ADOPTED_MODULES):
                import_reasons.add(
                    f"relative/lookalike adopted module: {'.' * node.level}{mod}")
            for a in node.names:
                if a.name == "*":
                    star_any = True
                    continue
                if a.name in ADOPTED_MODULES:
                    # The guard is top-level; importing it FROM anything
                    # (a package, a relative dot) is a lookalike.
                    import_reasons.add(
                        f"relative/lookalike adopted module: {'.' * node.level}{mod}.{a.name}")
                if mod:
                    import_targets.setdefault(a.asname or a.name, set()).add(
                        f"{mod}.{a.name}")
        elif isinstance(node, ast.Call):
            call_nodes.append(node)
        # Every non-import binding, file-wide (final shadowing)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bound.add(node.name); bound |= _arg_names(node.args)
        elif isinstance(node, ast.ClassDef):
            bound.add(node.name)
        elif isinstance(node, ast.Lambda):
            bound |= _arg_names(node.args)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                bound |= _target_names(t)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr,
                               ast.For, ast.AsyncFor, ast.comprehension)):
            bound |= _target_names(node.target)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for i in node.items:
                if i.optional_vars:
                    bound |= _target_names(i.optional_vars)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.Delete):
            for t in node.targets:
                bound |= _target_names(t)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
        elif type(node).__name__ == "TypeAlias":
            bound |= _target_names(node.name)
        elif type(node).__name__ in ("TypeVar", "ParamSpec", "TypeVarTuple"):
            bound.add(node.name)
        if isinstance(node, ast.Name) and node.id in POOLS:
            pool_ref = True
        elif isinstance(node, ast.Attribute) and node.attr in POOLS:
            pool_ref = True
    pool_ref |= any(t.rsplit(".", 1)[-1] in POOLS
                    for ts in import_targets.values() for t in ts)
    alias_targets = {}
    def resolve(func):
        """(possible imported names, root) — bound names still resolve,
        so rebinding urllib cannot hide a transport; adoption below
        additionally requires an unbound, uniquely-imported root."""
        if isinstance(func, ast.NamedExpr):
            func = func.value
        attrs = []
        while isinstance(func, ast.Attribute):
            attrs.insert(0, func.attr); func = func.value
        if not isinstance(func, ast.Name):
            return set(), None
        targets = set(import_targets.get(func.id, ())) \
            | alias_targets.get(func.id, set())
        return ({".".join([t] + attrs) for t in targets}, func.id)
    # Simple assignment aliases of the process roots (fence5/fence7):
    # r = subprocess.run, sp = subprocess, chains included. Only these
    # roots, so adoption/transport resolution is unchanged elsewhere.
    _assigns = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign):
            _assigns += [(t, n.value) for t in n.targets]
        elif isinstance(n, ast.AnnAssign) and n.value is not None:
            _assigns.append((n.target, n.value))
        elif isinstance(n, ast.NamedExpr):
            _assigns.append((n.target, n.value))
    for _ in range(len(_assigns) + 1):
        _changed = False
        for _t, _v in _assigns:
            if isinstance(_t, ast.Name) and isinstance(_v, (ast.Name, ast.Attribute)):
                _new = {x for x in resolve(_v)[0]
                        if x.split(".")[0] in ("subprocess", "os", "posix", "nt",
                                           "asyncio", "pty", "pexpect")}
                if _new - alias_targets.get(_t.id, set()):
                    alias_targets.setdefault(_t.id, set()).update(_new)
                    _changed = True
        if not _changed:
            break
    resolved = [(name, c, root) for c in call_nodes
                for names, root in [resolve(c.func)]
                for name in (names or {None})]
    reasons = []
    for local, targets in import_targets.items():
        if any(t.split(".")[0] in ADOPTED_MODULES for t in targets) \
                and (local in bound or len(targets) > 1):
            reasons.append(f"adopted import shadowed: {local}")
    if star_any:
        reasons.append("star import (names unresolvable)")
    reasons.extend(import_reasons)
    # Adopted modules/names have exact positions only (fence3):
    # a direct route/gate call, or GithubPaused as an except type.
    adopted_locals = {local for local, targets in import_targets.items()
                      if any(t.split(".")[0] in ADOPTED_MODULES for t in targets)}
    for targets in import_targets.values():
        for t in targets:
            if t.split(".")[0] in ADOPTED_MODULES and t not in ADOPTED_IMPORTS:
                reasons.append(f"unadopted adopted-module import: {t}")
    allowed_ids = set()
    def allow(expr):
        while isinstance(expr, ast.Attribute):
            allowed_ids.add(id(expr)); expr = expr.value
        allowed_ids.add(id(expr))
    for c in call_nodes:
        if resolve(c.func)[0] & DIRECT_CALLS:
            allow(c.func)
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is not None:
            elts = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
            for e in elts:
                if resolve(e)[0] & EXCEPTIONS:
                    allow(e)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in adopted_locals \
                and id(node) not in allowed_ids:
            reasons.append(f"adopted module/name outside exact position: {node.id}")
    if "dynamic_credentials" in imports:
        reasons.append("imports dynamic_credentials (surrogate)")
    for s in strings:
        for d in DIRECT_STRINGS:
            if d in s:
                reasons.append(f"direct route string: {d}")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)):
            for name in resolve(node)[0]:
                if name in TRANSPORT or any(
                        name == m or name.startswith(m + ".")
                        for m in TRANSPORT_MODULES):
                    reasons.append("non-adopted transport reference: "
                                   f"{name} (variable path counts)")
    # fence6: no constant propagation — a command-position
    # curl/wget literal anywhere beside process execution is RED,
    # so a command built in a variable adopts nothing either.
    _process = any(_process_call(name) for name, _c, _r in resolved) or any(
        (isinstance(n, ast.Attribute) and n.attr in PROCESS_METHODS)
        or (isinstance(n, (ast.Name, ast.Attribute)) and any(
            _process_call(name, called=False) for name in resolve(n)[0]))
        for n in ast.walk(tree))
    _candidates = set().union(*(_command_candidates(s) for s in strings)) \
        if strings else set()
    _tokens = {t for s in strings
               for t in re.findall(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", s)}
    if _process and (any(_command_literal(s) for s in strings)
                     or ("git" in _candidates and _tokens & GIT_REMOTE)
                     or ("openssl" in _candidates
                         and "s_client" in _tokens)):
        reasons.append("non-adopted transport call: subprocess/os "
                       "GitHub/network CLI tool")
    adopted = any(name in ADOPTED and root not in bound
                  and len(import_targets.get(root, ())) == 1
                  for name, _c, root in resolved)
    # An adopted call is itself the GitHub route (final): a pool
    # beside broker_call('GET', p) needs no /repos/ literal to be RED.
    route = adopted or bool(adopted_locals) or bool(reasons) or any(
        "/repos/" in s or "github" in s.lower() for s in strings)
    if route:
        if pool_ref:
            reasons.append("parallel worker pool around a GitHub route")
        roots = {m.split(".")[0] for m in imported_modules}
        for m in sorted(roots & CONCURRENCY):
            reasons.append(f"concurrency/deferred/process class beside route: {m}")
        for m in sorted(roots & DYNAMIC_MODULES):
            reasons.append(f"dynamic execution/reflection class beside route: {m}")
        if any(isinstance(n, (ast.AsyncFunctionDef, ast.Await, ast.AsyncFor,
                              ast.AsyncWith)) for n in ast.walk(tree)):
            reasons.append("async syntax beside a GitHub route")
        for n in ast.walk(tree):
            if isinstance(n, ast.Name) and n.id in DYNAMIC_BUILTINS:
                reasons.append(f"dynamic builtin beside route: {n.id}")
            if isinstance(n, ast.Name) and n.id.startswith("__") \
                    and n.id.endswith("__") \
                    and n.id not in ("__name__", "__file__", "__doc__"):
                reasons.append(f"dunder reflection beside route: {n.id}")
            if isinstance(n, ast.Attribute) and n.attr.startswith("__") \
                    and n.attr.endswith("__") \
                    and n.attr not in ("__name__", "__file__", "__doc__"):
                reasons.append(f"dunder reflection beside route: {n.attr}")
            if isinstance(n, (ast.Name, ast.Attribute)):
                if "sys.modules" in resolve(n)[0]:
                    reasons.append("sys.modules beside route")
                for name in resolve(n)[0]:
                    mod, _, leaf = name.rpartition(".")
                    if mod in ("os", "posix", "nt") and (leaf in OS_PROCESS
                                        or leaf.startswith(("exec", "spawn"))):
                        reasons.append(f"os process class beside route: {name}")
                    if name == "functools.partial":
                        reasons.append("functools.partial beside route")
        # Route-bearing local functions, transitively: direct calls
        # only, never a callback/reference/decorator/lambda.
        def own(node):
            for child in ast.iter_child_nodes(node):
                yield child
                if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                          ast.Lambda, ast.ClassDef)):
                    yield from own(child)
        defs = {}
        for n in ast.walk(tree):
            if isinstance(n, ast.FunctionDef):
                defs.setdefault(n.name, []).append(n)
        route_calls = {id(c) for c in call_nodes if resolve(c.func)[0] & ADOPTED}
        def local_calls(nodes):
            return {n.func.id for n in nodes if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Name) and n.func.id in defs}
        bearing = set()
        changed = True
        while changed:
            changed = False
            for name, nodes in defs.items():
                if name in bearing:
                    continue
                body = [x for d in nodes for x in own(d)]
                if any(id(x) in route_calls for x in body) \
                        or local_calls(body) & bearing:
                    bearing.add(name); changed = True
        direct_ids = {id(c.func) for c in call_nodes}
        for n in ast.walk(tree):
            if isinstance(n, ast.Name) and n.id in bearing and id(n) not in direct_ids:
                reasons.append(f"route-bearing function referenced: {n.id}")
            if isinstance(n, ast.Lambda):
                body = list(ast.walk(n))
                if any(id(x) in route_calls for x in body) \
                        or local_calls(body) & bearing:
                    reasons.append("route-bearing lambda")
        for name in bearing:
            if any(d.decorator_list for d in defs[name]):
                reasons.append(f"decorated route-bearing function: {name}")
            if any(isinstance(x, (ast.Yield, ast.YieldFrom))
                   for d in defs[name] for x in own(d)):
                reasons.append(f"route-bearing generator: {name}")
        for n in ast.walk(tree):
            if isinstance(n, ast.GeneratorExp):
                body = list(ast.walk(n))
                if any(id(x) in route_calls for x in body) \
                        or local_calls(body) & bearing:
                    reasons.append("route-bearing generator expression")
    reasons = sorted(set(reasons))
    if reasons:
        return {"file": str(p), "verdict": "RED", "reasons": reasons,
                "adopted_call_also_present": adopted}
    if route and not adopted:
        return {"file": str(p), "verdict": "RED",
                "reasons": ["GitHub route shape, no exact adopted broker/gh_call call"]}
    return {"file": str(p), "verdict": "GREEN",
            "reasons": ["adopted" if adopted else "no-github-route"]}


def main(argv):
    if not argv:
        print("usage: github_refresh_fence.py <file.py> [...]", file=sys.stderr)
        return 2
    results = [check(a) for a in argv]
    for r in results:
        print(json.dumps(r))
    return 2 if any(r["verdict"] == "RED" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

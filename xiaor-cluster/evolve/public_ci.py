"""Shared public-repo checks for staging and GitHub sync (also sent to the Mac via SSH)."""
from __future__ import annotations

import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import tempfile

PUBLIC_REPO_CLUSTER_TESTS = (
    "tests/test_codex_task.py",
    "tests/test_xiaor_agy_task.py",
    "tests/test_xiaor_tunables.py",
    "tests/test_xiaor_agy_guard.py",
    "tests/test_xiaor_cluster_core.py",
    "tests/test_xiaor_workbench_sync.py",
    "tests/test_xiaor_evolve.py",
    "tests/test_repo_tooling.py",
    "tests/test_xiaor_github_sync.py",
    "tests/test_xiaor_perf_and_models.py",
    "tests/test_xiaor_rag_episodes_evolve.py",
)
PUBLIC_SYNC_FILE_RE = re.compile(
    r"^(?:instructions\.md|[A-Za-z0-9_][A-Za-z0-9_.-]*\.py|tests/(?:__init__|test_[A-Za-z0-9_]+)\.py)\Z"
)
ROUTER_CORE = "xiaor-cluster/router-core"
NO_PYTEST = "Public CI gate failed-closed: no Python interpreter with pytest available"


def _host_home() -> Path:
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        return Path.home()


def _ci_env(tmp: str, python: str) -> dict[str, str]:
    # HOME stays isolated. Only add the host's tool directories, not its entire PATH.
    home = _host_home()
    paths = [
        str(Path(python).parent),
        str(home / "opt/bin"),
        str(home / "opt/node/bin"),
        str(home / ".npm-global/bin"),
        str(home / ".local/bin"),
    ]
    for tool in ("node", "ruff"):
        executable = shutil.which(tool)
        if executable:
            paths.append(str(Path(executable).absolute().parent))
    paths.extend((*os.defpath.split(os.pathsep), "/usr/local/bin", "/opt/homebrew/bin"))
    return {
        "PATH": os.pathsep.join(dict.fromkeys(paths)),
        "HOME": tmp,
        "TMPDIR": tmp,
        "XIAOR_SKIP_PUBLIC_CI_GATE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
    }


def is_ci_infra_error(output: str) -> bool:
    """Identify setup failures that editing a router candidate cannot fix."""
    if any(line.strip() == "NO_PYTEST" or line.lstrip().startswith("Public CI gate failed-closed")
           for line in output.splitlines()):
        return True
    return "No such file or directory: 'node'" in output and not shutil.which("node")


def find_ci_python(home: Path, repo: Path) -> str:
    """Probe outside the checkout so a local pytest.py cannot satisfy the import."""
    candidates = [
        os.environ.get("XIAOR_CI_PYTHON", "").strip(),
        home / "router/evolve/ci-venv/bin/python",
        "/data/agents/router/evolve/ci-venv/bin/python",
        "/data/agents/workbench/.venv/bin/python",
        repo / ".venv/bin/python",
    ]
    # A linked worktree shares Git metadata with the checkout that owns the venv.
    try:
        common = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
        if common:
            candidates.append((repo / common).resolve().parent / ".venv/bin/python")
    except (OSError, subprocess.SubprocessError):
        pass
    host = _host_home()
    candidates.extend([
        sys.executable,
        host / ".local/bin/python3.12",
        host / ".local/bin/python3.11",
        "/opt/homebrew/bin/python3",
    ])
    seen = set()
    with tempfile.TemporaryDirectory(prefix="xiaor-ci-probe-") as tmp:
        for candidate in candidates:
            if not candidate:
                continue
            python = shutil.which(os.path.expanduser(candidate))
            if not python:
                continue
            # Resolving the symlink would lose a virtualenv's interpreter identity.
            python = os.path.abspath(python)
            if python in seen:
                continue
            seen.add(python)
            try:
                probe = subprocess.run(
                    [python, "-c", "import sys, pytest; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"],
                    cwd=tmp, env=_ci_env(tmp, python),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=15, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if probe.returncode == 0:
                return python
    return ""


def find_host_tool(name: str, ci_py: str = "") -> str:
    """Locate tools even when the non-interactive SSH PATH omits user installs."""
    found = shutil.which(name)
    if found:
        return os.path.abspath(found)
    home = _host_home()
    candidates = [home / "opt/bin" / name, home / ".local/bin" / name]
    if ci_py:
        candidates.append(Path(ci_py).with_name(name))
    candidates.extend([Path("/opt/homebrew/bin") / name, Path("/usr/local/bin") / name])
    for tool in candidates:
        if tool.is_file() and os.access(tool, os.X_OK):
            return str(tool.absolute())
    return ""


def _bounded_output(output: str) -> str:
    if len(output) <= 10000:
        return output
    return output[:5000] + "\n... [truncated] ...\n" + output[-5000:]


def run_contracts(wt: Path, ci_py: str, *, ruff_bin: str, stage_overlay: bool = False,
                  gitleaks_bin: str | None = None) -> dict:
    """Check the publishable tree, both as a staged overlay and as a sync commit."""
    workflow_path = wt / ".github/workflows/ci.yml"
    workflow = workflow_path.read_text(encoding="utf-8") if workflow_path.is_file() else ""
    if os.getenv("XIAOR_DISABLE_RUFF_LINT") == "1":
        ruff_bin = ""
    elif "ruff check" in workflow and not ruff_bin:
        return {"ok": False, "output": "Public CI gate failed-closed: ruff required by workflow is missing"}

    if "gitleaks" in workflow:
        if gitleaks_bin is None:
            gitleaks_bin = find_host_tool("gitleaks", ci_py)
        if not gitleaks_bin and os.getenv("XIAOR_REQUIRE_GITLEAKS") == "1":
            return {"ok": False, "output": "Public CI gate failed-closed: gitleaks required by workflow is missing"}
    else:
        gitleaks_bin = ""

    tests = [path for path in PUBLIC_REPO_CLUSTER_TESTS if (wt / path).is_file()]
    if not tests:
        return {"ok": False, "output": "Public CI gate failed-closed: no cluster contract tests found"}
    steps = []
    scan_secrets = (wt / "scripts/scan_secrets.py").is_file()
    if stage_overlay and (scan_secrets or gitleaks_bin):
        steps.append(("git add", ["git", "-C", str(wt), "add", "-A", "--", ROUTER_CORE], 60))
    if gitleaks_bin:
        scope = "--staged" if stage_overlay else "--log-opts=-1"
        steps.append(("gitleaks", [gitleaks_bin, "git", scope, "--redact", "--no-banner", str(wt)], 90))
    if scan_secrets:
        steps.append(("scan_secrets", [ci_py, "-B", "scripts/scan_secrets.py"], 90))
    if ruff_bin:
        steps.append(("ruff", [ruff_bin, "check", "--select", "F", "--no-cache", ROUTER_CORE], 60))
    companion = wt / ROUTER_CORE / "tests"
    if companion.is_dir() and any(companion.glob("test_*.py")):
        steps.append(("unittest", [ci_py, "-m", "unittest", "discover", "-s", f"{ROUTER_CORE}/tests"], 300))
    steps.append(("pytest", [ci_py, "-m", "pytest", "-q", *tests], 900))

    with tempfile.TemporaryDirectory(prefix="xiaor-ci-home-") as tmp:
        env = _ci_env(tmp, ci_py)
        for name, command, timeout in steps:
            try:
                proc = subprocess.run(
                    command, cwd=wt, env={**env, "PYTHONPATH": ROUTER_CORE} if name == "unittest" else env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", timeout=timeout, umask=0o077, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return {"ok": False, "output": f"{name}: {_bounded_output(str(exc))}"}
            if proc.returncode:
                return {"ok": False, "output": f"{name} failed ({proc.returncode})\n{_bounded_output(proc.stdout)}"}
    return {"ok": True, "output": _bounded_output(proc.stdout)}


def run_pre_push_ci(wt: Path, home: Path | None = None) -> dict:
    """A gate error is terminal for this queued release, including setup failures."""
    try:
        if home is None:
            home = Path(os.environ.get("XIAOR_HOME") or "~/.xiaor").expanduser()
        ci_py = find_ci_python(home, wt)
        if not ci_py:
            return {"ok": False, "blocked_ci": True, "reason": NO_PYTEST}
        ruff = find_host_tool("ruff", ci_py)
        result = run_contracts(wt, ci_py, ruff_bin=ruff)
        if result["ok"]:
            return {"ok": True}
        reason = result["output"]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        reason = str(exc)
    return {"ok": False, "blocked_ci": True, "reason": _bounded_output(reason)}

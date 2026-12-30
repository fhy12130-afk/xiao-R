import importlib
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    return tmp_path


@pytest.fixture
def scanner(repo):
    (repo / "scripts").mkdir()
    script = repo / "scripts" / "scan_secrets.py"
    shutil.copyfile(ROOT / "scripts" / script.name, script)
    return [sys.executable, "-B", script]


def test_secret_scan_checks_tracked_unicode_paths_and_redacts_values(repo, scanner):
    # Force Git's default quoting even on machines configured for raw UTF-8.
    subprocess.run(["git", "config", "core.quotePath", "true"], cwd=repo, check=True)
    document = repo / "中文说明.md"
    token = "ghp_" + "A" * 36
    document.write_text(f"使用说明\nexample: {token}\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", document.name], cwd=repo, check=True)

    result = subprocess.run(scanner, cwd=repo, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert f"{document.name}:2" in result.stdout.splitlines()
    assert token not in result.stdout + result.stderr


def test_secret_scan_exempts_only_the_exact_fixture_match(repo, scanner):
    fixture = repo / "tests" / "test_m1_gateway_events.py"
    fixture.parent.mkdir()
    example = 'secret="sk-' + 'super-secret"'
    fixture.write_text(example, encoding="utf-8")
    subprocess.run(["git", "add", "--", fixture.relative_to(repo)], cwd=repo, check=True)
    subprocess.run(scanner, cwd=repo, check=True)

    # Even a known fixture can have a second credential on the very same line.
    second = "sk-" + "B" * 32
    fixture.write_text(f'{example} token="{second}"', encoding="utf-8")
    result = subprocess.run(scanner, cwd=repo, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert "tests/test_m1_gateway_events.py:1" in result.stdout.splitlines()
    assert second not in result.stdout + result.stderr


@pytest.mark.parametrize("path", sorted((ROOT / ".github" / "workflows").glob("*.yml")), ids=lambda p: p.name)
def test_workflow_yaml(path):
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(workflow["jobs"], dict) and workflow["jobs"]


def test_cluster_ci_matches_both_publication_gates_and_quality_exclusions():
    checks = importlib.import_module("xiaor-cluster.evolve.public_ci")
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]

    def pytest_files(job):
        command, = (step["run"] for step in jobs[job]["steps"]
                    if step.get("run", "").startswith("python -m pytest -q"))
        return shlex.split(command.replace("\\\n", " "))[4:]

    tests = list(checks.PUBLIC_REPO_CLUSTER_TESTS)
    assert pytest_files("xiaor-cluster-ci") == tests
    assert pytest_files("quality") == [f"--ignore={path}" for path in tests]
    assert set(tests) == {path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").glob("test_xiaor_*.py")} | {
        "tests/test_codex_task.py", "tests/test_repo_tooling.py",
    }


def test_gitignore_keeps_examples_and_excludes_local_files(repo):
    shutil.copyfile(ROOT / ".gitignore", repo / ".gitignore")
    ignored = [
        "xiaor.yaml",
        "config/xiaor.yaml",
        "node_modules/pkg/index.js",
        "frontend/node_modules/pkg/index.js",
        ".env.production",
        "config/.env.local",
        "xiaor-cluster/desktop-app/tauri/src-tauri/target/release/app",
        "desktop/src-tauri/target/release/app",
        "dist-win/setup.exe",
        "icons/router.icns.tmp",
        "assets/.DS_Store",
    ]
    examples = ["xiaor-cluster/examples/xiaor.example.yaml", "config/xiaor.yaml.tmpl"]
    result = subprocess.run(
        ["git", "-c", f"core.excludesFile={os.devnull}", "check-ignore", "--stdin"],
        cwd=repo,
        input="\n".join(ignored + examples) + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert set(result.stdout.splitlines()) == set(ignored)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", "http://127.0.0.1:8788"),
        ("https://Example.org:443/", "https://example.org"),
        ("http://[::1]:8788", "http://[::1]:8788"),
        ("https://bücher.example", "https://xn--bcher-kva.example"),
        ("https://user:password@example.org", None),
        ("http://@example.org", None),
        ("https://example.org/path", None),
        ("https://example.org/path/..", None),
        ("https://example.org//", None),
        ("https://example.org?", None),
        ("https://example.org/?a=b", None),
        ("https://example.org#", None),
        ("https://example.org/#frag", None),
        ("https://example.org\\path", None),
        ("ftp://example.org", None),
        ("https://example.org:65536", None),
    ],
)
def test_router_desktop_workflow_origin(tmp_path, raw, expected):
    workflow = yaml.safe_load((ROOT / ".github/workflows/build-router-desktop.yml").read_text())
    step = next(s for s in workflow["jobs"]["build-windows"]["steps"] if "DEFAULT_URL" in s.get("env", {}))
    index = tmp_path / "xiaor-cluster/desktop-app/tauri/frontend/index.html"
    index.parent.mkdir(parents=True)
    original = (ROOT / index.relative_to(tmp_path)).read_text(encoding="utf-8")
    index.write_text(original, encoding="utf-8")
    result = subprocess.run(
        [step["shell"]], input=step["run"], text=True, cwd=tmp_path,
        env={**os.environ, "DEFAULT_URL": raw}, capture_output=True,
    )
    if expected is None:
        assert result.returncode != 0
        assert index.read_text(encoding="utf-8") == original
    else:
        assert result.returncode == 0, result.stderr
        assert f'data-default-url="{expected}"' in index.read_text(encoding="utf-8")


def test_world_state_uses_site_probe_config(tmp_path, monkeypatch):
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    from types import SimpleNamespace

    config = tmp_path / "xiaor.yaml"
    config.write_text(
        "world_state:\n  hub_label: research-hub\n  services: [lab.timer]\n"
        "  nas_host: storage\n  nas_volumes: ['/data/disk one']\n"
        "  nas_pipeline_dir: '/data/job queue'\n  clearml_queues: [training]\n"
    )
    monkeypatch.setenv("XIAOR_CONFIG", str(config))
    monkeypatch.setenv("XIAOR_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XIAOR_NAS_HOST", raising=False)
    monkeypatch.delenv("XIAOR_WIN_HOST", raising=False)
    loader = SourceFileLoader("world_state", str(ROOT / "xiaor-cluster/control-plane/world-state"))
    world = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(world)
    monkeypatch.setitem(sys.modules, "router_core", SimpleNamespace(systems=lambda: []))
    monkeypatch.setattr(world, "CLEARML_PY", sys.executable)
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        output = "active" if cmd[0] == "systemctl" else "{}"
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    monkeypatch.setattr(world.subprocess, "run", run)
    infra = world.probe_infra()
    assert infra["services"] == {"lab.timer": "active"}
    assert "research-hub" in world.render_md({"infra": infra}, "infra")
    assert world.probe_hpc()["nas"]["configured"]
    cmd = next(cmd[-1] for cmd in calls if "storage" in cmd)
    assert "'/data/disk one'" in cmd and "'/data/job queue'/role" in cmd
    world.probe_gpu()
    assert any(cmd[:2] == [sys.executable, "-c"] and cmd[-1] == '["training"]' for cmd in calls)


def test_chat_default_model_change_sends_empty_patch(tmp_path):
    # The browser loads these .js files as ES modules.
    shutil.copytree(ROOT / "xiaor-cluster/workbench/static/js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}')
    script = """
import assert from 'node:assert/strict';

globalThis.document = {
  documentElement: { getAttribute: () => null },
  addEventListener() {},
  getElementById: () => null,
};
const { initChat } = await import('./js/tabs/chat.js');
const patches = [];
globalThis.fetch = async (url, options) => {
  patches.push([url, options.method, JSON.parse(options.body)]);
  return Response.json({ ok: true });
};

let select;
const footer = {
  set innerHTML(html) {
    assert.ok(html.includes('<option value="">默认模型</option>'));
    select = new EventTarget();
  },
  querySelector: id => id === '#chat-sel-model' ? select : null,
};
initChat({ querySelector: id => id === '#chat-composer-foot' ? footer : null });
for (const model of ['gpt-5.4', '']) {
  select.value = model;
  select.dispatchEvent(new Event('change'));
  await new Promise(resolve => setImmediate(resolve));
}
assert.deepEqual(patches, [
  ['/api/chat/targets/router/config', 'PATCH', { model: 'gpt-5.4' }],
  ['/api/chat/targets/router/config', 'PATCH', { model: '' }],
]);
"""
    subprocess.run(["node", "--input-type=module"], cwd=tmp_path, input=script, text=True, check=True)

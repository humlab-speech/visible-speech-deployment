"""base_image_build_args: release.json must own the Node base of external services.

Pins the 2026-12 council outcome: session-manager's ARG-parameterised base is
injected from release.json images.tratt-build at build time (upstream default
is stale), the injection asserts the ARG still exists in the Dockerfile
(silent revert to the stale default is the failure mode), and scan_base_images
expands ${VAR} FROM lines (ledger override, else ARG default) instead of
probing the registry for the literal '${NODE_IMAGE}'.
"""

import json
from types import SimpleNamespace

import pytest

import vispctl.build as build_mod
import vispctl.images as images_mod
from vispctl.exceptions import BuildError


class _CaptureRunner:
    def __init__(self):
        self.cmds = []

    def run(self, cmd, check=False, **kwargs):
        self.cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def run_quiet(self, cmd, **kwargs):
        self.cmds.append(list(cmd))
        return 1, "", ""


def _repo(tmp_path, node_ref="docker.io/library/node:9.9.9-test", with_arg=True):
    (tmp_path / "release.json").write_text(json.dumps({"version": "0.0.0", "images": {"tratt-build": node_ref}}))
    ctx = tmp_path / "external" / "session-manager"
    ctx.mkdir(parents=True)
    lines = ["# test dockerfile\n"]
    if with_arg:
        lines.append("ARG NODE_IMAGE=docker.io/library/node:0.0.0-old\n")
    lines += ["FROM ${NODE_IMAGE} AS dependencies\n", "RUN true\n", "FROM ${NODE_IMAGE}\n", "RUN true\n"]
    (ctx / "Dockerfile").write_text("".join(lines))
    return ctx


def _cfg(ctx):
    return dict(build_mod.BUILD_CONFIGS["session-manager"], context=str(ctx))


def test_build_injects_ledger_node(tmp_path, monkeypatch):
    ctx = _repo(tmp_path)
    monkeypatch.setattr(build_mod, "get_config", lambda: SimpleNamespace(project_dir=tmp_path))
    runner = _CaptureRunner()
    assert build_mod.BuildManager(runner).build_image("session-manager", _cfg(ctx)) is True
    assert "NODE_IMAGE=docker.io/library/node:9.9.9-test" in runner.cmds[-1]


def test_build_raises_when_ledger_key_missing(tmp_path, monkeypatch):
    ctx = _repo(tmp_path)
    (tmp_path / "release.json").write_text('{"version":"0","images":{}}')
    monkeypatch.setattr(build_mod, "get_config", lambda: SimpleNamespace(project_dir=tmp_path))
    with pytest.raises(BuildError, match="images.tratt-build"):
        build_mod.BuildManager(_CaptureRunner()).build_image("session-manager", _cfg(ctx))


def test_build_raises_when_dockerfile_lost_the_arg(tmp_path, monkeypatch):
    ctx = _repo(tmp_path, with_arg=False)
    monkeypatch.setattr(build_mod, "get_config", lambda: SimpleNamespace(project_dir=tmp_path))
    with pytest.raises(BuildError, match="ARG NODE_IMAGE"):
        build_mod.BuildManager(_CaptureRunner()).build_image("session-manager", _cfg(ctx))


def _scan(tmp_path, configs):
    monkey = images_mod.ImageManager(_CaptureRunner(), configs)
    orig = images_mod.get_config
    images_mod.get_config = lambda: SimpleNamespace(project_dir=tmp_path)
    try:
        return monkey.scan_base_images()
    finally:
        images_mod.get_config = orig


def test_scan_expands_ledger_override(tmp_path):
    ctx = _repo(tmp_path, node_ref="docker.io/library/node:9.9.9-test")
    cfgs = {"session-manager": _cfg(ctx)}
    bases = _scan(tmp_path, cfgs)
    assert "node:9.9.9-test" in bases
    assert not any("${" in k for k in bases)


def test_scan_falls_back_to_arg_default_without_mapping(tmp_path):
    ctx = _repo(tmp_path)
    bases = _scan(tmp_path, {})  # no build_configs -> ARG default used, never the literal
    assert "node:0.0.0-old" in bases
    assert not any("${" in k for k in bases)

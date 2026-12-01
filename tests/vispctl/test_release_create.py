"""Tests for ``./visp.py release create`` (vispctl.release_create)."""

import json
import subprocess
from pathlib import Path

import pytest

from vispctl.exceptions import ConfigError
from vispctl.release_create import create_release, release_tags
from vispctl.versions import DEFAULT_VERSIONS_CONFIG

MONGO = "docker.io/library/mongo:6.0.27"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _init(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "T")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "config", "tag.gpgsign", "false")


def _commit(path: Path, name: str, text: str, msg: str) -> str:
    (path / name).write_text(text)
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", msg)
    return _git(path, "rev-parse", "HEAD")


@pytest.fixture
def project(tmp_path):
    """A deployment repo with a 1.0.0 release.json and every component cloned from a local origin."""
    proj = tmp_path / "proj"
    _init(proj)
    for mode in ("dev", "prod"):
        (proj / "quadlets" / mode).mkdir(parents=True)
        (proj / "quadlets" / mode / "mongo.container").write_text(f"[Container]\nImage={MONGO}\n")
    (proj / "docker" / "tratt").mkdir(parents=True)
    (proj / "docker" / "tratt" / "Dockerfile").write_text(
        f"RUN git clone https://github.com/example/TRATT.git . && git checkout {'a' * 40}\n"
    )
    (proj / ".gitignore").write_text("external/\n")

    shas = {}
    for name in DEFAULT_VERSIONS_CONFIG:
        seed = tmp_path / "seeds" / name
        _init(seed)
        _commit(seed, "f", "1", "first")
        bare = tmp_path / "origins" / f"{name}.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True)
        work = proj / "external" / name
        subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
        _git(work, "config", "user.email", "t@example.com")
        _git(work, "config", "user.name", "T")
        shas[name] = _git(work, "rev-parse", "HEAD")

    manifest = {
        "visp": "1.0.0",
        "components": {n: {"ref": s} for n, s in shas.items()},
        "images": {"mongo": MONGO},
    }
    (proj / "release.json").write_text(json.dumps(manifest, indent=2) + "\n")
    _git(proj, "add", ".")
    _git(proj, "commit", "-q", "-m", "init")
    _git(proj, "tag", "-a", "v1.0.0", "-m", "VISP 1.0.0")
    return proj


def _manifest(proj):
    return json.loads((proj / "release.json").read_text())


def _push_new_commit(proj, name, branch="main"):
    work = proj / "external" / name
    if branch != "main":
        _git(work, "checkout", "-q", "-b", branch)
    sha = _commit(work, "f", "2", "second")
    _git(work, "push", "-q", "origin", branch)
    return sha


def test_creates_commit_and_tag_from_checkouts(project, capsys):
    sha = _push_new_commit(project, "session-manager", branch="fix/thing")
    for mode in ("dev", "prod"):
        (project / "quadlets" / mode / "mongo.container").write_text(
            "[Container]\nImage=docker.io/library/mongo:7.0.1\n"
        )
    _git(project, "commit", "-qam", "bump mongo")

    # a pushed feature branch: fetchable, but off trunk, so it needs the flag
    assert create_release(project, "1.1.0", assume_yes=True, fetch=False, allow_off_trunk=True) == 0

    m = _manifest(project)
    assert m["visp"] == "1.1.0"
    assert m["components"]["session-manager"]["ref"] == sha
    assert m["images"]["mongo"] == "docker.io/library/mongo:7.0.1"
    assert release_tags(project) == ["1.0.0", "1.1.0"]
    assert _git(project, "rev-parse", "v1.1.0^{commit}") == _git(project, "rev-parse", "HEAD")
    assert _git(project, "log", "-1", "--format=%s") == "chore(release): VISP 1.1.0"
    assert _git(project, "status", "--porcelain") == ""
    out = capsys.readouterr().out
    assert "[fix/thing]" in out and "git push origin main v1.1.0" in out


def test_default_version_is_next_patch(project):
    assert create_release(project, assume_yes=True, fetch=False) == 0
    assert release_tags(project)[-1] == "1.0.1"


def test_untagged_manifest_version_is_suggested_first(project):
    _git(project, "tag", "-d", "v1.0.0")
    assert create_release(project, assume_yes=True, fetch=False) == 0
    assert release_tags(project) == ["1.0.0"]


def test_refuses_dirty_component_and_changes_nothing(project, capsys):
    (project / "external" / "webclient" / "f").write_text("local edit")
    before = (project / "release.json").read_text()
    assert create_release(project, "1.1.0", assume_yes=True, fetch=False) == 1
    assert "webclient: has uncommitted changes" in capsys.readouterr().out
    assert (project / "release.json").read_text() == before
    assert release_tags(project) == ["1.0.0"]


def test_unpushed_commit_needs_allow_unpushed(project, capsys):
    _commit(project / "external" / "artic", "f", "local", "not pushed")
    assert create_release(project, "1.1.0", assume_yes=True, fetch=False) == 1
    assert "artic" in capsys.readouterr().out
    assert create_release(project, "1.1.0", assume_yes=True, fetch=False, allow_unpushed=True) == 0


def test_refuses_a_pin_on_an_unmerged_branch(project, capsys):
    # what happened with VISP 1.2.2: session-manager was checked out on a pull
    # request's branch, which is pushed (so fetchable) but not merged
    _push_new_commit(project, "session-manager", branch="fix/open-pr")
    before = (project / "release.json").read_text()
    assert create_release(project, "1.1.0", assume_yes=True, fetch=False) == 1
    out = capsys.readouterr().out
    assert "session-manager" in out and "is not on origin/main" in out and "--allow-off-trunk" in out
    assert (project / "release.json").read_text() == before
    assert release_tags(project) == ["1.0.0"]


def test_a_merged_branch_is_on_trunk(project):
    work = project / "external" / "session-manager"
    sha = _push_new_commit(project, "session-manager", branch="fix/merged")
    _git(work, "checkout", "-q", "main")
    _git(work, "merge", "-q", "--no-ff", "-m", "Merge fix/merged", "fix/merged")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", sha)  # the checkout still sits on the branch's commit
    assert create_release(project, "1.1.0", assume_yes=True, fetch=False) == 0
    assert _manifest(project)["components"]["session-manager"]["ref"] == sha


def test_remote_pins_origin_tip_not_local_checkout(project):
    work = project / "external" / "wsrng-server"
    tip = _push_new_commit(project, "wsrng-server")
    _git(work, "checkout", "-q", "HEAD~1")  # local checkout lags behind origin
    assert create_release(project, "1.1.0", remote=True, assume_yes=True, fetch=True) == 0
    assert _manifest(project)["components"]["wsrng-server"]["ref"] == tip


def test_refuses_stray_changes_in_deployment_repo(project, capsys):
    (project / "quadlets" / "prod" / "mongo.container").write_text("[Container]\nImage=x:1\n")
    assert create_release(project, "1.1.0", assume_yes=True, fetch=False) == 1
    assert "quadlets/prod/mongo.container" in capsys.readouterr().out


def test_upgrade_module_is_committed_with_the_release(project):
    (project / "upgrades").mkdir()
    (project / "upgrades" / "1.1.0.py").write_text('"""VISP 1.1.0 — test."""\nSTEPS = []\n')
    assert create_release(project, "1.1.0", assume_yes=True, fetch=False) == 0
    assert "upgrades/1.1.0.py" in _git(project, "show", "--name-only", "--format=", "HEAD")


@pytest.mark.parametrize("version", ["1.0.0", "0.9.0"])
def test_refuses_version_not_newer_than_last_tag(project, version):
    with pytest.raises(ConfigError):
        create_release(project, version, assume_yes=True, fetch=False)


def test_declining_changes_nothing(project):
    before = (project / "release.json").read_text()
    assert create_release(project, "1.1.0", fetch=False, input_fn=lambda _: "n") == 1
    assert (project / "release.json").read_text() == before
    assert release_tags(project) == ["1.0.0"]


# ── pins checked against git (pin_problems) ─────────────────────────────────────


def test_refuses_a_pin_that_drops_what_the_last_release_ran(project, capsys):
    # v1.0.0 pinned artic's tip; a new commit is released, then the checkout goes back
    work = project / "external" / "artic"
    _push_new_commit(project, "artic")
    assert create_release(project, "1.1.0", assume_yes=True, fetch=False) == 0
    _git(work, "checkout", "-q", "HEAD~1")
    assert create_release(project, "1.2.0", assume_yes=True, fetch=False) == 1
    out = capsys.readouterr().out
    assert "artic" in out and "does not contain v1.1.0's pin" in out and "1 commit(s)" in out
    assert release_tags(project) == ["1.0.0", "1.1.0"]


def test_pin_problems_flags_an_unfetchable_or_missing_pin(project):
    from vispctl.release import Manifest
    from vispctl.release_create import pin_problems

    assert pin_problems(Manifest.load(project), project, fetch=False) == []
    local = _commit(project / "external" / "artic", "f", "local", "not pushed")
    m = Manifest.load(project)
    m.components["artic"] = {"ref": local}
    m.components["webclient"] = {"ref": "f" * 40}
    problems = pin_problems(m, project, fetch=False, trunk=False)
    assert any("artic" in p and "no remote branch or tag" in p for p in problems)
    assert any("webclient" in p and "does not exist" in p for p in problems)
    # a tag on origin is enough to fetch it, like a branch
    _git(project / "external" / "artic", "tag", "keep", local)
    assert not any("artic" in p for p in pin_problems(m, project, fetch=False, trunk=False))
    # but it is not on trunk
    assert any("artic" in p and "not on origin/main" in p for p in pin_problems(m, project, fetch=False))
    assert not any("artic" in p for p in pin_problems(m, project, fetch=False, trunk_exempt=frozenset({"artic"})))


def test_a_previously_vendored_pin_counts_as_the_components(project, capsys):
    # TRATT was vendored (pinned in a Dockerfile) before it became a component
    from vispctl.release import Manifest
    from vispctl.release_create import pin_problems

    work = project / "external" / "TRATT"
    old = _git(work, "rev-parse", "HEAD")
    newer = _push_new_commit(project, "TRATT")
    data = _manifest(project)
    data["visp"] = "1.0.1"
    data["components"].pop("TRATT")
    data["vendored"] = {"tratt": {"repo": "x", "ref": newer, "pinned_in": "docker/tratt/Dockerfile"}}
    (project / "release.json").write_text(json.dumps(data, indent=2) + "\n")
    _git(project, "commit", "-qam", "1.0.1")
    _git(project, "tag", "-a", "v1.0.1", "-m", "VISP 1.0.1")

    m = Manifest.load(project)
    m.version = "1.1.0"
    m.components["TRATT"] = {"ref": old}
    assert any("TRATT" in p and "v1.0.1's pin" in p for p in pin_problems(m, project, fetch=False))
    m.components["TRATT"] = {"ref": newer}
    assert pin_problems(m, project, fetch=False) == []

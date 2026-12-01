"""``./visp.py release create``: make a release out of what is checked out right now.

One command instead of new → pin → sync → check → commit → tag:

1. pin every repository under ``external/`` to its checked-out commit (or, with
   ``--remote``, to the tip of origin's default branch),
2. copy the image and vendored pins from ``quadlets/`` and the Dockerfiles,
3. refuse anything a server could not reproduce: uncommitted changes, commits
   that are on no remote branch, a missing repository, a version that is not
   newer than the last release tag; and commits that are not on the
   component's default branch (an unmerged pull request, say),
4. show what changed since the previous release and ask,
5. commit ``release.json`` (and ``upgrades/``) and tag ``v<version>``.

Nothing is pushed — the closing message says what to push.
"""

from __future__ import annotations

import copy
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .exceptions import ConfigError
from .git_repo import GitRepository
from .release import Manifest, check_manifest, is_version, parse_version, sync_manifest
from .runner import Colors, color
from .upgrade import UPGRADES_DIR, discover_upgrades
from .versions import DEFAULT_VERSIONS_CONFIG


@dataclass
class ComponentHead:
    name: str
    sha: str | None = None
    ref: str = "HEAD"
    branch: str | None = None
    subject: str = ""
    problem: str | None = None
    unpushed: bool = False


def _git(project_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=project_dir, capture_output=True, text=True, check=check)


def release_tags(project_dir: Path) -> list[str]:
    """Versions of the ``v<x.y.z>`` tags in the deployment repository, oldest first."""
    out = _git(project_dir, "tag", "--list", "v*", check=False).stdout.split()
    return sorted((t[1:] for t in out if is_version(t[1:])), key=parse_version)


def previous_release_pins(project_dir: Path, before: str | None = None) -> tuple[str | None, dict[str, str]]:
    """The newest ``v*`` tag older than *before* (default: the newest tag) and its pins, per component.

    A release that pinned a component as ``vendored`` (TRATT up to 1.1.2) counts:
    its commit is what the servers ran, whatever the manifest section.
    """
    tags = release_tags(project_dir)
    if before is not None:
        tags = [t for t in tags if parse_version(t) < parse_version(before)]
    if not tags:
        return None, {}
    shown = _git(project_dir, "show", f"v{tags[-1]}:release.json", check=False)
    if shown.returncode != 0:
        return tags[-1], {}
    data = json.loads(shown.stdout)
    pins = {name.lower(): entry.get("ref") for name, entry in (data.get("vendored") or {}).items()}
    pins.update({name.lower(): entry.get("ref") for name, entry in (data.get("components") or {}).items()})
    return tags[-1], {name: ref for name, ref in pins.items() if ref}


def pin_problems(
    manifest: Manifest,
    project_dir: Path,
    fetch: bool = True,
    fetchable: bool = True,
    trunk: bool = True,
    trunk_exempt: frozenset[str] = frozenset(),
) -> list[str]:
    """What ``release check``'s shape checks cannot see: whether the pinned commits work.

    - every pin must exist and be reachable from a branch or tag on origin, or a
      server's ``deploy update`` cannot fetch it;
    - every pin must be on origin's default branch. Being fetchable is not
      enough: a pushed feature branch is fetchable, and pinning it ships
      unmerged code (and a squash merge, deleting the branch, would leave the
      release pointing at a commit no branch holds);
    - every pin must contain the previous release's pin of that component. A pin
      that is older, or on a side branch, silently takes back what the servers
      run today; move it forward (``release pin <name>``).

    *fetchable* False skips the first check (``release create`` makes it itself,
    with ``--allow-unpushed`` as the way out). *trunk* False skips the second
    (``--allow-off-trunk``), as does naming the component in *trunk_exempt*.
    """
    problems: list[str] = []
    since, previous = previous_release_pins(project_dir, before=manifest.version)
    for name, defaults in DEFAULT_VERSIONS_CONFIG.items():
        sha = (manifest.components.get(name) or {}).get("ref")
        repo = GitRepository(str(project_dir / "external" / name), defaults.get("url"))
        if not sha or not repo.is_git_repo():
            if sha:
                problems.append(f"{name}: external/{name} is not cloned, so {sha[:8]} cannot be checked")
            continue
        if fetch:
            try:
                repo.fetch(quiet=True)
            except subprocess.CalledProcessError:
                problems.append(f"{name}: git fetch failed in external/{name}")
                continue
        if repo.run_git(["cat-file", "-e", f"{sha}^{{commit}}"], check=False).returncode != 0:
            problems.append(f"{name}: {sha[:8]} does not exist in external/{name} (fetched from origin)")
            continue
        on_branch = fetchable and repo.run_git(["branch", "-r", "--contains", sha], check=False).stdout.strip()
        on_tag = fetchable and repo.run_git(["tag", "--contains", sha], check=False).stdout.strip()
        if fetchable and not on_branch and not on_tag:
            problems.append(f"{name}: {sha[:8]} is on no remote branch or tag, so servers cannot fetch it")
        if trunk and name not in trunk_exempt:
            problem = _off_trunk_problem(repo, name, sha)
            if problem:
                problems.append(problem)
        before = previous.get(name.lower())
        if before and before != sha:
            known = repo.run_git(["cat-file", "-e", f"{before}^{{commit}}"], check=False).returncode == 0
            if not known:
                problems.append(f"{name}: v{since}'s pin {before[:8]} is not in external/{name}; cannot compare")
            elif repo.run_git(["merge-base", "--is-ancestor", before, sha], check=False).returncode != 0:
                missing = repo.run_git(["rev-list", "--count", f"{sha}..{before}"], check=False).stdout.strip()
                problems.append(
                    f"{name}: {sha[:8]} does not contain v{since}'s pin {before[:8]}"
                    f" ({missing} commit(s) the servers run would be lost)"
                )
    return problems


def _default_branch(repo: GitRepository) -> str | None:
    return repo.get_default_branch() or next((b for b in ("main", "master") if repo.has_remote_branch(b)), None)


def _off_trunk_problem(repo: GitRepository, name: str, sha: str) -> str | None:
    """Why *sha* is not on origin's default branch, or None when it is."""
    branch = _default_branch(repo)
    if branch is None:
        return f"{name}: cannot determine origin's default branch, so {sha[:8]} cannot be checked against it"
    if repo.run_git(["merge-base", "--is-ancestor", sha, f"origin/{branch}"], check=False).returncode == 0:
        return None
    return (
        f"{name}: {sha[:8]} is not on origin/{branch} — merge it first (an open pull request?),"
        " or pass --allow-off-trunk"
    )


def component_heads(external_dir: Path, remote: bool = False, fetch: bool = True) -> list[ComponentHead]:
    """What each external repository would be pinned to, and why it can't be."""
    heads = []
    for name, defaults in DEFAULT_VERSIONS_CONFIG.items():
        head = ComponentHead(name)
        heads.append(head)
        repo = GitRepository(str(external_dir / name), defaults.get("url"))
        if not repo.is_git_repo():
            head.problem = f"external/{name} is not cloned (./visp.py deploy update)"
            continue
        if fetch:
            try:
                repo.fetch(quiet=True)
            except subprocess.CalledProcessError:
                head.problem = f"git fetch failed in external/{name}"
                continue
        if remote:
            branch = _default_branch(repo)
            if branch is None:
                head.problem = "cannot determine origin's default branch"
                continue
            head.ref, head.branch = f"origin/{branch}", branch
        else:
            head.branch = repo.get_current_branch()
            if head.branch == "HEAD":
                head.branch = None
            if repo.is_dirty():
                head.problem = "has uncommitted changes — commit them first (a release pins commits)"
        info = repo.get_commit_info(head.ref)
        if not info:
            head.problem = head.problem or f"cannot read {head.ref}"
            continue
        head.sha, head.subject = info["sha"], info["subject"]
        contains = repo.run_git(["branch", "-r", "--contains", head.sha], check=False)
        head.unpushed = not contains.stdout.strip()
    return heads


def _deploy_repo_problems(project_dir: Path) -> list[str]:
    """Tracked changes outside release.json and upgrades/ would not be part of the release."""
    out = _git(project_dir, "status", "--porcelain", "--untracked-files=no").stdout.splitlines()
    stray = [line[3:] for line in out if not (line[3:] == "release.json" or line[3:].startswith(f"{UPGRADES_DIR}/"))]
    if stray:
        return [
            "the deployment repository has uncommitted changes (commit or stash them):\n      " + "\n      ".join(stray)
        ]
    return []


def _next_patch(version: str) -> str:
    major, minor, patch = parse_version(version)
    return f"{major}.{minor}.{patch + 1}"


def _prompt(input_fn: Callable[[str], str], question: str) -> str | None:
    """Ask; None when there is no one to answer (EOF)."""
    try:
        return input_fn(question).strip()
    except EOFError:
        print()
        return None


def _ask(input_fn: Callable[[str], str], question: str) -> bool:
    return (_prompt(input_fn, f"{question} [y/N] ") or "").lower() in ("y", "yes")


def create_release(
    project_dir: Path,
    version: str | None = None,
    remote: bool = False,
    allow_unpushed: bool = False,
    allow_off_trunk: bool = False,
    commit: bool = True,
    assume_yes: bool = False,
    fetch: bool = True,
    input_fn: Callable[[str], str] = input,
) -> int:
    project_dir = Path(project_dir)
    manifest = Manifest.load(project_dir)
    previous = Manifest(manifest.path, copy.deepcopy(manifest.data))
    tags = release_tags(project_dir)
    last_tag = tags[-1] if tags else None

    # ── which version ───────────────────────────────────────────────────────────
    if version is None:
        # The manifest's version is still free if it was never tagged (e.g. the 1.0.0 baseline).
        free = manifest.version if is_version(manifest.version) and manifest.version not in tags else None
        suggestion = free or _next_patch(last_tag or manifest.version)
        if assume_yes:
            version = suggestion
        else:
            answer = _prompt(input_fn, f"Version for this release [{suggestion}]: ")
            if answer is None:
                print("Cancelled — no version given (pass it as an argument, or -y for the suggestion).")
                return 1
            version = answer.lstrip("v") or suggestion
    parse_version(version)
    if version in tags:
        raise ConfigError(f"v{version} is already tagged — pick a newer version")
    if last_tag and parse_version(version) <= parse_version(last_tag):
        raise ConfigError(f"{version} is not newer than the latest release v{last_tag}")

    # ── gather and validate ───────────────────────────────────────────────────────
    print(color(f"Reading {'origin default branches' if remote else 'the checked-out commits'}...", Colors.CYAN))
    heads = component_heads(project_dir / "external", remote=remote, fetch=fetch)
    problems = _deploy_repo_problems(project_dir) if commit else []
    problems += [f"{h.name}: {h.problem}" for h in heads if h.problem]
    unpushed = [h for h in heads if h.sha and h.unpushed]
    if unpushed and not allow_unpushed:
        problems += [
            f"{h.name}: {h.sha[:8]} is on no remote branch — push it first (servers fetch from origin),"
            " or pass --allow-unpushed"
            for h in unpushed
        ]

    manifest.version = version
    for h in heads:
        if h.sha:
            manifest.components[h.name] = {"ref": h.sha}
    try:
        sync_manifest(manifest, project_dir)
    except ConfigError as e:
        problems.append(str(e))
    problems += check_manifest(manifest, project_dir) if not problems else []
    # fetched above; unpushed pins were reported (or allowed) above, and are off
    # trunk by definition, so --allow-unpushed covers that too
    problems += (
        pin_problems(
            manifest,
            project_dir,
            fetch=False,
            fetchable=False,
            trunk=not allow_off_trunk,
            trunk_exempt=frozenset(h.name for h in unpushed),
        )
        if not problems
        else []
    )
    try:
        upgrades = discover_upgrades(project_dir)
    except ConfigError as e:
        problems.append(str(e))
        upgrades = []
    problems += [
        f"{u.path.relative_to(project_dir)} is newer than {version}"
        for u in upgrades
        if parse_version(u.version) > parse_version(version)
    ]

    if problems:
        print(color(f"✗ Cannot create VISP {version}:", Colors.RED))
        for p in problems:
            print(f"  - {p}")
        return 1

    # ── show and confirm ──────────────────────────────────────────────────────────
    _print_summary(project_dir, previous, manifest, heads, upgrades, last_tag)
    if unpushed:
        print(
            color(
                f"⚠ Unpushed commits pinned ({', '.join(h.name for h in unpushed)}) — push before deploying.",
                Colors.YELLOW,
            )
        )
    branch = _git(project_dir, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
    if commit and branch not in ("master", "main"):
        print(
            color(
                f"⚠ The deployment repository is on '{branch}', not master — the tag will point there.", Colors.YELLOW
            )
        )
    action = f"Commit release.json and tag v{version}" if commit else "Write release.json (no commit, no tag)"
    if not assume_yes and not _ask(input_fn, f"{action}?"):
        print("Cancelled — nothing was changed.")
        return 1

    # ── write, commit, tag ─────────────────────────────────────────────────────────
    manifest.save()
    if not commit:
        print(color(f"✓ release.json is now VISP {version}. Commit it and tag v{version} when ready.", Colors.GREEN))
        return 0

    _git(project_dir, "add", "release.json")
    if (project_dir / UPGRADES_DIR).is_dir():
        _git(project_dir, "add", UPGRADES_DIR)
    if _git(project_dir, "diff", "--cached", "--quiet", check=False).returncode != 0:
        body = "\n".join(f"- {h.name} {h.sha[:12]} {h.subject[:60]}" for h in heads if h.sha)
        result = subprocess.run(
            ["git", "commit", "-q", "-m", f"chore(release): VISP {version}", "-m", body], cwd=project_dir
        )
        if result.returncode != 0:
            print(color("✗ git commit failed (see above). release.json is written but not committed.", Colors.RED))
            return 1
    _git(project_dir, "tag", "-a", f"v{version}", "-m", f"VISP {version}")
    sha = _git(project_dir, "rev-parse", "--short", "HEAD").stdout.strip()
    print(color(f"✓ VISP {version} created: tag v{version} → {sha}", Colors.GREEN))
    print("  Nothing was pushed. To publish it:")
    print(f"    git push origin {branch} v{version}")
    return 0


def _print_summary(
    project_dir: Path,
    previous: Manifest,
    manifest: Manifest,
    heads: list[ComponentHead],
    upgrades: list,
    last_tag: str | None,
) -> None:
    since = f"v{last_tag}" if last_tag else f"release.json {previous.version}"
    print()
    print(color(f"=== VISP {manifest.version}  (changes since {since}) ===", Colors.CYAN))
    print(color("Components", Colors.MAGENTA))
    for h in heads:
        old = (previous.components.get(h.name) or {}).get("ref")
        where = h.branch or "detached"
        if old == h.sha:
            print(f"  {h.name:20} {h.sha[:8]}  unchanged")
        else:
            change = f"{old[:8] if old else '(none)'} → {color(h.sha[:8], Colors.GREEN)}"
            print(f"  {h.name:20} {change}  [{where}] {h.subject[:50]}")
    image_changes = [
        (s, previous.images.get(s), manifest.images.get(s))
        for s in sorted(set(previous.images) | set(manifest.images))
        if previous.images.get(s) != manifest.images.get(s)
    ]
    print(color("Third-party images", Colors.MAGENTA))
    for service, old, new in image_changes:
        print(f"  {service:20} {old or '(none)'} → {color(new or '(removed)', Colors.GREEN)}")
    if not image_changes:
        print("  unchanged")
    for name, entry in manifest.vendored.items():
        if previous.vendored.get(name) != entry:
            old = (previous.vendored.get(name) or {}).get("ref", "(none)")
            print(color("Vendored", Colors.MAGENTA))
            print(f"  {name:20} {old[:8]} → {color(entry['ref'][:8], Colors.GREEN)}")
    module = next((u for u in upgrades if u.version == manifest.version), None)
    print(color("Upgrade steps", Colors.MAGENTA))
    if module:
        print(f"  {module.path.relative_to(project_dir)}: {len(module.steps)} step(s)")
    else:
        print(f"  none (servers rebuild and restart only; add {UPGRADES_DIR}/{manifest.version}.py for special work)")
    print()

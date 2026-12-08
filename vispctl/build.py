"""BuildManager: encapsulates image and Node.js project builds."""

from __future__ import annotations

import json
import posixpath
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from .config import get_config
from .exceptions import BuildError
from .runner import Colors, Runner, color

NODE_BUILD_MARKER = ".build-marker"

# Whitelist of valid Angular build configurations for --config CLI argument.
# Used to prevent command injection when the config is interpolated into build_cmd.
VALID_BUILD_CONFIGS: set[str] = {
    "visp",
    "visp-demo",
    "visp-pdf-server",
    "datalab",
    "visp-local",
    "visp.dev",
    "production",
    "development",
}


def validate_build_config(build_config: str | None) -> str | None:
    """Validate a build configuration name against the whitelist.

    Raises BuildError if the config is not in the allowed set.
    """
    if build_config is None:
        return None
    if build_config not in VALID_BUILD_CONFIGS:
        raise BuildError(
            f"Invalid build config: {build_config!r}. Allowed values: {', '.join(sorted(VALID_BUILD_CONFIGS))}"
        )
    return build_config


def _site_build_config(project_dir: Path) -> str | None:
    """``WEBCLIENT_BUILD_CONFIG`` from ``.env``: the Angular configuration this server is built with."""
    from .env import load_env_file

    env_file = project_dir / ".env"
    return (load_env_file(env_file).get("WEBCLIENT_BUILD_CONFIG") or None) if env_file.exists() else None


class BuildManager:
    def __init__(
        self,
        runner: Runner,
        build_configs: Dict[str, Dict[str, Any]] = None,
        node_configs: Dict[str, Dict[str, Any]] = None,
    ):
        self.runner = runner
        # Default to empty dicts if not supplied
        self.build_configs = build_configs or {}
        self.node_configs = node_configs or {}

    def _service_deps(self, name: str) -> list[str]:
        """Direct build dependencies of a service (image or node artifact)."""
        deps: list[str] = []
        cfg = self.build_configs.get(name) or self.node_configs.get(name) or {}
        if cfg.get("depends_on"):
            deps.append(cfg["depends_on"])
        if cfg.get("prepare_context"):
            deps.append(cfg["prepare_context"])
        return deps

    def run_builds(
        self,
        ordered: list[str],
        no_cache: bool = False,
        pull: bool = False,
        build_config: str | None = None,
        jobs: int = 1,
    ) -> dict[str, list[str]]:
        """Execute the build loop, optionally with parallel waves by the dep DAG.

        jobs <= 1 keeps the historical sequential behaviour (live streaming
        output). With jobs > 1, independent services build concurrently; each
        service's build output is captured and printed as one block when it
        finishes, so concurrent logs never interleave. Cold builds are dominated
        by network waits (base pulls, npm/pip downloads) that parallelise
        almost perfectly; the wall time approaches the slowest single service.
        """
        results: dict[str, list[str]] = {"success": [], "failed": [], "skipped": []}
        if jobs <= 1:
            for svc_name in ordered:
                outcome, block = self._build_one(svc_name, no_cache, pull, build_config, set(results["success"]))
                print(block, end="" if block.endswith("\n") else "\n")
                results[outcome].append(svc_name)
            return results

        from concurrent.futures import ThreadPoolExecutor, as_completed

        remaining = list(ordered)
        done: set[str] = set()
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            while remaining:
                ready = []
                for n in remaining:
                    deps = self._service_deps(n)
                    if not all(d in done for d in deps):
                        continue
                    if any(d in results["failed"] or d in results["skipped"] for d in deps):
                        results["skipped"].append(n)
                        done.add(n)
                        print(color(f"=== {n}: skipped (dependency failed or skipped) ===", Colors.YELLOW))
                        continue
                    ready.append(n)
                for n in ready:
                    remaining.remove(n)
                if not ready:
                    if remaining:
                        raise BuildError("build dependency cycle detected, cannot parallelise")
                    continue
                futures = {pool.submit(self._build_one, n, no_cache, pull, build_config, set(results["success"])): n for n in ready}
                for fut in as_completed(futures):
                    name = futures[fut]
                    outcome, block = fut.result()
                    results[outcome].append(name)
                    done.add(name)
                    print(color(f"=== {name}: {outcome} ===", Colors.CYAN))
                    print(block, end="" if block.endswith("\n") else "\n")
        return results

    def _build_one(self, svc_name: str, no_cache: bool, pull: bool, build_config: str | None, built_ok: set[str]) -> tuple[str, str]:
        """Build exactly one service, capturing its report. Returns (outcome, text)."""
        import io
        import sys
        from contextlib import redirect_stdout

        from .permissions import PermissionsManager

        buf = io.StringIO()
        with redirect_stdout(buf):
            self._build_one_inner(svc_name, no_cache, pull, build_config, PermissionsManager, built_ok)
        outcome = getattr(self, "_last_outcome", "failed")
        return outcome, buf.getvalue()

    def _build_one_inner(self, svc_name, no_cache, pull, build_config, PermissionsManager, built_ok: set[str]) -> None:
        node_names = set(self.node_configs.keys())
        self._last_outcome = "failed"
        if svc_name in node_names:
            cfg = self.node_configs[svc_name]
            print(color(f"Building {svc_name} (node)...", Colors.BLUE))
            print(f"  Source: {cfg['source']}")
            print(f"  Output: {cfg['output']}")
            success = self.build_node_project(svc_name, cfg, no_cache, build_config)
            if success:
                self._last_outcome = "success"
                output_path = Path(cfg.get("output"))
                if output_path.exists():
                    print(color(f"  Fixing permissions on {output_path}...", Colors.YELLOW))
                    pm = PermissionsManager(self.runner)
                    pm.apply_fix([output_path], recursive=True, host_owner=True)
                    print(color("  ✓ Permissions fixed", Colors.GREEN))
            return

        cfg = self.build_configs[svc_name]
        description = cfg.get("description", "")
        target = cfg.get("target")
        print(color(f"Building {svc_name}...", Colors.BLUE))
        print(f"  Image: localhost/{cfg['image']}:latest")
        print(f"  Context: {cfg['context']}")
        if description:
            print(f"  Description: {description}")
        if target:
            print(f"  Target: {target}")

        depends_on = cfg.get("depends_on")
        if depends_on and depends_on not in built_ok:
            dep = self.build_configs.get(depends_on)
            if dep is None:
                kind = "node project, no image" if depends_on in node_names else "unknown dependency"
                print(color(f"  ✗ Requires {depends_on} ({kind}) — not built in this run", Colors.RED))
                self._last_outcome = "skipped"
                return
            rc, _, _ = self.runner.run_quiet(["podman", "image", "exists", f"{dep['image']}:latest"])
            if rc != 0:
                print(color(f"  ✗ Requires {depends_on} image — not built and not present", Colors.RED))
                self._last_outcome = "skipped"
                return

        if cfg.get("prepare_context"):
            if not self.prepare_build_context(svc_name, cfg):
                self._last_outcome = "failed"
                return

        self._last_outcome = "success" if self.build_image(svc_name, cfg, no_cache=no_cache, pull=pull) else "failed"

    def check_version_drift(self, ordered: list, mode: str) -> tuple[list[str], bool]:
        """Check for version drift between repo state and locked versions.

        Returns (warnings, is_blocking).
        - warnings: list of human-readable warning strings
        - is_blocking: True if the build should be aborted (prod mode mismatch)
        """
        from .git_repo import GitRepository
        from .versions import RELEASE_FILE, ComponentConfig

        comp_config = ComponentConfig(str(get_config().project_dir / RELEASE_FILE))
        node_names = set(self.node_configs.keys())
        services_to_check = [s for s in ordered if s in node_names and s in dict(comp_config.get_components())]

        warnings: list[str] = []
        is_blocking = False

        for svc_name in services_to_check:
            comp_data = comp_config.get_component(svc_name)
            if not comp_data:
                continue

            version = comp_data.get("version", "latest")
            is_locked = comp_config.is_locked(svc_name)

            repo_path = get_config().project_dir / "external" / svc_name
            if not repo_path.exists():
                warnings.append(f"  ⚠  {svc_name}: Repository not found at {repo_path}")
                continue

            repo = GitRepository(str(repo_path))
            if not repo.is_git_repo():
                continue

            current_commit = repo.get_current_commit()
            if not current_commit:
                continue

            if mode == "prod" and is_locked:
                if current_commit != version:
                    warnings.append(
                        f"  ⚠  {svc_name}: Version mismatch in PROD mode\n"
                        f"      Current: {current_commit[:8]}, Expected: {version[:8]}\n"
                        f"      Run: ./visp.py deploy update"
                    )
                    is_blocking = True
            elif mode == "dev" and not is_locked:
                locked_version = comp_config.get_locked_version(svc_name)
                if locked_version and locked_version != "N/A" and current_commit != locked_version:
                    warnings.append(
                        f"  ℹ  {svc_name}: Differs from locked version (this is OK in dev mode)\n"
                        f"      Current: {current_commit[:8]}, Locked: {locked_version[:8]}"
                    )

        return warnings, is_blocking

    def prepare_build_context(self, name: str, config: dict) -> bool:
        prepare = config.get("prepare_context")
        if not prepare:
            return True

        project_dir = get_config().project_dir
        context_dir = project_dir / config["context"]

        if prepare == "container-agent":
            agent_cfg = self.node_configs.get("container-agent")
            if not agent_cfg:
                print(color("  ✗ container-agent build config missing", Colors.RED))
                return False

            agent_source = project_dir / agent_cfg["source"]
            agent_dest = context_dir / "container-agent"

            if not agent_source.exists():
                print(
                    color(
                        f"  ✗ container-agent source not found at {agent_source}",
                        Colors.RED,
                    )
                )
                return False

            if not (agent_source / "package.json").exists():
                print(color("  ✗ container-agent source missing package.json", Colors.RED))
                return False

            if agent_dest.exists():
                shutil.rmtree(agent_dest)

            def ignore_patterns(directory, files):
                return (
                    ["node_modules", ".git", "dist"]
                    if any(x in files for x in ["node_modules", ".git", "dist"])
                    else []
                )

            shutil.copytree(agent_source, agent_dest, ignore=ignore_patterns)
            print(color("  ✓ Copied container-agent source to build context", Colors.GREEN))
            return True

        print(color(f"  ✗ Unknown prepare_context type: {prepare}", Colors.RED))
        return False

    def build_image(
        self,
        svc_name: str,
        config: Dict[str, Any],
        no_cache: bool = False,
        pull: bool = False,
    ) -> bool:
        context = config["context"]
        dockerfile = config.get("dockerfile", "Dockerfile")
        image = config["image"]
        target = config.get("target")

        cmd = ["podman", "build"]
        if no_cache:
            cmd.append("--no-cache")
        if pull:
            cmd.append("--pull")
        if target:
            cmd.extend(["--target", target])

        # Pass build arguments (e.g. WEBCLIENT_CONFIG)
        build_args = dict(config.get("build_args", {}))
        site_arg = config.get("site_build_arg")
        site_config = _site_build_config(get_config().project_dir) if site_arg else None
        if site_config:
            build_args[site_arg] = validate_build_config(site_config)
        for arg, ledger_key in (config.get("base_image_build_args") or {}).items():
            images = json.loads((get_config().project_dir / "release.json").read_text()).get("images", {})
            ref = images.get(ledger_key)
            if not ref:
                raise BuildError(f"release.json has no images.{ledger_key} required by {svc_name}'s base_image_build_args")
            dockerfile_path = Path(context) / dockerfile
            text = dockerfile_path.read_text(errors="replace") if dockerfile_path.is_file() else ""
            if f"ARG {arg}" not in text:
                raise BuildError(
                    f"{dockerfile_path} no longer declares ARG {arg}; refusing to build {svc_name} silently "
                    f"on the Dockerfile default instead of release.json images.{ledger_key}={ref}"
                )
            build_args[arg] = ref
        for key, value in build_args.items():
            cmd.extend(["--build-arg", f"{key}={value}"])

        # Add git commit label if we're building from a git repo
        context_path = Path(context).resolve()
        # Use source_repo for git.commit label when the build context is not the source
        # (e.g. apache embeds webclient, operations-session embeds container-agent)
        source_repo = config.get("source_repo")
        git_label_path = Path(source_repo).resolve() if source_repo else context_path
        try:
            self._add_git_labels(cmd, git_label_path, "git.commit")

            # Add labels for extra source repos (if multiple repos are embedded in one image)
            for name, repo_path in config.get("extra_source_repos", {}).items():
                extra_path = Path(repo_path).resolve()
                self._add_git_labels(cmd, extra_path, f"git.commit.{name}")

            # When source_repo is set, git.commit tracks the external source but
            # Dockerfile/config changes live in the deployment repo.  Record the
            # deployment repo commit too so deploy status can detect stale images
            # when only the Dockerfile changed.
            if source_repo:
                deploy_path = get_config().project_dir
                deploy_commit = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=deploy_path, capture_output=True, text=True, check=False
                )
                if deploy_commit.returncode == 0:
                    cmd.extend(["--label", f"git.commit.deploy={deploy_commit.stdout.strip()}"])
        except Exception:
            # If git info fails, just continue without labels
            pass

        ignorefile = config.get("ignorefile")
        if ignorefile:
            cmd.extend(["--ignorefile", ignorefile])

        cmd.extend(["-t", f"{image}:latest"])
        cmd.extend(
            [
                "-f",
                (f"{context}/{dockerfile}" if not dockerfile.startswith("./") else dockerfile),
            ]
        )
        cmd.append(context)

        try:
            print(color(f"Building {svc_name}...", Colors.BLUE))
            res = self.runner.run(cmd, check=False)
            return res.returncode == 0
        except Exception as e:
            print(color(f"✗ {svc_name} build error: {e}", Colors.RED))
            return False

    def _add_git_labels(self, cmd: list[str], path: Path, label_prefix: str) -> None:
        """Add git commit and dirty labels for a path to the build command."""
        git_check = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=path, capture_output=True, check=False)
        if git_check.returncode != 0:
            return
        commit_result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, check=False
        )
        if commit_result.returncode == 0:
            commit_hash = commit_result.stdout.strip()
            cmd.extend(["--label", f"{label_prefix}={commit_hash}"])
            dirty_result = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=path,
                capture_output=True,
                text=True,
                check=False,
            )
            if dirty_result.returncode == 0 and dirty_result.stdout.strip():
                dirty_key = label_prefix.replace("git.commit", "git.dirty", 1)
                cmd.extend(["--label", f"{dirty_key}=true"])
            from datetime import datetime

            build_time = datetime.now().isoformat()
            cmd.extend(["--label", f"build.timestamp={build_time}"])

    def build_node_project(
        self,
        name: str,
        config: Dict[str, Any],
        no_cache: bool = False,
        build_config: str = None,
    ) -> bool:
        project_dir = get_config().project_dir
        source_dir = project_dir / config["source"]
        output_dir = project_dir / config["output"]

        build_cmd_template = config.get("build_cmd", "npm run build")
        if "{config}" in build_cmd_template:
            cfg = build_config or _site_build_config(project_dir) or config.get("default_config", "production")
            validate_build_config(cfg)
            build_cmd = build_cmd_template.format(config=cfg)
        else:
            if build_config:
                print(
                    color(
                        f"  ⚠ --config {build_config} ignored: {name} does not use build configs (webclient only)",
                        Colors.YELLOW,
                    )
                )
            build_cmd = build_cmd_template

        container_image = config.get("container_image", "node:24.23.0-trixie-slim")
        verify_file = config.get("verify_file", "main.js")

        print(color(f"Building {name} (containerized Node.js build)...", Colors.CYAN))
        print(f"  Source: {source_dir}")
        print(f"  Output: {output_dir}")
        print(f"  Build command: {build_cmd}")

        if not source_dir.exists():
            print(color(f"  ✗ Source directory not found: {source_dir}", Colors.RED))
            return False

        # Run optional pre-build step (e.g. composer install for PHP dependencies)
        if not self._run_pre_build(name, config, source_dir):
            return False

        output_dir.mkdir(parents=True, exist_ok=True)

        if no_cache:
            print(color("  Cleaning output directory for fresh build...", Colors.YELLOW))
            for item in output_dir.iterdir():
                if item.is_file():
                    item.unlink()
                elif item.is_dir():
                    shutil.rmtree(item)

        # Build command using podman run (mirrors original strategy)
        # Note on chown: inside the container (rootless Podman), UID 0 = host user (tomas),
        # so `chown -R 0:0 /output` correctly gives ownership to the host user.
        # Using os.getuid() (e.g. 1000) inside the container would map to a high UID in the
        # subuid range (~100999), which is wrong.
        # Note on cp: we copy into /output without pre-clearing it to avoid a brief window
        # where Apache would see an empty document root mid-build. Old files from previous
        # builds linger but are harmless (Angular uses content-hashed filenames).
        cmd = [
            "podman",
            "run",
            "--rm",
            "-v",
            f"{source_dir.resolve()}:/src:ro,Z",
            "-v",
            f"{output_dir.resolve()}:/output:Z",
            container_image,
            "sh",
            "-c",
            (
                f"cp -r /src /build && cd /build && npm install --legacy-peer-deps && "
                f"{build_cmd} && chmod -R 777 /output && cp -rf dist/. /output/ && chown -R 0:0 /output"
            ),
        ]

        print(color("  Running containerized build...", Colors.CYAN))

        try:
            res = self.runner.run(cmd, check=False)
            if res.returncode == 0:
                verify_path = output_dir / verify_file
                if verify_path.exists() or any(output_dir.iterdir()):
                    self._write_node_build_marker(source_dir, output_dir)
                    print(color(f"  ✓ {name} built successfully", Colors.GREEN))
                    return True
                print(color(f"  ✗ Build completed but {verify_file} not found", Colors.RED))
                return False
            print(color(f"  ✗ {name} build failed (exit code {res.returncode})", Colors.RED))
            return False
        except Exception as e:
            print(color(f"  ✗ {name} build error: {e}", Colors.RED))
            return False

    def _run_pre_build(
        self,
        name: str,
        config: Dict[str, Any],
        source_dir: Path,
    ) -> bool:
        """Run an optional pre-build step in a separate container.

        Used e.g. for `composer install` before the Angular build, so that
        PHP vendor/ dependencies are present when the asset pipeline copies
        them into dist/.
        """
        pre_build_cmd = config.get("pre_build_cmd")
        if not pre_build_cmd:
            return True

        pre_build_image = config.get("pre_build_image", "docker.io/library/composer:2.9.5")
        print(color(f"  Running pre-build step ({pre_build_image})...", Colors.CYAN))

        cmd = [
            "podman",
            "run",
            "--rm",
            "--userns=keep-id",
            "-v",
            f"{source_dir.resolve()}:/app:rw,Z",
            "-w",
            "/app",
            pre_build_image,
            "sh",
            "-c",
            pre_build_cmd,
        ]

        try:
            res = self.runner.run(cmd, check=False)
            if res.returncode != 0:
                print(color(f"  ✗ {name} pre-build step failed (exit code {res.returncode})", Colors.RED))
                return False
            print(color("  ✓ Pre-build step completed", Colors.GREEN))
            return True
        except Exception as e:
            print(color(f"  ✗ {name} pre-build error: {e}", Colors.RED))
            return False

    @staticmethod
    def _write_node_build_marker(source_dir: Path, output_dir: Path) -> None:
        """Write a .build-marker JSON file into the output directory.

        This records the source git commit so that deploy status can check
        whether the build output matches the current source without relying
        on container image labels (node builds don't produce images).
        """
        marker: dict[str, Any] = {"build_timestamp": datetime.now(timezone.utc).isoformat()}
        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=source_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode == 0:
                marker["git_commit"] = result.stdout.strip()
            dirty = subprocess.run(
                ["git", "diff", "--quiet"],
                cwd=source_dir,
                capture_output=True,
                check=False,
            )
            marker["git_dirty"] = dirty.returncode != 0
        except Exception:  # noqa: BLE001
            pass
        try:
            (output_dir / NODE_BUILD_MARKER).write_text(json.dumps(marker, indent=2) + "\n")
        except Exception:  # noqa: BLE001
            pass


def resolve_build_order(
    requested: list[str],
    build_configs: Dict[str, Dict[str, Any]],
    node_configs: Dict[str, Dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Resolve build dependencies and return services in correct build order.

    Returns (ordered_list, auto_added_list).  Node builds come before container
    builds so that artifacts (e.g. container-agent/dist) are ready when images
    that need them are built.  Within each group, dependencies are respected
    via topological sort; ties are broken alphabetically.
    """
    # Collect dependency edges from build configs
    deps: dict[str, list[str]] = {}
    for name, cfg in build_configs.items():
        d = []
        if cfg.get("depends_on"):
            d.append(cfg["depends_on"])
        if cfg.get("prepare_context") and cfg["prepare_context"] in node_configs:
            d.append(cfg["prepare_context"])
        if d:
            deps[name] = d

    # Expand requested set with transitive dependencies
    original = set(requested)
    needed: set[str] = set()

    def _add(name: str) -> None:
        if name in needed:
            return
        needed.add(name)
        for dep in deps.get(name, []):
            _add(dep)

    for name in requested:
        _add(name)

    auto_added = sorted(needed - original)

    # Topological sort with tie-breaking: node builds first, then alphabetical
    node_names = set(node_configs.keys())

    in_deg = {n: 0 for n in needed}
    fwd: dict[str, list[str]] = {n: [] for n in needed}
    for n in needed:
        for dep in deps.get(n, []):
            if dep in needed:
                fwd[dep].append(n)
                in_deg[n] += 1

    ready = [n for n in needed if in_deg[n] == 0]
    result: list[str] = []
    while ready:
        ready.sort(key=lambda n: (0 if n in node_names else 1, n))
        n = ready.pop(0)
        result.append(n)
        for dependent in fwd[n]:
            in_deg[dependent] -= 1
            if in_deg[dependent] == 0:
                ready.append(dependent)

    return result, auto_added


# ---------------------------------------------------------------------------
# Canonical build configuration — these are the single source of truth.
# visp.py imports these rather than defining its own copies.
# ---------------------------------------------------------------------------

# Container image builds: maps service name -> podman build info
BUILD_CONFIGS: dict[str, dict] = {
    "apache": {
        "context": ".",
        "dockerfile": "./docker/apache/Dockerfile",
        "image": "visp-apache",
        "target": "production",
        "build_args": {"WEBCLIENT_CONFIG": "visp"},
        # Replaced by WEBCLIENT_BUILD_CONFIG from .env: prod bakes the site's webclient into the image.
        "site_build_arg": "WEBCLIENT_CONFIG",
        "source_repo": "./external/webclient",  # git.commit label tracks webclient source
    },
    "session-manager": {
        "context": "./external/session-manager",
        "dockerfile": "Dockerfile",
        "image": "visp-session-manager",
        # Inject our Node base (release.json images.tratt-build) instead of
        # eating upstream's stale ARG default. Remove this mapping when
        # upstream's Dockerfile ARG default catches up (PR pending): build.py
        # then hard-errors if upstream ever renames the ARG away.
        "base_image_build_args": {"NODE_IMAGE": "tratt-build"},
    },
    "artic": {
        "context": "./external/artic",
        "dockerfile": "../../docker/artic/Dockerfile",
        "image": "visp-artic",
        "target": "production",
    },
    "annotation-server": {
        "context": "./external/annotation-server",
        "dockerfile": "docker/Dockerfile",
        "image": "visp-annotation-server",
    },
    "tratt": {
        "context": "./external/TRATT",
        "dockerfile": "../../docker/tratt/Dockerfile",
        "image": "visp-tratt",
        # TRATT has no .dockerignore of its own; without this the context would
        # carry the dev watch build's node_modules (~2 GB) and dist/.
        "ignorefile": "./docker/tratt/Dockerfile.dockerignore",
    },
    "wsrng-server": {
        "context": "./external/wsrng-server",
        "dockerfile": "Dockerfile",
        "image": "visp-wsrng-server",
    },
    "whisperx": {
        "context": "./external/WhisperVault",
        "dockerfile": "container/Containerfile",
        "image": "visp-whisperx",
        "description": "WhisperX transcription server (network-isolated, communicates via Unix socket)",
    },
    # Session images — used by session-manager to spawn user sessions
    "jupyter-session": {
        "context": "./docker/session-manager",
        "dockerfile": "jupyter-session/Dockerfile",
        "image": "visp-jupyter-session",
        "description": "Jupyter + R session image (also used for operations tasks)",
        "prepare_context": "container-agent",  # Needs container-agent copied to build context
        "source_repo": "./external/container-agent",  # git.commit label tracks container-agent source
    },
    "session-proxy": {
        "context": "./docker/session-proxy",
        "dockerfile": "Dockerfile",
        "image": "visp-session-proxy",
        "description": "Tinyproxy sidecar for network-isolated session containers",
    },
    "podman-socket-proxy": {
        "context": "./docker/podman-socket-proxy",
        "dockerfile": "Dockerfile",
        "image": "visp-podman-socket-proxy",
        "description": "Body-inspecting Podman socket proxy — enforces image/mount/cap allowlist on container create",
    },
}

# Node.js tool builds: built inside a container (no host npm/node required)
NODE_BUILD_CONFIGS: dict[str, dict] = {
    "container-agent": {
        "source": "./external/container-agent",
        "output": "./external/container-agent/dist",
        "description": "Container management agent (webpack build)",
        "build_cmd": "npm run build",
        "verify_file": "main.js",
    },
    "webclient": {
        "source": "./external/webclient",
        "output": "./external/webclient/dist",
        "description": "Angular webclient (ng build)",
        # Pre-build: install PHP dependencies so angular.json's asset pipeline
        # can copy vendor/ into dist/. Uses --ignore-platform-reqs because the
        # Composer container lacks ext-mongodb (only needed at PHP runtime).
        "pre_build_cmd": "composer install --no-interaction --prefer-dist --no-dev --ignore-platform-reqs",
        "pre_build_image": "docker.io/library/composer:2.9.5",
        # Use npx to invoke the locally installed ng binary.
        # Note: --output-path is NOT passed here; angular.json controls outputPath.
        "build_cmd": "npx ng build --configuration={config}",
        "default_config": "visp.dev",
        "verify_file": "index.php",
        # Angular 18 requires Node ^18.19.1 || ^20.11.1 || >=22.0.0
        "container_image": "node:24.23.0-trixie-slim",
    },
}


def _pull_ref(image: str) -> str:
    """Fully qualified name for 'podman pull'.

    scan_base_images reports short names ('node:24.15.0'); podman resolves
    those against a local match or unqualified-search-registries — a base that
    is *absent* on a default host would fail short-name resolution and never
    be refreshed. Qualifying is valid for every host, local or remote.
    """
    from .registry import DOCKER_HUB_API, ImageRef

    ref = ImageRef.parse(image)
    host = "docker.io" if ref.registry == DOCKER_HUB_API else ref.registry
    tail = f"@{ref.digest}" if ref.digest else f":{ref.tag}"
    return f"{host}/{ref.repository}{tail}"


def _service_base_claims(build_configs, ordered):
    """Exact Dockerfile paths the services in this build run own.

    Membership by exact context+dockerfile path, never by directory prefix:
    a context of '.' would otherwise claim every Dockerfile in the repo.
    Normalisation handles artic's '../../docker/artic/Dockerfile' escaping
    its own context (podman allows -f outside the build context).
    """
    claims = set()
    for svc in ordered or []:
        cfg = (build_configs or {}).get(svc) or {}
        ctx, dockerfile = cfg.get("context", ""), cfg.get("dockerfile", "Dockerfile")
        if ctx:
            path = posixpath.normpath(posixpath.join(ctx, dockerfile)).removeprefix("./")
            claims.add(path)
    return claims


def refresh_base_images(runner, build_configs, ordered, no_pull=False, client=None):
    """Pull mutable registry bases before building, unless already current.

    podman's default pull policy is 'missing': a tag already in local storage
    is never re-resolved, so a rebuild silently re-bakes yesterday's base even
    though the publisher shipped a security fix under the same tag
    ('--pull=newer' looks like the fix and is a no-op on podman 5.7 — measured:
    no registry contact at all; replicated on 4.6.2 too). So we ask the registry
    for the digest directly (HEAD, quota-friendly) and pull only when the tag
    moved or the base is missing, and only for Dockerfiles the services in this
    run actually own (see _service_base_claims).

    Registry failures sort into four classes with different meanings:
    transport (never answered — after two in a row base_freshness stops
    checking the rest, since the network is clearly down and every further
    probe is the same question; only this run's bases count), gone (404), auth (401/403, needs credentials), and refused
    (our token-realm host-trust guard stopped an auth walk — a security
    event: the registry aimed our token elsewhere; loud, never worded as an
    outage; an off-registry pagination link is dropped inside the client and
    is not reported here). Answered questions do not stop the sweep; only
    consecutive transport failures do. Air-gapped operation stays possible,
    and the build exit code keeps reflecting build results only.
    """
    if no_pull:
        print(color("  Bases: not refreshed (--no-pull)", Colors.YELLOW))
        return

    claims = _service_base_claims(build_configs, ordered)
    if not claims:
        return  # node-only build: no registry base is at stake, no registry contact

    from .images import ImageManager
    from .registry import RegistryClient

    # base_freshness checks only the claimed bases and owns the two-unreachable
    # stop: the bases it did not probe come back marked 'skipped', after the
    # failures that caused the stop (both sides sweep in sorted order).
    statuses = ImageManager(runner).base_freshness(
        client if client is not None else RegistryClient(), only_files=claims
    )
    for image, st in sorted(statuses.items()):
        if not any(f in claims for f, _stage in st["files"]):
            continue  # defensive: base_freshness already left these out
        if st["error"]:
            kind = st.get("error_class") or "other"
            if kind == "skipped":
                print(
                    color(
                        "  ⚠ two consecutive registry transport failures — skipping the remaining base checks"
                        " (--no-pull to silence)",
                        Colors.YELLOW,
                    )
                )
                break  # every entry after the first skipped one is skipped too
            if kind == "refused":
                print(
                    color(
                        f"  ✖ {image}: host-trust check REFUSED ({st['error']}) — base NOT refreshed, investigate",
                        Colors.RED,
                    )
                )
            elif kind == "gone":
                print(
                    color(
                        f"  ⚠ {image}: tag not at the registry ({st['error']}) — building from cached base",
                        Colors.YELLOW,
                    )
                )
            elif kind == "auth":
                print(
                    color(
                        f"  ⚠ {image}: registry needs credentials ({st['error']}) — base NOT refreshed", Colors.YELLOW
                    )
                )
            elif kind == "transport":
                print(
                    color(
                        f"  ⚠ {image}: registry not reachable ({st['error']}) — building from cached base",
                        Colors.YELLOW,
                    )
                )
            else:
                print(
                    color(
                        f"  ⚠ {image}: registry answered oddly ({st['error']}) — building from cached base",
                        Colors.YELLOW,
                    )
                )
            continue
        if st["status"] not in ("stale", "absent"):
            continue
        rc, _, err = runner.run_quiet(["podman", "pull", _pull_ref(image)])
        if rc == 0:
            print(color(f"  ↻ refreshed base {image}", Colors.GREEN))
        else:
            print(
                color(
                    f"  ⚠ could not pull {image} ({err.strip()[:120]}) — building from cached base",
                    Colors.YELLOW,
                )
            )


def cmd_build(
    args,
    runner=None,
    build_configs=None,
    node_configs=None,
    all_buildable: list[str] | None = None,
) -> int:
    """Build container images and node projects.

    Returns 1 if any build failed, or if a service was skipped because an image
    it depends on was neither built in this run nor present locally — a service
    that was never built must not look green to a 'visp.py build && ...' chain.
    """

    if getattr(args, "list", False):
        cmd_build_list(args, build_configs=build_configs, node_configs=node_configs)
        return 0

    no_cache = getattr(args, "no_cache", False)
    pull = getattr(args, "pull", False)
    raw_services = getattr(args, "services", ["all"])
    build_config = getattr(args, "config", None)
    force = getattr(args, "force", False)

    if "all" in raw_services:
        requested = list(all_buildable)
    else:
        unknown = [s for s in raw_services if s not in all_buildable]
        if unknown:
            raise BuildError(f"unknown service(s): {', '.join(unknown)}. Buildable: {', '.join(all_buildable)}")
        requested = list(raw_services)

    ordered, auto_added = resolve_build_order(requested, build_configs, node_configs)

    if auto_added:
        print(color(f"Auto-adding dependencies: {', '.join(auto_added)}", Colors.YELLOW))
        print()

    bm = BuildManager(runner, build_configs=build_configs, node_configs=node_configs)

    if not force:
        from .quadlets import get_current_mode

        mode = get_current_mode()
        version_warnings, is_blocking = bm.check_version_drift(ordered, mode)

        if version_warnings:
            print(color("\n=== Version Check Warnings ===", Colors.CYAN))
            for warning in version_warnings:
                print(warning)
            print()
            if is_blocking:
                print(color("Cannot build in PROD mode with version mismatches.", Colors.RED))
                print("   Options:")
                print("   1. Run: ./visp.py deploy update")
                print("   2. Use --force to override (not recommended)")
                print()
                return 1
            print(color("Continuing build (use --force to skip this check)...", Colors.YELLOW))
            print()

    print(color("=== Building VISP Services ===", Colors.CYAN))
    print(f"  Order: {' -> '.join(ordered)}")
    print()

    if no_cache:
        print(color("Building with --no-cache (clean rebuild)", Colors.YELLOW))
    if pull:
        print(color("Building with --pull (fetch latest base images)", Colors.YELLOW))
    if no_cache or pull:
        print()

    refresh_base_images(runner, build_configs, ordered, no_pull=getattr(args, "no_pull", False))

    import os as _os
    jobs = int(getattr(args, "jobs", None) or _os.environ.get("VISP_BUILD_JOBS", "4"))
    if jobs > 1:
        print(color(f"Building up to {jobs} services in parallel (VISP_BUILD_JOBS to change)", Colors.CYAN))
        print()
    results = bm.run_builds(ordered, no_cache=no_cache, pull=pull, build_config=build_config, jobs=jobs)

    print(color("=== Build Summary ===", Colors.CYAN))
    if results["success"]:
        print(color(f"  Successful: {', '.join(results['success'])}", Colors.GREEN))
        # Nudge: containers still running are now on the old image
        from .images import ImageManager
        from .service import DEFAULT_SERVICES

        built_svcs = [s for s in DEFAULT_SERVICES if s.name in results["success"]]
        stale = ImageManager(runner).get_stale_containers(built_svcs)
        for svc in stale:
            print(
                color(
                    f"  ⚠ {svc.name} is running an older image than :latest — './visp.py apply {svc.name}' to go live",
                    Colors.YELLOW,
                )
            )
    if results["skipped"]:
        print(
            color(
                f"  Skipped (missing deps): {', '.join(results['skipped'])}",
                Colors.YELLOW,
            )
        )
    if results["failed"]:
        print(color(f"  Failed: {', '.join(results['failed'])}", Colors.RED))

    if results["failed"]:
        print()
        print(
            color(
                "Tip: Use --no-cache to force a clean rebuild if you're having issues",
                Colors.YELLOW,
            )
        )

    return 1 if results["failed"] or results["skipped"] else 0


def cmd_build_list(args, build_configs=None, node_configs=None) -> None:  # noqa: ARG001
    """List buildable services."""

    print(color("=== Buildable Container Images ===", Colors.CYAN))
    print()
    for name, config in (build_configs or {}).items():
        print(f"  {color(name, Colors.BLUE)}")
        print(f"    Image: localhost/{config['image']}:latest")
        print(f"    Context: {config['context']}")
        if config.get("description"):
            print(f"    Description: {config['description']}")
        if config.get("target"):
            print(f"    Target: {config['target']}")
        if config.get("depends_on"):
            print(f"    Depends on: {config['depends_on']}")
        if config.get("prepare_context"):
            print(f"    Requires: {config['prepare_context']} to be built first")
        print()

    print(color("=== Buildable Node.js Projects (containerized) ===", Colors.CYAN))
    print()
    for name, config in (node_configs or {}).items():
        print(f"  {color(name, Colors.BLUE)}")
        print(f"    Source: {config['source']}")
        print(f"    Output: {config['output']}")
        print(f"    Description: {config['description']}")
        if config.get("default_config"):
            print(f"    Default config: {config['default_config']}")
            print(f"    Available configs: {', '.join(sorted(VALID_BUILD_CONFIGS))}")
        print()

"""Quadlet installation helpers for VISP.

Contains: template rendering, mode management, quadlet drift detection,
and service env-file setup.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .config import get_config
from .env import load_env_file
from .exceptions import ConfigError
from .runner import Colors, color
from .service import Service

_DEFAULT_MODE = "dev"


def _get_project_dir() -> Path:
    """Return project directory from config.

    Imported lazily on purpose: the module-level binding freezes whatever
    ``get_config`` pointed at during import, so a test that monkeypatches
    ``vispctl.config.get_config`` never reaches it and ``get_current_mode()``
    silently reads the working tree's ``.visp-mode`` instead of the patched
    project dir — which makes the suite order-dependent (any module that
    imports this one first wins) and tree-dependent (green on a prod box, red
    on a clean checkout, whose default mode is dev).
    """
    from .config import get_config

    return get_config().project_dir


# Domains that run the bundled SimpleSAMLphp IdP instead of a real federation.
_SELF_HOSTED_DOMAINS = {"localhost", "visp.local"}


def local_idp_enabled(env_vars: dict[str, str]) -> bool:
    """Single predicate for the bundled IdP: one spelling, one truth rule."""
    from .runner import parse_env_bool

    return parse_env_bool(env_vars.get("LOCAL_IDP_ENABLED"), default=True)


def is_self_hosted_domain(env_vars: dict[str, str]) -> bool:
    """True when BASE_DOMAIN is a bench/dev domain that owns its own IdP."""
    return env_vars.get("BASE_DOMAIN", "").strip().lower() in _SELF_HOSTED_DOMAINS


def local_idp_selected(env_vars: dict[str, str], mode: str | None = None) -> bool:
    """Whether the bundled SimpleSAMLphp IdP is *this box's* IdP.

    An explicit LOCAL_IDP_ENABLED always wins. Unset is not simply "true":
    on a federation domain it means "the federation is the IdP" — so the
    default is domain-aware (0018: unset used to enable the IdP and rotate
    the SWAMID-pinned SP cert on production federation boxes). Dev mode is
    self-contained by definition.
    """
    from .runner import parse_env_bool

    raw = env_vars.get("LOCAL_IDP_ENABLED")
    if raw is not None and raw.strip() != "":
        return parse_env_bool(raw)
    if mode is None:
        mode = get_current_mode()
    if mode == "dev":
        return True
    return is_self_hosted_domain(env_vars)


def _shibboleth_tokens(env_vars: dict[str, str]) -> dict[str, str]:
    """Tokens selecting the SP's IdP source: local IdP or SWAMID federation.

    Self-hosted domains read the live-rendered local-idp metadata and refuse
    to run without it (LOCAL_IDP_ENABLED=false contradicts a .local domain —
    a federation SP needs a federation BASE_DOMAIN). Federation domains keep
    the pre-0008 per-domain layout byte-identically: the SP config lives at
    saml/swamid/<domain>/shibboleth2.xml on disk; flattening it to
    saml/swamid/ mounted a file nothing ever writes.
    """
    domain = env_vars.get("BASE_DOMAIN", "").strip().lower()
    if domain in _SELF_HOSTED_DOMAINS:
        if not local_idp_enabled(env_vars):
            raise ConfigError(
                f"BASE_DOMAIN={domain} runs the bundled IdP; LOCAL_IDP_ENABLED=false leaves the SP "
                "without metadata. Set LOCAL_IDP_ENABLED=true or use a federation BASE_DOMAIN."
            )
        return {
            "@@SP_SHIB_DIR@@": "local-idp",
            "@@SP_SHIB_METADATA@@": "mounts/apache/saml/local-idp/idp-metadata.xml:/etc/shibboleth/local-idp-metadata.xml",
        }
    return {
        "@@SP_SHIB_DIR@@": f"swamid/{domain}",
        "@@SP_SHIB_METADATA@@": "mounts/apache/saml/swamid/swamid-idp.xml:/etc/shibboleth/swamid-idp.xml",
    }


def render_quadlet_template(content: str) -> str:
    """Replace @@PLACEHOLDER@@ tokens in a quadlet file with live system values."""
    project_dir = _get_project_dir()
    content = content.replace("@@PROJECT_DIR@@", str(project_dir))
    content = content.replace("@@UID@@", str(os.getuid()))
    env_vars = load_env_file(project_dir / ".env")
    for token, value in _shibboleth_tokens(env_vars).items():
        content = content.replace(token, value)
    for key, value in env_vars.items():
        content = content.replace(f"@@{key}@@", value)
    return content


def get_current_mode() -> str:
    """Return the current deployment mode (dev or prod) from .visp-mode file."""
    mode_file = _get_project_dir() / ".visp-mode"
    if mode_file.exists():
        return mode_file.read_text().strip()
    return _DEFAULT_MODE


def set_current_mode(mode: str) -> None:
    """Persist the deployment mode to .visp-mode."""
    (_get_project_dir() / ".visp-mode").write_text(mode)


def get_quadlets_dir(mode: str | None = None) -> Path:
    """Return the quadlets source directory for the given (or current) mode."""
    if mode is None:
        mode = get_current_mode()
    return _get_project_dir() / "quadlets" / mode


def get_quadlet_drift(
    services: list[Service],
    quadlets_dir: Path,
    systemd_dir: Path,
    render_fn,
) -> tuple[list[Service], list[Service]]:
    """Detect which quadlet files have drifted from their source templates.

    Returns:
        (drifted, not_installed)
        drifted       — installed but content differs from rendered template
        not_installed — source exists but no installed file yet
    """
    drifted: list[Service] = []
    not_installed: list[Service] = []
    for svc in services:
        source = quadlets_dir / svc.file
        target = systemd_dir / svc.file
        if not source.exists():
            continue
        expected = render_fn(source.read_text())
        if not target.exists():
            not_installed.append(svc)
        elif target.read_text() != expected:
            drifted.append(svc)
    return drifted, not_installed


def remove_stale_quadlets(
    systemd_dir: Path,
    project_dir: Path,
    runner,
    *,
    stop: bool = True,
) -> list[str]:
    """Remove installed quadlet files that no longer exist in the service registry.

    Handles renamed or removed services (e.g. OCTRA → TRATT): the registry only
    knows the current service list, so units rendered by an older version of the
    repo would otherwise linger in the systemd directory and auto-start on boot.

    A unit is treated as VISP-owned if it embeds this project's path OR uses the
    localhost/visp-* image convention — the path alone misses units rendered from
    an older checkout location (they would respawn their containers after manual
    removal). User-owned quadlets in the shared ~/.config/containers/systemd/
    directory match neither marker and are never touched. Network quadlets are
    removed when referenced by a removed container quadlet (the only case where
    VISP-ownership is provable — bare .network files carry no marker).

    Returns the list of removed file names.
    """
    import shutil

    from .placeholder import PLACEHOLDER_FILE
    from .service import DEFAULT_SERVICES

    if not systemd_dir.is_dir():
        return []

    # The offline placeholder is outside the registry on purpose; its
    # lifecycle belongs to 'visp.py placeholder' and apache starts.
    known_files = {svc.file for svc in DEFAULT_SERVICES} | {PLACEHOLDER_FILE}
    project_path = str(project_dir) + "/"
    removed: list[str] = []

    def _is_visp_unit(content: str) -> bool:
        return project_path in content or "localhost/visp-" in content

    def _stop(unit: str) -> None:
        if stop:
            runner.systemctl("stop", unit)

    for container_file in sorted(systemd_dir.glob("*.container")):
        if container_file.name in known_files:
            continue
        try:
            content = container_file.read_text()
        except OSError:
            continue
        if not _is_visp_unit(content):
            continue  # not a VISP quadlet — leave user units alone

        _stop(f"{container_file.stem}.service")
        container_file.unlink()
        removed.append(container_file.name)
        print(color(f"  ✓ {container_file.name}: removed (stale — not in service registry)", Colors.GREEN))

        dropin_dir = systemd_dir / f"{container_file.stem}.container.d"
        if dropin_dir.is_dir():
            shutil.rmtree(dropin_dir)
            removed.append(f"{container_file.stem}.container.d/")
            print(color(f"  ✓ {container_file.stem}.container.d/: removed (stale autostart drop-in)", Colors.GREEN))

        for line in content.splitlines():
            line = line.strip()
            if not line.startswith("Network="):
                continue
            net_file = systemd_dir / line.split("=", 1)[1].strip()
            if net_file.name in known_files or not net_file.is_file():
                continue
            _stop(f"{net_file.stem}-network.service")
            net_file.unlink()
            removed.append(net_file.name)
            print(color(f"  ✓ {net_file.name}: removed (stale network of {container_file.name})", Colors.GREEN))

    return removed


def setup_service_env_files(project_dir: Path) -> None:
    """Create service-specific .env files from templates if they don't exist.

    Sensitive values (MONGO_URI, MONGO_PASSWORD, MEDIA_FILE_BASE_URL) are injected
    at runtime via Podman Secrets (see Secret= lines in the quadlet files), so this
    function only copies the template with non-secret defaults.
    """
    print(color("Setting up service environment files...", Colors.CYAN))

    # --- annotation-server ---
    annotation_env_target = project_dir / "mounts/annotation-server/.env"
    annotation_env_example = project_dir / "external/annotation-server/.env-example"
    if annotation_env_target.exists():
        print("  ○ mounts/annotation-server/.env already exists")
    elif annotation_env_example.exists():
        # Copy template and strip out secrets (they come via Podman Secrets now)
        content = annotation_env_example.read_text()
        lines = []
        secret_keys = {"MONGO_URI", "MONGO_ROOT_PASSWORD", "MEDIA_FILE_BASE_URL"}
        for line in content.splitlines():
            key = line.split("=", 1)[0].strip() if "=" in line else ""
            if key not in secret_keys:
                lines.append(line)
        annotation_env_target.parent.mkdir(parents=True, exist_ok=True)
        annotation_env_target.write_text("\n".join(lines) + "\n")
        print(color("  ✓ Created mounts/annotation-server/.env (secrets via Podman Secrets)", Colors.GREEN))
    else:
        print(color("  ⚠ external/annotation-server/.env-example not found — run 'deploy update' first", Colors.YELLOW))

    # --- wsrng-server ---
    wsrng_env_target = project_dir / "external/wsrng-server/.env"
    wsrng_env_example = project_dir / "external/wsrng-server/.env-example"
    if wsrng_env_target.exists():
        print("  ○ external/wsrng-server/.env already exists")
    elif wsrng_env_example.exists():
        # Copy template; MONGO_PASSWORD is overridden by Podman Secret at runtime
        shutil.copy(wsrng_env_example, wsrng_env_target)
        print(color("  ✓ Created external/wsrng-server/.env (MONGO_PASSWORD via Podman Secret)", Colors.GREEN))
    else:
        print(color("  ⚠ external/wsrng-server/.env-example not found — run 'deploy update' first", Colors.YELLOW))


def cmd_apply(
    args,
    project_dir: Path | None = None,
    systemd_dir: Path | None = None,
    runner=None,
    build_configs=None,
    network_services=None,
) -> None:
    """Apply quadlet changes and restart containers running stale images."""
    from .exceptions import QuadletInstallError
    from .images import ImageManager
    from .install import install_quadlets
    from .service import get_runtime_services, resolve_services
    from .service_manager import ServiceManager

    if project_dir is None:
        project_dir = get_config().project_dir
    if systemd_dir is None:
        systemd_dir = get_config().systemd_dir
    if runner is None:
        runner = get_config().runner

    service = getattr(args, "service", "all")
    mode = get_current_mode()
    quadlets_dir = get_quadlets_dir(mode)
    services = resolve_services(service, project_dir)

    drifted, not_installed = get_quadlet_drift(services, quadlets_dir, systemd_dir, render_quadlet_template)

    im = ImageManager(runner, build_configs or {}, network_services or [])
    stale_image = im.get_stale_containers(services)
    quadlet_names = {s.name for s in drifted + not_installed}
    stale_image_only = [s for s in stale_image if s.name not in quadlet_names]

    if not drifted and not not_installed and not stale_image_only:
        print(
            color(
                f"Nothing to apply ({mode} mode): quadlets are up to date and no running container"
                " uses an outdated image.",
                Colors.GREEN,
            )
        )
        # Stopped services are invisible to the checks above — say so, or
        # "nothing to apply" reads as "everything is running".
        not_running = [
            s.name
            for s in services
            if s.type == "container" and (systemd_dir / s.file).exists() and not runner.unit_is_active(s.name)
        ]
        if not_running:
            print(color(f"  ⚠ Not running ({len(not_running)}): {', '.join(not_running)}", Colors.YELLOW))
            print("    Start them with './visp.py start all' (see './visp.py status').")
        return

    to_update = drifted + not_installed
    install_failed: list[str] = []
    if to_update:
        print(color(f"=== Applying quadlet changes ({mode} mode) ===", Colors.CYAN))
        print()
        if drifted:
            print(color(f"  Out of date ({len(drifted)}):", Colors.YELLOW))
            for svc in drifted:
                print(f"    - {svc.file}")
        if not_installed:
            print(color(f"  Not installed ({len(not_installed)}):", Colors.YELLOW))
            for svc in not_installed:
                print(f"    - {svc.file}")
        print()

        print(color("Installing quadlets...", Colors.CYAN))
        try:
            install_quadlets(quadlets_dir, systemd_dir, to_update, render_quadlet_template, force=True)
        except QuadletInstallError as exc:
            # Healthy units are already on disk; failed ones keep their previous
            # file. Converge what we can, restart what we can, then abort —
            # never stop a container whose unit failed validation (pre-0017 this
            # path deleted apache's unit, stopped the live apache, failed to
            # restart it, and reported success).
            install_failed = exc.errors
            print(color(f"  ✗ {len(install_failed)} unit(s) failed validation: {', '.join(install_failed)}", Colors.RED))
        print()

        print(color("Reloading systemd daemon...", Colors.CYAN))
        result = runner.systemctl("daemon-reload")
        if result.returncode != 0:
            print(color(f"  daemon-reload failed: {result.stderr}", Colors.RED))
            return
        print(color("  Daemon reloaded", Colors.GREEN))
        print()

    quadlet_restart = [
        svc for svc in to_update if svc.file.endswith(".container") and svc.file not in install_failed
    ]
    restart_targets = quadlet_restart + stale_image_only

    if not restart_targets:
        print(color("No container services to restart.", Colors.GREEN))
        return

    if stale_image_only:
        print(color(f"  Stale image ({len(stale_image_only)}):", Colors.YELLOW))
        for svc in stale_image_only:
            print(f"    - {svc.name}")
        print()

    print(color(f"Restarting {len(restart_targets)} service(s)...", Colors.CYAN))
    sm = ServiceManager(runner, get_runtime_services(project_dir, include_disabled=True))
    target_names = [svc.name for svc in restart_targets]
    sm.stop(target_names)
    start_failed = sm.start(target_names)
    print()
    if install_failed or start_failed:
        raise QuadletInstallError(
            "apply converged everything except: "
            + ", ".join(sorted(set(install_failed) | {f"{n} (start failed)" for n in start_failed})),
            sorted(set(install_failed) | set(start_failed)),
        )
    print(color("Done.", Colors.GREEN))

"""Tests for vispctl/install.py."""

import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # noqa: E402

from vispctl.install import (
    ANNOTATION_SERVER_IMAGE,
    WSRNG_IMAGE,
    _ensure_webclient_dist,
    _map_namespace_id,
    _parse_id_map,
    _resolve_image_uid,
    backfill_env_keys,
    cleanup_dev_only_services,
    cleanup_disabled_optional_services,
    fix_mongo_mount_ownership,
    fix_writable_permissions,
    generate_tracker_config,
    install_quadlets,
    normalize_repository_ownership,
    print_next_steps,
    scaffold_directories,
    sync_octra_redirect_vhost,
    verify_repository_write_access,
)
from vispctl.service import Service

# ---------------------------------------------------------------------------
# scaffold_directories
# ---------------------------------------------------------------------------


def test_scaffold_creates_missing_dir(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    quadlets_dir = tmp_path / "quadlets"
    quadlets_dir.mkdir()

    quadlet = quadlets_dir / "test.container"
    quadlet.write_text(f"Volume={project_dir}/mounts/data:/data:Z\n")

    created = scaffold_directories(project_dir, quadlets_dir, lambda c: c)

    assert (project_dir / "mounts/data").is_dir()
    assert created >= 1


def test_scaffold_skips_existing_dir(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    existing = project_dir / "mounts/data"
    existing.mkdir(parents=True)
    quadlets_dir = tmp_path / "quadlets"
    quadlets_dir.mkdir()

    quadlet = quadlets_dir / "test.container"
    quadlet.write_text(f"Volume={project_dir}/mounts/data:/data:Z\n")

    created = scaffold_directories(project_dir, quadlets_dir, lambda c: c)

    assert created == 0


def test_scaffold_skips_external(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    quadlets_dir = tmp_path / "quadlets"
    quadlets_dir.mkdir()

    quadlet = quadlets_dir / "test.container"
    quadlet.write_text(f"Volume={project_dir}/external/webclient/dist:/var/www:Z\n")

    created = scaffold_directories(project_dir, quadlets_dir, lambda c: c)

    assert not (project_dir / "external").exists()
    # only special dirs (whisper/api, podman-proxy) may be created
    assert created == 0


def test_scaffold_creates_file_placeholder(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    quadlets_dir = tmp_path / "quadlets"
    quadlets_dir.mkdir()

    quadlet = quadlets_dir / "test.container"
    quadlet.write_text(f"Volume={project_dir}/mounts/apache/vc.js:/var/www/vc.js:Z\n")

    scaffold_directories(project_dir, quadlets_dir, lambda c: c)

    placeholder = project_dir / "mounts/apache/vc.js"
    assert placeholder.exists()


def test_scaffold_always_creates_special_dirs(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    quadlets_dir = tmp_path / "quadlets"
    quadlets_dir.mkdir()
    # empty quadlets dir — no Volume= lines
    (quadlets_dir / "empty.container").write_text("[Container]\nImage=foo\n")

    scaffold_directories(project_dir, quadlets_dir, lambda c: c)

    assert (project_dir / "mounts/whisper/api").is_dir()
    assert (project_dir / "mounts/podman-proxy").is_dir()


# ---------------------------------------------------------------------------
# fix_writable_permissions
# ---------------------------------------------------------------------------


def test_fix_writable_permissions_sets_777(tmp_path):
    project_dir = tmp_path / "project"
    uploads = project_dir / "mounts/apache/apache/uploads"
    uploads.mkdir(parents=True)
    uploads.chmod(0o755)

    fixed = fix_writable_permissions(project_dir)

    assert fixed == 1
    assert (uploads.stat().st_mode & 0o777) == 0o777


def test_fix_writable_permissions_skips_already_777(tmp_path):
    project_dir = tmp_path / "project"
    uploads = project_dir / "mounts/apache/apache/uploads"
    uploads.mkdir(parents=True)
    uploads.chmod(0o777)

    fixed = fix_writable_permissions(project_dir)

    assert fixed == 0


def test_fix_writable_permissions_skips_missing(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    # no mounts/ subdirs at all
    fixed = fix_writable_permissions(project_dir)
    assert fixed == 0


# ---------------------------------------------------------------------------
# fix_mongo_mount_ownership
# ---------------------------------------------------------------------------


def test_map_namespace_id_resolves_subuid_mapping():
    mappings = _parse_id_map(
        """
         0       1002          1
         1     231072      65536
        """
    )

    assert _map_namespace_id(0, mappings) == 1002
    assert _map_namespace_id(999, mappings) == 232070


def test_fix_mongo_mount_ownership_runs_unshare_chown(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    data_dir = project_dir / "mounts/mongo/data"
    logs_dir = project_dir / "mounts/mongo/logs"
    data_dir.mkdir(parents=True)
    logs_dir.mkdir(parents=True)

    calls: list[list[str]] = []

    def fake_run(cmd, capture_output, text):  # noqa: ANN001
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("vispctl.install.subprocess.run", fake_run)

    fixed = fix_mongo_mount_ownership(project_dir)

    assert fixed == 2
    assert calls == [
        ["podman", "unshare", "chown", "-R", "999:999", str(data_dir)],
        ["podman", "unshare", "chmod", "-R", "u+rwX,go-rwx", str(data_dir)],
        ["podman", "unshare", "chown", "-R", "999:999", str(logs_dir)],
        ["podman", "unshare", "chmod", "-R", "u+rwX,go-rwx", str(logs_dir)],
    ]


def test_fix_mongo_mount_ownership_skips_missing(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    fixed = fix_mongo_mount_ownership(project_dir)

    assert fixed == 0


def test_fix_mongo_mount_ownership_falls_back_to_host_mapping(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    data_dir = project_dir / "mounts/mongo/data"
    data_dir.mkdir(parents=True)

    calls: list[list[str]] = []

    def fake_run(cmd, capture_output, text):  # noqa: ANN001
        calls.append(cmd)
        if cmd[:4] == ["podman", "unshare", "chown", "-R"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="Permission denied")
        if cmd == ["podman", "unshare", "cat", "/proc/self/uid_map"]:
            return SimpleNamespace(returncode=0, stdout="0 1002 1\n1 231072 65536\n", stderr="")
        if cmd == ["podman", "unshare", "cat", "/proc/self/gid_map"]:
            return SimpleNamespace(returncode=0, stdout="0 1002 1\n1 231072 65536\n", stderr="")
        if cmd[:3] == ["sudo", "-n", "chown"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["sudo", "-n", "chmod"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vispctl.install.subprocess.run", fake_run)

    fixed = fix_mongo_mount_ownership(project_dir)

    assert fixed == 1
    assert ["sudo", "-n", "chown", "-R", "232070:232070", str(data_dir)] in calls
    assert ["sudo", "-n", "chmod", "-R", "u+rwX,go-rwx", str(data_dir)] in calls


# ---------------------------------------------------------------------------
# verify_repository_write_access / normalize_repository_ownership / _resolve_image_uid
# ---------------------------------------------------------------------------


def _patch_run(monkeypatch, handler):
    """Replace vispctl.install.subprocess.run with *handler(cmd) -> namespace*."""

    def fake_run(cmd, capture_output=False, text=False):  # noqa: ANN001, ARG001
        return handler(cmd)

    monkeypatch.setattr("vispctl.install.subprocess.run", fake_run)


def test_resolve_image_uid_numeric(monkeypatch):
    _patch_run(monkeypatch, lambda cmd: SimpleNamespace(returncode=0, stdout="1000\n", stderr=""))
    assert _resolve_image_uid("img") == 1000


def test_resolve_image_uid_strips_gid(monkeypatch):
    _patch_run(monkeypatch, lambda cmd: SimpleNamespace(returncode=0, stdout="1000:1000\n", stderr=""))
    assert _resolve_image_uid("img") == 1000


def test_resolve_image_uid_empty_means_root(monkeypatch):
    _patch_run(monkeypatch, lambda cmd: SimpleNamespace(returncode=0, stdout="\n", stderr=""))
    assert _resolve_image_uid("img") == 0


def test_resolve_image_uid_username_lookup(monkeypatch):
    def handler(cmd):
        if cmd[1] == "image":  # podman image inspect ...
            return SimpleNamespace(returncode=0, stdout="node\n", stderr="")
        # podman run ... id -u node
        return SimpleNamespace(returncode=0, stdout="1000\n", stderr="")

    _patch_run(monkeypatch, handler)
    assert _resolve_image_uid("img") == 1000


def test_resolve_image_uid_missing_image(monkeypatch):
    _patch_run(monkeypatch, lambda cmd: SimpleNamespace(returncode=125, stdout="", stderr="no such image"))
    assert _resolve_image_uid("img") is None


def test_verify_skips_when_repos_missing(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    # mounts/repositories does not exist → skipped, treated as OK.
    assert verify_repository_write_access(project_dir) is True


def test_verify_skips_when_images_missing(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    (project_dir / "mounts/repositories").mkdir(parents=True)
    _patch_run(monkeypatch, lambda cmd: SimpleNamespace(returncode=125, stdout="", stderr=""))
    assert verify_repository_write_access(project_dir) is True


def test_verify_passes_when_keepid_write_succeeds(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    (project_dir / "mounts/repositories").mkdir(parents=True)

    def handler(cmd):
        if cmd[1] == "image":  # inspect → image exists (USER node = 1000)
            return SimpleNamespace(returncode=0, stdout="1000\n", stderr="")
        # the throwaway keep-id write probe succeeds
        assert cmd[0] == "podman" and cmd[1] == "run"
        assert "--userns" in cmd and "keep-id:uid=1000,gid=1000" in cmd
        assert "--user" in cmd and "1000:1000" in cmd
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    _patch_run(monkeypatch, handler)
    assert verify_repository_write_access(project_dir) is True
    # probe directory must be cleaned up
    assert not list((project_dir / "mounts/repositories").glob(".vispctl-permcheck-*"))


def test_verify_fails_when_keepid_write_denied(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    (project_dir / "mounts/repositories").mkdir(parents=True)

    def handler(cmd):
        if cmd[1] == "image":
            return SimpleNamespace(returncode=0, stdout="1000\n", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="Permission denied")

    _patch_run(monkeypatch, handler)
    assert verify_repository_write_access(project_dir) is False
    assert not list((project_dir / "mounts/repositories").glob(".vispctl-permcheck-*"))


def test_normalize_repository_ownership_runs_unshare_chown(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    repos = project_dir / "mounts/repositories"
    repos.mkdir(parents=True)

    calls: list[list[str]] = []

    def handler(cmd):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    _patch_run(monkeypatch, handler)

    assert normalize_repository_ownership(project_dir) is True
    assert calls == [["podman", "unshare", "chown", "-R", "0:0", str(repos)]]


def test_normalize_repository_ownership_skips_missing(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    # No subprocess call needed; missing path is a no-op success.
    assert normalize_repository_ownership(project_dir) is True


def test_normalize_repository_ownership_reports_failure(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    (project_dir / "mounts/repositories").mkdir(parents=True)
    _patch_run(monkeypatch, lambda cmd: SimpleNamespace(returncode=1, stdout="", stderr="boom"))
    assert normalize_repository_ownership(project_dir) is False


def test_repository_writer_image_constants():
    assert WSRNG_IMAGE == "localhost/visp-wsrng-server:latest"
    assert ANNOTATION_SERVER_IMAGE == "localhost/visp-annotation-server:latest"


# ---------------------------------------------------------------------------
# generate_tracker_config
# ---------------------------------------------------------------------------


def test_generate_tracker_config_renders_template(tmp_path):
    apache_dir = tmp_path / "mounts/apache/apache"
    apache_dir.mkdir(parents=True)
    template = apache_dir / "vc.js.template"
    template.write_text("var domain = '{{BASE_DOMAIN}}';")

    generate_tracker_config(tmp_path, {"BASE_DOMAIN": "visp.local"})

    output = apache_dir / "vc.js"
    assert output.exists()
    assert "visp.local" in output.read_text()
    assert "{{BASE_DOMAIN}}" not in output.read_text()


def test_generate_tracker_config_writes_placeholder_if_no_domain(tmp_path):
    apache_dir = tmp_path / "mounts/apache/apache"
    apache_dir.mkdir(parents=True)

    generate_tracker_config(tmp_path, {})

    output = apache_dir / "vc.js"
    assert output.exists()
    assert "not configured" in output.read_text()


def test_generate_tracker_config_leaves_existing_if_no_domain(tmp_path):
    apache_dir = tmp_path / "mounts/apache/apache"
    apache_dir.mkdir(parents=True)
    existing = apache_dir / "vc.js"
    existing.write_text("// existing")

    generate_tracker_config(tmp_path, {})

    assert existing.read_text() == "// existing"


# ---------------------------------------------------------------------------
# _ensure_webclient_dist
# ---------------------------------------------------------------------------


def test_ensure_webclient_dist_rebuilds_when_vendor_missing(tmp_path):
    project_dir = tmp_path / "project"
    webclient_dir = project_dir / "external/webclient"
    dist_dir = webclient_dir / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.php").write_text("<?php")

    commands: list[list[str]] = []

    class FakeRunner:
        def run(self, cmd, check=True):  # noqa: ANN001, ARG002
            commands.append(list(cmd))
            for value in cmd:
                if isinstance(value, str) and value.endswith(":/output:Z"):
                    output_dir = value.split(":/output:Z")[0]
                    vendor_dir = Path(output_dir) / "vendor"
                    vendor_dir.mkdir(parents=True, exist_ok=True)
                    (Path(output_dir) / "index.php").write_text("<?php")
                    (vendor_dir / "autoload.php").write_text("<?php")
                    break

            return SimpleNamespace(returncode=0)

    _ensure_webclient_dist(project_dir, FakeRunner())

    joined_commands = [" ".join(command) for command in commands]
    assert len(commands) == 2
    assert any("composer install" in command for command in joined_commands)
    assert any("npx ng build --configuration=visp.dev" in command for command in joined_commands)
    assert not any("visp-local-build" in command for command in joined_commands)
    assert (dist_dir / "vendor/autoload.php").exists()


def test_ensure_webclient_dist_skips_when_runtime_files_exist(tmp_path):
    project_dir = tmp_path / "project"
    dist_dir = project_dir / "external/webclient/dist"
    (dist_dir / "vendor").mkdir(parents=True)
    (dist_dir / "index.php").write_text("<?php")
    (dist_dir / "vendor/autoload.php").write_text("<?php")

    class FakeRunner:
        def run(self, cmd, check=True):  # noqa: ANN001, ARG002
            raise AssertionError("webclient build should not run")

    _ensure_webclient_dist(project_dir, FakeRunner())


# ---------------------------------------------------------------------------
# install_quadlets
# ---------------------------------------------------------------------------

SERVICES = [
    Service("mongo", "container", "mongo.container"),
    Service("apache", "container", "apache.container"),
]


def test_install_quadlets_installs_files(tmp_path):
    src = tmp_path / "quadlets"
    dst = tmp_path / "systemd"
    src.mkdir()
    dst.mkdir()
    (src / "mongo.container").write_text("[Container]\nImage=mongo\n")
    (src / "apache.container").write_text("[Container]\nImage=apache\n")

    installed, skipped, errors = install_quadlets(src, dst, SERVICES, lambda c: c, force=False)

    assert "mongo.container" in installed
    assert "apache.container" in installed
    assert skipped == []
    assert errors == []
    assert (dst / "mongo.container").read_text() == "[Container]\nImage=mongo\n"


def test_install_quadlets_skips_already_installed_without_force(tmp_path):
    src = tmp_path / "quadlets"
    dst = tmp_path / "systemd"
    src.mkdir()
    dst.mkdir()
    (src / "mongo.container").write_text("[Container]\nImage=mongo\n")
    (dst / "mongo.container").write_text("old content")

    installed, skipped, errors = install_quadlets(src, dst, SERVICES, lambda c: c, force=False)

    assert "mongo.container" in skipped
    assert (dst / "mongo.container").read_text() == "old content"


def test_install_quadlets_force_overwrites(tmp_path):
    src = tmp_path / "quadlets"
    dst = tmp_path / "systemd"
    src.mkdir()
    dst.mkdir()
    (src / "mongo.container").write_text("new content")
    (dst / "mongo.container").write_text("old content")

    installed, skipped, errors = install_quadlets(src, dst, SERVICES, lambda c: c, force=True)

    assert "mongo.container" in installed
    assert (dst / "mongo.container").read_text() == "new content"


def test_install_quadlets_applies_render_fn(tmp_path):
    src = tmp_path / "quadlets"
    dst = tmp_path / "systemd"
    src.mkdir()
    dst.mkdir()
    (src / "mongo.container").write_text("path=@@PROJECT_DIR@@")

    install_quadlets(
        src,
        dst,
        [Service("mongo", "container", "mongo.container")],
        lambda c: c.replace("@@PROJECT_DIR@@", "/real/path"),
        force=False,
    )

    assert (dst / "mongo.container").read_text() == "path=/real/path"


def test_install_quadlets_only_processes_services_present_in_src(tmp_path):
    src = tmp_path / "quadlets"
    dst = tmp_path / "systemd"
    src.mkdir()
    dst.mkdir()
    # Only mongo.container exists in src; apache.container does not
    (src / "mongo.container").write_text("[Container]\n")

    installed, skipped, errors = install_quadlets(src, dst, SERVICES, lambda c: c, force=False)

    assert "mongo.container" in installed
    # apache is silently skipped (not present in src)
    assert "apache.container" not in installed
    assert "apache.container" not in errors


# ---------------------------------------------------------------------------
# cleanup_disabled_optional_services
# ---------------------------------------------------------------------------


def test_cleanup_removes_disabled_optional(tmp_path):
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    (systemd_dir / "whisperx.container").write_text("")

    services = [Service("whisperx", "container", "whisperx.container")]
    disabled = {"whisperx": "WHISPERX_ENABLED"}

    cleanup_disabled_optional_services(services, disabled, systemd_dir)

    assert not (systemd_dir / "whisperx.container").exists()


def test_cleanup_leaves_enabled_services(tmp_path):
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    (systemd_dir / "mongo.container").write_text("")

    services = [Service("mongo", "container", "mongo.container")]
    disabled = {}  # mongo is not disabled

    cleanup_disabled_optional_services(services, disabled, systemd_dir)

    assert (systemd_dir / "mongo.container").exists()


def test_cleanup_no_op_if_not_installed(tmp_path):
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    # whisperx is disabled but not installed — should not raise

    services = [Service("whisperx", "container", "whisperx.container")]
    disabled = {"whisperx": "WHISPERX_ENABLED"}

    cleanup_disabled_optional_services(services, disabled, systemd_dir)  # no error


def test_cleanup_dev_only_removes_units_in_prod(tmp_path):
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    (systemd_dir / "mongo-express.container").write_text("")
    (systemd_dir / "local-idp.container").write_text("")
    (systemd_dir / "mongo.container").write_text("")

    services = [
        Service("mongo-express", "container", "mongo-express.container", dev_only=True),
        Service("local-idp", "container", "local-idp.container", dev_only=True),
        Service("mongo", "container", "mongo.container"),
    ]

    cleanup_dev_only_services(services, "prod", systemd_dir, _NullRunner(), tmp_path)

    assert not (systemd_dir / "mongo-express.container").exists()
    assert not (systemd_dir / "local-idp.container").exists()
    assert (systemd_dir / "mongo.container").exists()


class _NullRunner:
    """cleanup_dev_only_services only touches the runner when the unit file
    declares ContainerName=; these fixtures do not."""

    def systemctl(self, *args, check=False):  # noqa: ANN001, ARG002
        return None

    def run_quiet(self, cmd):  # noqa: ANN001
        return 0, "", ""


def test_cleanup_dev_only_noop_in_dev(tmp_path):
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    (systemd_dir / "local-idp.container").write_text("")

    services = [Service("local-idp", "container", "local-idp.container", dev_only=True)]

    cleanup_dev_only_services(services, "dev", systemd_dir, _NullRunner(), tmp_path)

    assert (systemd_dir / "local-idp.container").exists()


def test_cleanup_dev_only_removes_dropin(tmp_path):
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    (systemd_dir / "local-idp.container").write_text("")
    dropin_dir = systemd_dir / "local-idp.container.d"
    dropin_dir.mkdir()
    (dropin_dir / "90-visp-autostart.conf").write_text("[Install]\nWantedBy=\n")

    services = [Service("local-idp", "container", "local-idp.container", dev_only=True)]

    cleanup_dev_only_services(services, "prod", systemd_dir, _NullRunner(), tmp_path)

    assert not (systemd_dir / "local-idp.container").exists()
    assert not dropin_dir.exists()


# ---------------------------------------------------------------------------
# backfill_env_keys
# ---------------------------------------------------------------------------


def test_backfill_appends_missing_key(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("BASE_DOMAIN=visp.local\n")
    env_vars = {"BASE_DOMAIN": "visp.local"}

    backfill_env_keys(tmp_path, env_vars, {"TRATT_SUBDOMAIN": "tratt"})

    assert env_vars["TRATT_SUBDOMAIN"] == "tratt"
    content = env_file.read_text()
    assert "BASE_DOMAIN=visp.local\n" in content
    assert "TRATT_SUBDOMAIN=tratt\n" in content


def test_backfill_leaves_existing_value_untouched(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("TRATT_SUBDOMAIN=octra\n")
    env_vars = {"TRATT_SUBDOMAIN": "octra"}

    backfill_env_keys(tmp_path, env_vars, {"TRATT_SUBDOMAIN": "tratt"})

    assert env_vars["TRATT_SUBDOMAIN"] == "octra"
    assert env_file.read_text().count("TRATT_SUBDOMAIN=") == 1


def test_backfill_noop_when_nothing_missing(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("TRATT_SUBDOMAIN=tratt\n")
    before = env_file.read_text()
    env_vars = {"TRATT_SUBDOMAIN": "tratt"}

    backfill_env_keys(tmp_path, env_vars, {"TRATT_SUBDOMAIN": "tratt"})

    assert env_file.read_text() == before


# ---------------------------------------------------------------------------
# sync_octra_redirect_vhost
# ---------------------------------------------------------------------------


@pytest.fixture()
def redirect_tree(tmp_path):
    """Minimal apache dir with both redirect templates."""
    apache = tmp_path / "mounts" / "apache" / "apache"
    for d in ("vhosts-http", "vhosts-https"):
        (apache / d).mkdir(parents=True)
    repo = Path(__file__).resolve().parents[2]
    for name in ("octra-redirect.vhost.template", "octra-redirect-https.vhost.template"):
        shutil.copy(repo / "mounts" / "apache" / "apache" / name, apache / name)
    return tmp_path, apache


def test_redirect_vhost_rendered_when_subdomain_differs(redirect_tree):
    project_dir, apache = redirect_tree
    sync_octra_redirect_vhost(project_dir, {"BASE_DOMAIN": "visp.local", "TRATT_SUBDOMAIN": "tratt"})
    http = (apache / "vhosts-http" / "octra-redirect.vhost.conf").read_text()
    https = (apache / "vhosts-https" / "octra-redirect.vhost.conf").read_text()
    # Static copy — Apache resolves ${TRATT_SUBDOMAIN} from the EnvironmentFile.
    # Both redirect to https: prod terminates TLS in front of the plain-HTTP vhost.
    assert "https://${TRATT_SUBDOMAIN}.${BASE_DOMAIN}$1 [R=301,L]" in http
    assert "https://${TRATT_SUBDOMAIN}.${BASE_DOMAIN}$1 [R=301,L]" in https
    assert "ServerName octra.${BASE_DOMAIN}" in http


def test_redirect_vhost_removed_when_subdomain_is_octra(redirect_tree):
    project_dir, apache = redirect_tree
    # Render first, then switch profile — the file must go away (it would
    # shadow the live vhost and loop otherwise).
    sync_octra_redirect_vhost(project_dir, {"BASE_DOMAIN": "visp.local", "TRATT_SUBDOMAIN": "tratt"})
    assert (apache / "vhosts-http" / "octra-redirect.vhost.conf").exists()
    sync_octra_redirect_vhost(project_dir, {"BASE_DOMAIN": "visp-demo.se", "TRATT_SUBDOMAIN": "octra"})
    assert not (apache / "vhosts-http" / "octra-redirect.vhost.conf").exists()
    assert not (apache / "vhosts-https" / "octra-redirect.vhost.conf").exists()


def test_redirect_vhost_defaults_to_tratt(redirect_tree):
    project_dir, apache = redirect_tree
    sync_octra_redirect_vhost(project_dir, {"BASE_DOMAIN": "visp.local"})
    http = (apache / "vhosts-http" / "octra-redirect.vhost.conf").read_text()
    assert "https://${TRATT_SUBDOMAIN}.${BASE_DOMAIN}$1 [R=301,L]" in http


# ---------------------------------------------------------------------------
# print_next_steps
# ---------------------------------------------------------------------------


class _RecordingRunner:
    def __init__(self, ps_output=""):  # noqa: ANN001
        self.commands = []
        self.ps_output = ps_output

    def systemctl(self, *args, check=False):  # noqa: ANN001, ARG002
        self.commands.append(["systemctl", "--user", *args])
        return None

    def run_quiet(self, cmd):  # noqa: ANN001
        self.commands.append(list(cmd))
        if cmd[:3] == ["podman", "ps", "-a"]:
            return 0, self.ps_output, ""
        return 0, "", ""


def _write_unit(systemd_dir, name, container_name):  # noqa: ANN001
    systemd_dir.mkdir(parents=True, exist_ok=True)
    (systemd_dir / f"{name}.container").write_text(f"[Container]\nContainerName={container_name}\n")


def _svc(name, dev_only=False):  # noqa: ANN001, FBT002
    from vispctl.service import Service

    return Service(name, "container", f"{name}.container", dev_only=dev_only)


def test_prod_install_removes_dev_only_container(tmp_path):
    """Unit file deletion alone left the container running unmanaged — the
    14-month-old-base-IdP failure mode. Prod install must stop AND rm it."""
    from vispctl.install import cleanup_dev_only_services

    systemd_dir = tmp_path / "systemd"
    _write_unit(systemd_dir, "mongo-express", "mongo-express")
    runner = _RecordingRunner()

    cleanup_dev_only_services([_svc("mongo-express", dev_only=True)], "prod", systemd_dir, runner, tmp_path)

    assert not (systemd_dir / "mongo-express.container").exists()
    assert ["systemctl", "--user", "stop", "mongo-express.service"] in runner.commands
    assert ["podman", "rm", "-f", "mongo-express"] in runner.commands


def test_dev_mode_keeps_dev_only_services(tmp_path):
    from vispctl.install import cleanup_dev_only_services

    systemd_dir = tmp_path / "systemd"
    _write_unit(systemd_dir, "mongo-express", "mongo-express")
    runner = _RecordingRunner()

    cleanup_dev_only_services([_svc("mongo-express", dev_only=True)], "dev", systemd_dir, runner, tmp_path)

    assert (systemd_dir / "mongo-express.container").exists()
    assert runner.commands == []


def test_dev_only_orphan_without_unit_file_still_removed(tmp_path):
    """The exact production class: an earlier prod install deleted the unit
    file while the container kept running. ContainerName is resolved from the
    repo template so the orphan is stopped and removed anyway."""
    from vispctl.install import cleanup_dev_only_services

    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    template_dir = tmp_path / "quadlets" / "dev"
    template_dir.mkdir(parents=True)
    (template_dir / "mongo-express.container").write_text("[Container]\nContainerName=mongo-express\n")
    runner = _RecordingRunner()

    cleanup_dev_only_services([_svc("mongo-express", dev_only=True)], "prod", systemd_dir, runner, tmp_path)

    assert ["systemctl", "--user", "stop", "mongo-express.service"] in runner.commands
    assert ["podman", "rm", "-f", "mongo-express"] in runner.commands


def test_adopts_unmanaged_container_only_for_new_units(tmp_path):
    """A legacy container (no quadlet labels) whose unit file this install
    creates for the first time must be removed so the quadlet can own the
    name; quadlet-born containers and re-installs are never touched."""
    from vispctl.install import adopt_unmanaged_containers

    quadlets = tmp_path / "quadlets"
    quadlets.mkdir()
    (quadlets / "local-idp.container").write_text("[Container]\nContainerName=local-idp\n")

    runner = _RecordingRunner(ps_output="local-idp\tsome.host.label=1")
    adopt_unmanaged_containers(runner, [_svc("local-idp")], quadlets, preexisting_units=set())
    assert ["podman", "rm", "-f", "local-idp"] in runner.commands

    runner2 = _RecordingRunner(ps_output="local-idp\tmap[PODMAN_SYSTEMD_UNIT:local-idp.service build.timestamp:x]")
    adopt_unmanaged_containers(runner2, [_svc("local-idp")], quadlets, preexisting_units=set())
    assert ["podman", "rm", "-f", "local-idp"] not in runner2.commands

    runner3 = _RecordingRunner(ps_output="local-idp\tsome.host.label=1")
    adopt_unmanaged_containers(runner3, [_svc("local-idp")], quadlets, preexisting_units={"local-idp.container"})
    assert ["podman", "rm", "-f", "local-idp"] not in runner3.commands


def test_prune_dangling_images_is_never_all(tmp_path):  # noqa: ARG001
    """Converge must prune only dangling layers: --all would delete the
    session runtime images, which legitimately run no container until a
    session spawns."""
    from vispctl.install import prune_dangling_images

    commands = []

    class FakeRunner:
        def run_quiet(self, cmd):  # noqa: ANN001
            commands.append(list(cmd))
            return 0, "Deleted Image: sha256:deadbeef", ""

    prune_dangling_images(FakeRunner())

    assert len(commands) == 1
    cmd = commands[0]
    assert cmd[:3] == ["podman", "image", "prune"]
    assert "--filter" in cmd and "dangling=true" in cmd
    assert "-a" not in cmd and "--all" not in cmd


def test_prune_dangling_images_failure_is_not_fatal(tmp_path):  # noqa: ARG001
    """A failed prune is a missed cleanup, not a failed install."""
    from vispctl.install import prune_dangling_images

    class FailingRunner:
        def run_quiet(self, cmd):  # noqa: ANN001
            return 125, "", "some daemon error"

    prune_dangling_images(FailingRunner())  # must not raise


class _StateRunner:
    """Fake runner: which images exist and which units are active."""

    def __init__(self, images=(), active=()):
        self.images = set(images)
        self.active = set(active)

    def run_quiet(self, cmd):
        return (0 if cmd[-1] in self.images else 1), "", ""

    def unit_is_active(self, unit):
        return unit in self.active


@pytest.fixture
def next_steps_tree(tmp_path, monkeypatch):
    import vispctl.build as build_mod

    monkeypatch.setattr(
        build_mod,
        "BUILD_CONFIGS",
        {"apache": {"image": "visp-apache"}, "whisperx": {"image": "visp-whisperx"}},
    )
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / ".env").write_text("BASE_DOMAIN=visp.test\n")
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    (systemd_dir / "apache.container").write_text("")
    services = [Service("visp-net", "network", "visp-net.network"), Service("apache", "container", "apache.container")]
    return project_dir, systemd_dir, services


def test_next_steps_lists_missing_images_and_stopped_services(next_steps_tree, monkeypatch, capsys):
    import vispctl.install as install_mod

    monkeypatch.setattr(install_mod, "_unresolved_hosts", lambda names: [])
    project_dir, systemd_dir, services = next_steps_tree
    print_next_steps(project_dir, systemd_dir, _StateRunner(), "dev", services, {})
    out = capsys.readouterr().out
    assert "./visp.py build apache whisperx" in out
    assert "1 not running" in out and "./visp.py start all" in out
    assert "/etc/hosts" not in out
    assert "https://visp.test" in out


def test_next_steps_skips_done_and_disabled_steps(next_steps_tree, monkeypatch, capsys):
    import vispctl.install as install_mod

    monkeypatch.setattr(install_mod, "_unresolved_hosts", lambda names: [n for n in names if n.startswith("idp.")])
    project_dir, systemd_dir, services = next_steps_tree
    runner = _StateRunner(images={"localhost/visp-apache:latest"}, active={"apache"})
    print_next_steps(project_dir, systemd_dir, runner, "dev", services, {"whisperx": "WHISPERX_ENABLED"})
    out = capsys.readouterr().out
    assert "./visp.py build" not in out  # whisperx is disabled, apache is built
    assert "start all" not in out
    assert "127.0.0.1 idp.visp.test" in out


def test_next_steps_prod_points_at_reverse_proxy(next_steps_tree, capsys):
    project_dir, systemd_dir, services = next_steps_tree
    runner = _StateRunner(images={"localhost/visp-apache:latest", "localhost/visp-whisperx:latest"}, active={"apache"})
    print_next_steps(project_dir, systemd_dir, runner, "prod", services, {})
    out = capsys.readouterr().out
    assert "Reverse Proxy (Production)" in out
    assert "/etc/hosts" not in out and "test1" not in out


def test_next_steps_dev_lists_missing_node_modules(next_steps_tree, monkeypatch, capsys):
    import vispctl.install as install_mod
    import vispctl.npm as npm_mod

    monkeypatch.setattr(install_mod, "_unresolved_hosts", lambda names: [])
    monkeypatch.setattr(npm_mod, "NPM_SERVICES", {"session-manager": ("external/session-manager", "img", "/sm")})
    project_dir, systemd_dir, services = next_steps_tree
    (project_dir / "external/session-manager").mkdir(parents=True)
    runner = _StateRunner(images={"localhost/visp-apache:latest", "localhost/visp-whisperx:latest"}, active={"apache"})

    print_next_steps(project_dir, systemd_dir, runner, "dev", services, {})
    assert "./visp.py npm session-manager -- ci" in capsys.readouterr().out

    (project_dir / "external/session-manager/node_modules").mkdir()
    print_next_steps(project_dir, systemd_dir, runner, "dev", services, {})
    assert "npm session-manager" not in capsys.readouterr().out


# ── Shibboleth source assert (0016/0017): validate-then-write, raise channel ──


def _shib_env(tmp_path, sources: dict[str, str | None]):
    """Write /etc/shibboleth-mounted sources under tmp; value None = absent."""
    import pytest

    from vispctl.exceptions import QuadletInstallError
    from vispctl.install import install_quadlets
    from vispctl.service import Service

    n = str(sorted(tmp_path.rglob("apache.container")).__len__()) + str(len(list(tmp_path.glob("p*"))))
    project = tmp_path / ("p" + n) / "proj"
    qdir = tmp_path / ("q" + n)
    sdir = tmp_path / ("s" + n)
    sdir.mkdir(parents=True)
    qdir.mkdir(parents=True)
    hostdir = project / "mounts" / "apache" / "saml" / "local-idp"
    hostdir.mkdir(parents=True)
    lines = []
    for fname, content in sources.items():
        f = hostdir / fname
        if content is None:
            pass
        elif content == "":
            f.touch()
        else:
            f.write_text(content)
        lines.append(f"Volume={f}:/etc/shibboleth/{fname}:Z")
    lines.append(f"Volume={hostdir}/attrmap.txt:/etc/shibboleth/attrmap.txt:Z")  # unclassified dest
    (qdir / "apache.container").write_text("\n".join(lines) + "\n")
    (qdir / "mongo.container").write_text("Environment=ONE=1\n")
    svc = Service("apache", "container", "apache.container")
    mongo = Service("mongo", "container", "mongo.container")
    return install_quadlets, QuadletInstallError, qdir, sdir, [svc, mongo]


def test_install_quadlets_raises_and_writes_healthy_siblings(tmp_path):
    install_quadlets, Exc, qdir, sdir, svcs = _shib_env(tmp_path, {"shibboleth2.xml": None, "attribute-map.xml": "x", "protocols.xml": "x", "idp-metadata.xml": "x"})
    with pytest.raises(Exc) as ei:
        install_quadlets(qdir, sdir, svcs, lambda c: c, force=True)
    assert ei.value.errors == ["apache.container"]
    assert (sdir / "mongo.container").exists()          # healthy sibling installed
    assert not (sdir / "apache.container").exists()     # failed unit absent (was never there)


def _sdir_for(tmp_path):  # helper for the second-scenario tests
    return sorted(tmp_path.glob("s*"))


def test_failed_unit_leaves_preexisting_copy_intact(tmp_path):
    """THE M4 regression: current code unlinks first, so this fails on b72c120."""
    install_quadlets, Exc, qdir, sdir, svcs = _shib_env(tmp_path, {"shibboleth2.xml": "", "attribute-map.xml": "x", "protocols.xml": "x", "idp-metadata.xml": "x"})
    (sdir / "apache.container").write_text("OLD UNIT CONTENT")
    with pytest.raises(Exc):
        install_quadlets(qdir, sdir, svcs, lambda c: c, force=True)
    assert (sdir / "apache.container").read_text() == "OLD UNIT CONTENT"


def test_empty_attribute_map_is_fatal(tmp_path):
    """attribute-map.xml empty = shibd releases zero attributes, all green."""
    install_quadlets, Exc, qdir, sdir, svcs = _shib_env(tmp_path, {"shibboleth2.xml": "x", "attribute-map.xml": "", "protocols.xml": "x", "idp-metadata.xml": "x"})
    with pytest.raises(Exc):
        install_quadlets(qdir, sdir, svcs, lambda c: c, force=True)


def test_protocols_and_federation_metadata_are_fatal(tmp_path):
    """swamid-idp.xml dest contains no 'metadata' — the 0016 regex missed it."""
    install_quadlets, Exc, qdir, sdir, svcs = _shib_env(tmp_path, {"shibboleth2.xml": "x", "attribute-map.xml": "x", "protocols.xml": "", "idp-metadata.xml": "x"})
    with pytest.raises(Exc):
        install_quadlets(qdir, sdir, svcs, lambda c: c, force=True)
    install_quadlets, Exc, qdir, sdir, svcs = _shib_env(tmp_path, {"shibboleth2.xml": "x", "attribute-map.xml": "x", "protocols.xml": "x", "swamid-idp.xml": ""})
    with pytest.raises(Exc):
        install_quadlets(qdir, sdir, svcs, lambda c: c, force=True)


def test_md_signer_warns_on_self_hosted_but_blocks_federation(tmp_path):
    import io
    from contextlib import redirect_stdout

    # self-hosted source path: 0-byte md-signer2.crt = warn, install proceeds
    install_quadlets, Exc, qdir, sdir, svcs = _shib_env(tmp_path, {"shibboleth2.xml": "x", "attribute-map.xml": "x", "protocols.xml": "x", "idp-metadata.xml": "x", "md-signer2.crt": ""})
    buf = io.StringIO()
    with redirect_stdout(buf):
        installed, skipped, errors = install_quadlets(qdir, sdir, svcs, lambda c: c, force=True)
    assert "apache.container" in installed
    assert "md-signer2" in buf.getvalue()

    # federation source path (under saml/swamid/): same file is fatal
    from vispctl.install import _assert_shibboleth_sources
    fed = tmp_path / "proj" / "mounts" / "apache" / "saml" / "swamid" / "x.example" / "md-signer2.crt"
    fed.parent.mkdir(parents=True)
    unit = f"Volume={fed}:/etc/shibboleth/md-signer2.crt:Z\n"
    with pytest.raises(Exception, match="md-signer2"):
        _assert_shibboleth_sources(unit, "apache")


def test_apply_aborts_after_partial_success(monkeypatch, tmp_path):
    """cmd_apply must converge the healthy subset, restart it, then exit non-zero."""
    import pytest

    from vispctl import quadlets as qmod
    from vispctl.exceptions import QuadletInstallError
    from vispctl.service import Service

    calls: dict = {"stopped": None, "started": None}

    class FakeRunner:
        def systemctl(self, *a, **k):
            import subprocess
            return subprocess.CompletedProcess(a, 0, "", "")
        def unit_is_active(self, n): return True

    class FakeIM:
        def __init__(self, *a, **k): pass
        def get_stale_containers(self, svcs): return []

    class FakeSM:
        def __init__(self, *a, **k): pass
        def stop(self, names): calls["stopped"] = list(names)
        def start(self, names): calls["started"] = list(names); return []

    import vispctl.images as imod
    import vispctl.install as imod2
    import vispctl.service as svcmod
    import vispctl.service_manager as smod

    apache = Service("apache", "container", "apache.container")
    mongo = Service("mongo", "container", "mongo.container")

    monkeypatch.setattr(qmod, "get_quadlet_drift", lambda *a, **k: ([apache, mongo], []))
    monkeypatch.setattr(qmod, "get_current_mode", lambda: "prod")
    monkeypatch.setattr(qmod, "get_quadlets_dir", lambda m: tmp_path / "q")
    monkeypatch.setattr(qmod, "render_quadlet_template", lambda c: c)
    monkeypatch.setattr(qmod, "get_config", lambda: type("C", (), {"project_dir": tmp_path, "systemd_dir": tmp_path / "s", "runner": FakeRunner()})())
    monkeypatch.setattr(svcmod, "resolve_services", lambda spec, pd: [apache, mongo])
    import vispctl.images as imod
    monkeypatch.setattr(imod, "ImageManager", FakeIM)
    import vispctl.service_manager as smod
    monkeypatch.setattr(smod, "ServiceManager", FakeSM)
    import vispctl.service as svcmod
    monkeypatch.setattr(svcmod, "get_runtime_services", lambda *a, **k: [apache, mongo])

    import vispctl.install as imod2
    def fake_install(qd, sd, svcs, render, force=False):
        sd.mkdir(parents=True, exist_ok=True)
        (sd / "mongo.container").write_text("ok")
        raise QuadletInstallError("apache bad", ["apache.container"])
    monkeypatch.setattr(imod2, "install_quadlets", fake_install)

    (tmp_path / "q").mkdir(parents=True, exist_ok=True)
    (tmp_path / "q" / "apache.container").write_text("x")
    (tmp_path / "q" / "mongo.container").write_text("x")

    with pytest.raises(QuadletInstallError, match="apache"):
        qmod.cmd_apply(type("A", (), {"service": "all"})())
    assert calls["stopped"] and "apache" not in calls["stopped"]   # failed unit NOT stopped
    assert calls["started"] == ["mongo"]

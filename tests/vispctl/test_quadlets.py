"""Tests for vispctl.quadlets: get_quadlet_drift and setup_service_env_files."""

from pathlib import Path

from vispctl.quadlets import get_quadlet_drift, setup_service_env_files
from vispctl.service import Service


def _svc(name: str) -> Service:
    return Service(name, "container", f"{name}.container")


# ── get_quadlet_drift ──────────────────────────────────────────────────────────


def _prod_volume(env):
    """Render the real prod template's shibboleth2 Volume line with *env*."""
    from vispctl import quadlets

    template = (Path(__file__).parents[2] / "quadlets" / "prod" / "apache.container").read_text()
    line = next(l for l in template.splitlines() if "/etc/shibboleth/shibboleth2.xml" in l)
    for token, value in quadlets._shibboleth_tokens(env).items():
        line = line.replace(token, value)
    for key, value in env.items():
        line = line.replace(f"@@{key}@@", value)
    return line


def test_shibboleth_volume_line_per_domain():
    """Self-hosted loads the rendered local IdP config; federation keeps the
    PRE-0008 per-domain path byte-identically (0008 regressed this by
    flattening swamid/<domain>/ away — the file existed on no box)."""
    line = _prod_volume({"BASE_DOMAIN": "visp.local"})
    assert "/mounts/apache/saml/local-idp/shibboleth2.xml:" in line

    line = _prod_volume({"BASE_DOMAIN": "visp.humlab.umu.se"})
    assert "/mounts/apache/saml/swamid/visp.humlab.umu.se/shibboleth2.xml:" in line

    line = _prod_volume({"BASE_DOMAIN": "visp-demo.humlab.umu.se"})
    assert "/mounts/apache/saml/swamid/visp-demo.humlab.umu.se/shibboleth2.xml:" in line


def test_selfhosted_domain_with_idp_disabled_is_config_error():
    from vispctl import quadlets
    from vispctl.exceptions import ConfigError

    import pytest

    with pytest.raises(ConfigError, match="federation BASE_DOMAIN"):
        quadlets._shibboleth_tokens({"BASE_DOMAIN": "visp.local", "LOCAL_IDP_ENABLED": "false"})


def test_local_idp_predicate_single_spelling():
    from vispctl.quadlets import local_idp_enabled

    assert local_idp_enabled({}) is True
    assert local_idp_enabled({"LOCAL_IDP_ENABLED": "true"}) is True
    for off in ("false", "False", "0", "no", "off"):
        assert local_idp_enabled({"LOCAL_IDP_ENABLED": off}) is False, off


def test_no_drift_when_content_matches(tmp_path: Path) -> None:
    src = tmp_path / "quadlets" / "dev"
    dst = tmp_path / "systemd"
    src.mkdir(parents=True)
    dst.mkdir()

    svc = _svc("mongo")
    (src / svc.file).write_text("content")
    (dst / svc.file).write_text("content")  # identical

    drifted, not_installed = get_quadlet_drift([svc], src, dst, render_fn=lambda t: t)
    assert drifted == []
    assert not_installed == []


def test_drift_detected_when_content_differs(tmp_path: Path) -> None:
    src = tmp_path / "quadlets" / "dev"
    dst = tmp_path / "systemd"
    src.mkdir(parents=True)
    dst.mkdir()

    svc = _svc("mongo")
    (src / svc.file).write_text("new content")
    (dst / svc.file).write_text("old content")

    drifted, not_installed = get_quadlet_drift([svc], src, dst, render_fn=lambda t: t)
    assert svc in drifted
    assert not_installed == []


def test_not_installed_when_target_absent(tmp_path: Path) -> None:
    src = tmp_path / "quadlets" / "dev"
    dst = tmp_path / "systemd"
    src.mkdir(parents=True)
    dst.mkdir()

    svc = _svc("apache")
    (src / svc.file).write_text("content")
    # target NOT created

    drifted, not_installed = get_quadlet_drift([svc], src, dst, render_fn=lambda t: t)
    assert not_installed == [svc]
    assert drifted == []


def test_source_absent_service_is_ignored(tmp_path: Path) -> None:
    src = tmp_path / "quadlets" / "dev"
    dst = tmp_path / "systemd"
    src.mkdir(parents=True)
    dst.mkdir()

    svc = _svc("whisperx")
    # source file does NOT exist

    drifted, not_installed = get_quadlet_drift([svc], src, dst, render_fn=lambda t: t)
    assert drifted == []
    assert not_installed == []


def test_render_fn_is_applied_before_comparison(tmp_path: Path) -> None:
    """render_fn transforming the source content should be taken into account."""
    src = tmp_path / "quadlets" / "dev"
    dst = tmp_path / "systemd"
    src.mkdir(parents=True)
    dst.mkdir()

    svc = _svc("apache")
    (src / svc.file).write_text("@@TOKEN@@")
    (dst / svc.file).write_text("replaced")  # what render_fn would produce

    render_fn = lambda t: t.replace("@@TOKEN@@", "replaced")  # noqa: E731
    drifted, not_installed = get_quadlet_drift([svc], src, dst, render_fn=render_fn)
    assert drifted == []
    assert not_installed == []


def test_multiple_services_classified_correctly(tmp_path: Path) -> None:
    src = tmp_path / "quadlets" / "dev"
    dst = tmp_path / "systemd"
    src.mkdir(parents=True)
    dst.mkdir()

    ok = _svc("mongo")
    drifted_svc = _svc("apache")
    missing = _svc("session-manager")

    (src / ok.file).write_text("same")
    (dst / ok.file).write_text("same")

    (src / drifted_svc.file).write_text("new")
    (dst / drifted_svc.file).write_text("old")

    (src / missing.file).write_text("content")
    # missing target intentionally absent

    drifted, not_installed = get_quadlet_drift([ok, drifted_svc, missing], src, dst, render_fn=lambda t: t)
    assert drifted == [drifted_svc]
    assert not_installed == [missing]


# ── setup_service_env_files ────────────────────────────────────────────────────


def test_setup_creates_annotation_env_from_example(tmp_path: Path, capsys) -> None:
    emu_example = tmp_path / "external" / "annotation-server" / ".env-example"
    emu_example.parent.mkdir(parents=True)
    emu_example.write_text("NORMAL_KEY=value\nMONGO_URI=secret\n")

    setup_service_env_files(tmp_path)

    target = tmp_path / "mounts" / "annotation-server" / ".env"
    assert target.exists()
    content = target.read_text()
    assert "NORMAL_KEY=value" in content
    assert "MONGO_URI" not in content  # stripped as a secret key


def test_setup_skips_annotation_env_if_already_exists(tmp_path: Path, capsys) -> None:
    annotation_env = tmp_path / "mounts" / "annotation-server" / ".env"
    annotation_env.parent.mkdir(parents=True)
    annotation_env.write_text("existing content")

    setup_service_env_files(tmp_path)

    # File should be unchanged
    assert annotation_env.read_text() == "existing content"
    out = capsys.readouterr().out
    assert "already exists" in out


def test_setup_warns_when_emu_example_missing(tmp_path: Path, capsys) -> None:
    # Neither example nor target exists
    setup_service_env_files(tmp_path)
    out = capsys.readouterr().out
    assert "not found" in out or "deploy update" in out


def test_setup_creates_wsrng_env_from_example(tmp_path: Path, capsys) -> None:
    wsrng_example = tmp_path / "external" / "wsrng-server" / ".env-example"
    wsrng_example.parent.mkdir(parents=True)
    wsrng_example.write_text("PORT=9010\n")

    setup_service_env_files(tmp_path)

    target = tmp_path / "external" / "wsrng-server" / ".env"
    assert target.exists()
    assert "PORT=9010" in target.read_text()


# ── quadlet contents ───────────────────────────────────────────────────────────


def test_no_quadlet_mounts_etc_timezone() -> None:
    # /etc/timezone is Debian-legacy: Ubuntu 26.04+ and most systemd distros
    # ship only /etc/localtime, and a missing bind source fails the unit.
    quadlets = Path(__file__).resolve().parents[2] / "quadlets"
    offenders = [
        str(f.relative_to(quadlets)) for f in sorted(quadlets.rglob("*.container")) if "/etc/timezone" in f.read_text()
    ]
    assert offenders == []


# ── R2 pins: call-site positional contract + env-file skip paths ─────────────


class _Sentinel(Exception):
    pass


def test_show_quadlet_table_passes_dirs_in_declared_order(monkeypatch, tmp_path):
    """R2: swapping quadlets_dir and systemd_dir at the status.py call site
    kept all 382 tests green - the helper was only proven for its own calls,
    never for how its consumer invokes it."""
    import vispctl.quadlets as qmod
    import vispctl.status as status_mod

    seen = {}

    def spy(services, quadlets_dir, systemd_dir, render_fn):
        seen["quadlets_dir"] = quadlets_dir
        seen["systemd_dir"] = systemd_dir
        raise _Sentinel

    monkeypatch.setattr(qmod, "get_quadlet_drift", spy)
    monkeypatch.setattr(qmod, "get_quadlets_dir", lambda mode: tmp_path / "repo-quadlets")

    systemd_dir = tmp_path / "installed"
    try:
        status_mod.show_quadlet_table([_svc("mongo")], "dev", None, systemd_dir, lambda t: t)
    except _Sentinel:
        pass

    assert seen["quadlets_dir"] == tmp_path / "repo-quadlets"
    assert seen["systemd_dir"] == systemd_dir


def _proj(tmp_path, emu_example=True, wsrng_example=True):
    proj = tmp_path / "proj"
    for svc, has_example in (
        ("annotation-server", emu_example),
        ("wsrng-server", wsrng_example),
    ):
        ext = proj / "external" / svc
        ext.mkdir(parents=True)
        if has_example:
            (ext / ".env-example").write_text("TEMPLATE-CONTENT\n")
    return proj


def test_setup_env_files_never_clobbers_existing_env(tmp_path, capsys):
    """R2 M10: printing 'already exists' and then overwriting anyway survived."""
    proj = _proj(tmp_path)
    annotation_env = proj / "mounts" / "annotation-server"
    annotation_env.mkdir(parents=True)
    (annotation_env / ".env").write_text("OPERATOR-DATA\n")
    (proj / "external" / "wsrng-server" / ".env").write_text("OPERATOR-DATA\n")

    setup_service_env_files(proj)

    out = capsys.readouterr().out
    assert out.count("already exists") == 2
    assert (annotation_env / ".env").read_text() == "OPERATOR-DATA\n"
    assert (proj / "external" / "wsrng-server" / ".env").read_text() == "OPERATOR-DATA\n"


def test_setup_env_files_warns_per_service_when_example_missing(tmp_path, capsys):
    """R2 M11/M13: deleting either individual warning survived the old suite."""
    proj = _proj(tmp_path, emu_example=False, wsrng_example=True)
    setup_service_env_files(proj)
    out = capsys.readouterr().out
    assert "annotation-server/.env-example not found" in out
    assert "Created external/wsrng-server/.env" in out
    assert "wsrng-server/.env-example not found" not in out


def test_local_idp_selected_domain_aware_default():
    from vispctl.quadlets import local_idp_selected

    assert local_idp_selected({"BASE_DOMAIN": "visp.local"}, "prod") is True
    assert local_idp_selected({"BASE_DOMAIN": "visp.humlab.umu.se"}, "prod") is False
    assert local_idp_selected({"BASE_DOMAIN": "visp.humlab.umu.se"}, "dev") is True
    # explicit beats default in both directions
    assert local_idp_selected({"BASE_DOMAIN": "visp.humlab.umu.se", "LOCAL_IDP_ENABLED": "true"}, "prod") is True
    assert local_idp_selected({"BASE_DOMAIN": "visp.local", "LOCAL_IDP_ENABLED": "false"}, "dev") is False
    assert local_idp_selected({"BASE_DOMAIN": "visp.local", "LOCAL_IDP_ENABLED": "0"}, "prod") is False

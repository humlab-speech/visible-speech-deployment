

def test_local_idp_disabled_default_is_domain_aware(tmp_path, monkeypatch):
    from vispctl import service

    monkeypatch.setattr("vispctl.config.get_config", lambda: type("C", (), {"project_dir": tmp_path})())
    (tmp_path / ".visp-mode").write_text("prod")

    env = tmp_path / ".env"
    env.write_text("BASE_DOMAIN=visp.humlab.umu.se\n")
    assert "local-idp" in service.get_disabled_optional_services(tmp_path)

    env.write_text("BASE_DOMAIN=visp.local\n")
    assert "local-idp" not in service.get_disabled_optional_services(tmp_path)

    env.write_text("BASE_DOMAIN=visp.humlab.umu.se\nLOCAL_IDP_ENABLED=true\n")
    assert "local-idp" not in service.get_disabled_optional_services(tmp_path)

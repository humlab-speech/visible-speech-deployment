"""ensure_certs: manage_sp_cert=False must neither create nor rotate sp-cert."""

import shutil

import pytest

from vispctl.certs import ensure_certs


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl required")
def test_sp_cert_not_created_when_unmanaged(tmp_path):
    ensure_certs(tmp_path, "fed.example", manage_sp_cert=False)
    assert not (tmp_path / "certs" / "sp-cert" / "cert.pem").exists()
    assert (tmp_path / "certs" / "fed.example" / "cert.crt").exists()  # TLS still managed


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl required")
def test_sp_cert_created_when_managed(tmp_path):
    ensure_certs(tmp_path, "bench.local", manage_sp_cert=True)
    assert (tmp_path / "certs" / "sp-cert" / "cert.pem").read_text().startswith("-----BEGIN")

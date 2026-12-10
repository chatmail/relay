"""Functional tests for tls_external_cert_and_key option."""

import importlib.resources
import json
import subprocess

import chatmaild.newemail
import pytest
from chatmaild.config import read_config, write_initial_config

from cmdeploy.deployers import get_tls_deployer
from cmdeploy.external.deployer import ExternalTlsDeployer
from cmdeploy.selfsigned.deployer import (
    SelfSignedTlsDeployer,
    openssl_selfsigned_args,
    selfsigned_cert_script,
)


def make_external_config(tmp_path, cert_key=None):
    inipath = tmp_path / "chatmail.ini"
    overrides = {}
    if cert_key is not None:
        overrides["tls_external_cert_and_key"] = cert_key
    write_initial_config(inipath, "chat.example.org", overrides=overrides)
    return inipath


def test_external_tls_config_reads_paths(tmp_path):
    inipath = make_external_config(
        tmp_path,
        cert_key=(
            "/etc/letsencrypt/live/chat.example.org/fullchain.pem"
            " /etc/letsencrypt/live/chat.example.org/privkey.pem"
        ),
    )
    config = read_config(inipath)
    assert config.tls_cert_mode == "external"
    assert (
        config.tls_cert_path == "/etc/letsencrypt/live/chat.example.org/fullchain.pem"
    )
    assert config.tls_key_path == "/etc/letsencrypt/live/chat.example.org/privkey.pem"


def test_external_tls_missing_option_uses_acme(tmp_path):
    config = read_config(make_external_config(tmp_path))
    assert config.tls_cert_mode == "acme"


def test_external_tls_bad_format_raises(tmp_path):
    inipath = make_external_config(tmp_path, cert_key="/only/one/path.pem")
    with pytest.raises(ValueError, match="two space-separated"):
        read_config(inipath)


def test_external_tls_three_paths_raises(tmp_path):
    inipath = make_external_config(tmp_path, cert_key="/a /b /c")
    with pytest.raises(ValueError, match="two space-separated"):
        read_config(inipath)


def test_external_tls_no_dclogin_url(tmp_path, capsys, monkeypatch):
    inipath = make_external_config(
        tmp_path, cert_key="/certs/fullchain.pem /certs/privkey.pem"
    )
    monkeypatch.setattr(chatmaild.newemail, "CONFIG_PATH", str(inipath))
    chatmaild.newemail.print_new_account()
    out, _ = capsys.readouterr()
    lines = out.split("\n")
    dic = json.loads(lines[2])
    assert "dclogin_url" not in dic


def test_external_tls_selects_correct_deployer(tmp_path):
    inipath = make_external_config(
        tmp_path, cert_key="/certs/fullchain.pem /certs/privkey.pem"
    )
    config = read_config(inipath)
    deployer = get_tls_deployer(config, "chat.example.org")

    assert isinstance(deployer, ExternalTlsDeployer)
    assert not isinstance(deployer, SelfSignedTlsDeployer)
    assert deployer.cert_path == "/certs/fullchain.pem"
    assert deployer.key_path == "/certs/privkey.pem"


def test_new_tls_selfsigned_keys_are_p384(tmp_path):
    # Chrome distrusts P-256 CA keys from 2027-03-15 and advises moving leaf keys off it
    # see https://blog.google/security/keeping-https-connections-safe-in-chrome/
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    args = openssl_selfsigned_args("chat.example.org", cert, key)
    subprocess.run(args, check=True, capture_output=True)
    text = subprocess.check_output(["openssl", "x509", "-noout", "-text", "-in", cert])
    assert b"NIST CURVE: P-384" in text and b"ecdsa-with-SHA384" in text

    target = importlib.resources.files("cmdeploy") / "acmetool/target.yaml.j2"
    assert "ecdsa-curve: nistp384" in target.read_text()


def test_selfsigned_p256_cert_is_replaced_once(tmp_path):
    # a core that pins self-signed certificates on first sight should only ever see P-384
    cert, key, reloaded = tmp_path / "cert.pem", tmp_path / "key.pem", tmp_path / "reloaded"
    args = ["openssl", "req", "-x509", "-noenc", "-subj", "/CN=old"]
    args += ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"]
    subprocess.run([*args, "-keyout", key, "-out", cert], check=True, capture_output=True)
    script = selfsigned_cert_script("chat.example.org", cert, key, f"touch {reloaded}")

    subprocess.run(["sh", "-c", script], check=True, capture_output=True)
    text = subprocess.check_output(["openssl", "x509", "-noout", "-text", "-in", cert])
    assert b"NIST CURVE: P-384" in text and b"chat.example.org" in text
    assert reloaded.exists() and not list(tmp_path.glob("*.new"))

    reloaded.unlink()
    before = cert.read_bytes()
    subprocess.run(["sh", "-c", script], check=True, capture_output=True)
    assert cert.read_bytes() == before and not reloaded.exists()

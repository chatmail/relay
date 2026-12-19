import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cmdeploy.filtermail import deployer as filtermail_deployer


@pytest.mark.parametrize("ini_changed", [False, True])
def test_activate_restarts_on_ini_change(tmp_path, monkeypatch, ini_changed):
    ini = tmp_path / "chatmail.ini"
    ini.write_bytes(b"[params]\nmax_user_send_burst_size = 10\n")
    remote_sha256 = (
        None if ini_changed else hashlib.sha256(ini.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(
        filtermail_deployer,
        "host",
        SimpleNamespace(get_fact=lambda cls, path: remote_sha256),
    )
    deployer = filtermail_deployer.FiltermailDeployer(
        SimpleNamespace(_inipath=ini, ipv4_relay=None)
    )

    with patch("cmdeploy.basedeploy.systemd.service") as mock_service:
        deployer.activate()

    restarted = [call.kwargs["restarted"] for call in mock_service.call_args_list]
    assert restarted == [ini_changed] * 3

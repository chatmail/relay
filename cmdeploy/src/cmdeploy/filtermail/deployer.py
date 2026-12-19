import hashlib
import os
from pathlib import Path

from pyinfra import facts, host
from pyinfra.facts.files import File, Sha256File
from pyinfra.operations import server, files

from cmdeploy.basedeploy import Deployer
from cmdeploy.pins import FILTERMAIL_ARTIFACTS

class FiltermailDeployer(Deployer):
    required_users = [("vmail", None, ["vmail"])]
    services = ["filtermail", "filtermail-incoming", "filtermail-transport"]
    bin_path = "/usr/local/bin/filtermail"
    config_path = "/usr/local/lib/chatmaild/chatmail.ini"

    def __init__(self, config):
        self.config = config
        self.is_ipv4_only = config.ipv4_relay

    def install(self):
        local_bin = os.environ.get("CHATMAIL_FILTERMAIL_BINARY")
        if local_bin:
            self.put_executable(
                src=local_bin,
                dest=self.bin_path,
            )
            return

        arch = host.get_fact(facts.server.Arch)
        url, sha256sum = FILTERMAIL_ARTIFACTS[arch]
        self.download_executable(url, self.bin_path, sha256sum)

    def configure(self):
        # this is "opendkim" for historical reasons, we no longer use OpenDKIM.
        dkim_selector = "opendkim"

        for service in self.services:
            self.ensure_systemd_unit(
                f"filtermail/{service}.service.j2",
                bin_path=self.bin_path,
                config_path=self.config_path,
            )

        # === DKIM ===
        if not self.is_ipv4_only:
            self.ensure_directory(
                "/etc/dkimkeys",
                owner="vmail",
                mode="750",
            )

            if not host.get_fact(File, f"/etc/dkimkeys/{dkim_selector}.private"):
                server.shell(
                    name="Generate DKIM key",
                    commands=[
                        f"openssl genrsa -out /etc/dkimkeys/{dkim_selector}.private 2048"
                    ],
                    _use_su_login=True,
                    _su_user="vmail",
                )

            files.file(
                name=f"chown DKIM key: /etc/dkimkeys/{dkim_selector}.private",
                path=f"/etc/dkimkeys/{dkim_selector}.private",
                user="vmail",
                group="vmail",
                mode="400"
            )

    def activate(self):
        ini_sha256 = hashlib.sha256(Path(self.config._inipath).read_bytes()).hexdigest()
        if host.get_fact(Sha256File, path=self.config_path) != ini_sha256:
            self.need_restart = True
        for service in self.services:
            self.ensure_service(f"{service}.service")

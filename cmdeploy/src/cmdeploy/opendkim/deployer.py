"""
Removes previously used OpenDKIM
"""

from pyinfra.operations import apt

from cmdeploy.basedeploy import Deployer


class OpendkimDeployer(Deployer):
    def install(self):
        apt.packages(
            name="apt install opendkim opendkim-tools",
            packages=["opendkim", "opendkim-tools"],
            present=False,
        )

    def configure(self):
        """Removes OpenDKIM files"""

        self.remove_directory("/etc/opendkim")
        self.remove_file("/etc/dkimkeys/KeyTable")
        self.remove_file("/etc/dkimkeys/SigningTable")
        self.remove_file("/etc/dkimkeys/opendkim.txt")
        self.remove_file("/etc/dkimkeys/README.PrivateKeys")
        self.remove_directory("/var/spool/postfix/opendkim")
        self.remove_file("/etc/systemd/system/opendkim.service.d/10-prevent-memory-leak.conf")

    def activate(self):
        self.ensure_service(
            "opendkim.service",
            running=False,
            enabled=False,
        )

"""
Chat Mail pyinfra deploy.
"""

import shutil
import subprocess
import sys
from io import BytesIO, StringIO
from pathlib import Path

from chatmaild.config import read_config
from pyinfra import facts, host, logger
from pyinfra.api import FactBase
from pyinfra.facts import hardware
from pyinfra.facts.files import Sha256File
from pyinfra.facts.systemd import SystemdEnabled
from pyinfra.operations import apt, files, pip, server, systemd

from cmdeploy.cmdeploy import Out

from .acmetool import AcmetoolDeployer
from .basedeploy import (
    Deployer,
    Deployment,
    activate_remote_units,
    blocked_service_startup,
    configure_remote_units,
    has_systemd,
    is_in_container,
)
from .dovecot.deployer import DovecotDeployer
from .external.deployer import ExternalTlsDeployer
from .filtermail.deployer import FiltermailDeployer
from .mtail.deployer import MtailDeployer
from .nginx.deployer import NginxDeployer
from .opendkim.deployer import OpendkimDeployer
from .pins import IROH_ARTIFACTS, TURN_ARTIFACTS
from .postfix.deployer import PostfixDeployer
from .selfsigned.deployer import SelfSignedTlsDeployer
from .www import build_webpages, find_merge_conflict, get_paths

OLD_JOURNALD_SHA256 = "107c678516c972d5293a67386458fd4785d467cfa2f2b7174185e9a74e034be5"


class Port(FactBase):
    """
    Returns the process occupying a port.
    """

    def command(self, port: int) -> str:
        return (
            "ss -lptn 'src :%d' | awk 'NR>1 {print $6,$7}' | sed 's/users:((\"//;s/\".*//'"
            % (port,)
        )

    def process(self, output: [str]) -> str:
        return output[0]


def _build_chatmaild(dist_dir) -> None:
    dist_dir = Path(dist_dir).resolve()
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    dist_dir.mkdir()
    subprocess.check_output(
        [sys.executable, "-m", "build", "-n"]
        + ["--sdist", "chatmaild", "--outdir", str(dist_dir)]
    )
    entries = list(dist_dir.iterdir())
    assert len(entries) == 1
    return entries[0]


def remove_legacy_artifacts():
    if not has_systemd():
        return
    # disable legacy doveauth-dictproxy.service
    if host.get_fact(SystemdEnabled).get("doveauth-dictproxy.service"):
        systemd.service(
            name="Disable legacy doveauth-dictproxy.service",
            service="doveauth-dictproxy.service",
            running=False,
            enabled=False,
        )


def _install_remote_venv_with_chatmaild(deployer) -> None:
    remove_legacy_artifacts()
    dist_file = _build_chatmaild(dist_dir=Path("chatmaild/dist"))
    remote_base_dir = "/usr/local/lib/chatmaild"
    remote_dist_file = f"{remote_base_dir}/dist/{dist_file.name}"
    remote_venv_dir = f"{remote_base_dir}/venv"

    apt.packages(
        name="apt install python3-virtualenv",
        packages=["python3-virtualenv"],
    )

    deployer.ensure_directory(f"{remote_base_dir}/dist")
    deployer.put_file(
        src=dist_file.open("rb"),
        dest=remote_dist_file,
    )

    # Remove venv if its Python major.minor doesn't match the system Python
    server.shell(
        name="remove stale chatmaild venv if python version changed",
        commands=[
            "\n".join(
                [
                    r"re='[0-9]+\.[0-9]+'",  # major.minor out of 'Python X.Y.Z'
                    'sys_version=$(python3 --version 2>/dev/null | grep -oE "$re")',
                    f'venv_version=$({remote_venv_dir}/bin/python --version 2>/dev/null | grep -oE "$re")',
                    # an empty sys_version means we could not tell: keep the venv
                    f'[ -z "$sys_version" ] || [ "$sys_version" = "$venv_version" ] '
                    f"|| rm -rf {remote_venv_dir}",
                ]
            )
        ],
    )

    pip.virtualenv(
        name=f"chatmaild virtualenv {remote_venv_dir}",
        path=remote_venv_dir,
        always_copy=True,
    )

    apt.packages(
        name="install gcc and headers to build crypt_r source package",
        packages=["gcc", "python3-dev"],
    )

    server.shell(
        name=f"forced pip-install {dist_file.name}",
        commands=[
            f"{remote_venv_dir}/bin/pip install --force-reinstall {remote_dist_file}"
        ],
    )


def _configure_remote_venv_with_chatmaild(deployer, config) -> None:
    remote_base_dir = "/usr/local/lib/chatmaild"
    remote_chatmail_inipath = f"{remote_base_dir}/chatmail.ini"

    deployer.put_file(
        src=config._getbytefile(),
        dest=remote_chatmail_inipath,
    )

    deployer.remove_file("/etc/cron.d/chatmail-metrics")
    deployer.remove_file("/var/www/html/metrics")


class UnboundDeployer(Deployer):
    def __init__(self, config):
        self.config = config

    def install(self):
        # On an IPv4-only system, if unbound is started but not configured,
        # it causes subsequent steps to fail to resolve hosts.
        with blocked_service_startup():
            # dns-root-data is an optional package
            # that contains /usr/share/dns/root.key
            #
            # This file is copied into /var/lib/unbound/root.key
            # at the start of "unbound" systemd unit
            # by /usr/libexec/unbound-helper shell script
            # from the "unbound" package as of version 1.17.1-2+deb12u4
            #
            # The same /var/lib/unbound/root.key can be retrieved directly
            # following the procedure from
            # <https://www.rfc-editor.org/info/rfc7958/#section-3.1>
            # with "unbound-anchor -a /var/lib/unbound/root.key"
            # We don't install and use "unbound-anchor".
            apt.packages(
                name="Install unbound",
                packages=["unbound", "dns-root-data", "dnsutils"],
            )

    def configure(self):
        # Remove dynamic resolver managers that compete for /etc/resolv.conf.
        apt.packages(
            name="Purge resolvconf",
            packages=["resolvconf"],
            present=False,
            extra_uninstall_args="--purge",
        )
        # systemd-resolved can't be purged due to dependencies; stop and mask.
        server.shell(
            name="Stop and mask systemd-resolved",
            commands=[
                "systemctl stop systemd-resolved.service || true",
                "systemctl mask systemd-resolved.service",
            ],
        )
        # Configure unbound resolver with Quad9 fallback and a trailing newline
        # (SolusVM bug).
        self.put_file(
            src=BytesIO(b"nameserver 127.0.0.1\nnameserver 9.9.9.9\n"),
            dest="/etc/resolv.conf",
            force=True,
        )
        self.ensure_directory(
            path="/etc/unbound/unbound.conf.d",
        )
        self.put_template(
            "unbound/unbound.conf.j2",
            "/etc/unbound/unbound.conf.d/chatmail.conf",
            disable_ipv6=self.config.disable_ipv6,
        )

    def activate(self):
        server.shell(
            name="Generate root keys for validating DNSSEC",
            commands=[
                "systemctl reset-failed unbound.service",
            ],
        )

        self.ensure_service("unbound.service")

        self.ensure_service(
            "unbound-resolvconf.service",
            running=False,
            enabled=False,
        )


class MtastsDeployer(Deployer):
    def configure(self):
        # Remove configuration.
        self.remove_file("/etc/mta-sts-daemon.yml")
        self.remove_directory("/usr/local/lib/postfix-mta-sts-resolver")
        self.remove_file("/etc/systemd/system/mta-sts-daemon.service")

    def activate(self):
        self.ensure_service(
            "mta-sts-daemon.service",
            running=False,
            enabled=False,
        )


class WebsiteDeployer(Deployer):
    def __init__(self, config):
        self.config = config

    def install(self):
        self.ensure_directory("/var/www")

    def configure(self):
        www_path, src_dir, build_dir = get_paths(self.config)
        # if www_folder was set to a non-existing folder, skip upload
        if not www_path.is_dir():
            logger.warning("Building web pages is disabled in chatmail.ini, skipping")
        elif (path := find_merge_conflict(src_dir)) is not None:
            logger.warning(
                f"Merge conflict found in {path}, skipping website deployment. Fix merge conflict if you want to upload your web page."
            )
        else:
            # if www_folder is a hugo page, build it
            if build_dir:
                www_path = build_webpages(src_dir, build_dir, self.config)
                if www_path is None:
                    logger.warning("Web page build failed, skipping website deployment")
                    return
            # if it is not a hugo page, upload it as is
            files.rsync(
                f"{www_path}/", "/var/www/html", flags=["-avz", "--chown=www-data"]
            )


class LegacyRemoveDeployer(Deployer):
    def install(self):
        apt.packages(name="Remove rspamd", packages="rspamd", present=False)

        # unbound-anchor was used to download /var/lib/unbound/root.key
        # It is replaced by dns-root-data which contains /usr/share/dns/root.key.
        # unbound systemd unit copies /usr/share/dns/root.key
        # into /var/lib/unbound/root.key automatically on start
        # as long as /usr/share/dns/root.key is present.
        apt.packages(name="Remove unbound-anchor", packages="unbound-anchor", present=False)

        # remove historic expunge script
        # which is now implemented through a systemd timer (chatmail-expire)
        self.remove_file("/etc/cron.d/expunge")

        # Remove OBS repository key that is no longer used.
        self.remove_file("/etc/apt/keyrings/obs-home-deltachat.gpg")
        self.ensure_line(
            path="/etc/apt/sources.list",
            line="deb [signed-by=/etc/apt/keyrings/obs-home-deltachat.gpg] https://download.opensuse.org/repositories/home:/deltachat/Debian_12/ ./",
            escape_regex_characters=True,
            present=False,
        )

        # prior relay versions used filelogging
        self.remove_directory("/var/log/journal/")
        # remove echobot if it is still running
        if has_systemd() and host.get_fact(SystemdEnabled).get("echobot.service"):
            systemd.service(
                name="Disable echobot.service",
                service="echobot.service",
                running=False,
                enabled=False,
            )

        # chatmail-fsreport was folded into chatmail-expiry
        timer = "chatmail-fsreport.timer"
        if has_systemd() and host.get_fact(SystemdEnabled).get(timer):
            systemd.service(
                name=f"Disable {timer}",
                service=timer,
                running=False,
                enabled=False,
            )
        self.remove_file(f"/etc/systemd/system/{timer}")
        self.remove_file("/etc/systemd/system/chatmail-fsreport.service")


def check_config(config):
    mail_domain = config.mail_domain
    if mail_domain != "testrun.org" and not mail_domain.endswith(".testrun.org"):
        blocked_words = "merlinux schmieder testrun.org".split()
        for key in config.__dict__:
            value = config.__dict__[key]
            if key.startswith("privacy") and any(
                x in str(value) for x in blocked_words
            ):
                raise ValueError(
                    f"please set your own privacy contacts/addresses in {config._inipath}"
                )
    return config


class TurnDeployer(Deployer):
    bin_path = "/usr/local/bin/chatmail-turn"

    def __init__(self, mail_domain):
        self.mail_domain = mail_domain
        self.units = ["turnserver"]

    def install(self):
        (url, sha256sum) = TURN_ARTIFACTS[host.get_fact(facts.server.Arch)]
        self.download_executable(url, self.bin_path, sha256sum)

    def configure(self):
        configure_remote_units(
            self, self.mail_domain, self.units, bin_path=self.bin_path
        )

    def activate(self):
        activate_remote_units(self, self.units)


class IrohDeployer(Deployer):
    bin_path = "/usr/local/bin/iroh-relay"
    config_path = "/etc/iroh-relay.toml"

    def __init__(self, enable_iroh_relay):
        self.enable_iroh_relay = enable_iroh_relay

    def install(self):
        (url, sha256sum) = IROH_ARTIFACTS[host.get_fact(facts.server.Arch)]
        self.download_executable(
            url,
            self.bin_path,
            sha256sum,
            extract="gunzip | tar -xf - ./iroh-relay -O",
        )

    def configure(self):
        self.ensure_systemd_unit(
            "iroh-relay.service.j2",
            bin_path=self.bin_path,
            config_path=self.config_path,
        )
        self.put_file("iroh-relay.toml", self.config_path)

    def activate(self):
        self.ensure_service(
            "iroh-relay.service",
            enabled=self.enable_iroh_relay,
        )


class JournaldDeployer(Deployer):
    def configure(self):
        self.put_file("90-volatile-logging.conf", "/etc/systemd/journald.conf.d/90-volatile-logging.conf")
        if host.get_fact(Sha256File, "/etc/systemd/journald.conf") == OLD_JOURNALD_SHA256:
            server.shell(
                name="Restore Debian's journald.conf",
                commands=[
                    "rm /etc/systemd/journald.conf",
                    "DEBIAN_FRONTEND=noninteractive apt-get install -y --reinstall -o Dpkg::Options::=--force-confmiss systemd",
                ],
            )

    def activate(self):
        self.ensure_service("systemd-journald.service")


class ChatmailVenvDeployer(Deployer):
    def __init__(self, config):
        self.config = config
        self.units = (
            # doveauth must restart when chatmaild/ini file changes
            "doveauth",
            "chatmail-metadata",
            "lastlogin",
            "chatmail-expire",
            "chatmail-expire.timer",
        )

    def install(self):
        _install_remote_venv_with_chatmaild(self)

    def configure(self):
        _configure_remote_venv_with_chatmaild(self, self.config)
        configure_remote_units(self, self.config.mail_domain_bare, self.units)

    def activate(self):
        activate_remote_units(self, self.units)


class ChatmailDeployer(Deployer):
    required_users = [
        ("vmail", "vmail", None),
        ("iroh", None, None),
    ]

    def __init__(self, config):
        self.config = config
        self.mail_domain = config.mail_domain

    def install(self):
        self.put_file(
            src=BytesIO(b'APT::Install-Recommends "false";\n'),
            dest="/etc/apt/apt.conf.d/00InstallRecommends",
        )
        # Pin dovecot-* to priority -1 before any apt operation, apt should
        # never manage dovecot as our version might be lower than the distro's.
        self.put_file(
            src=StringIO("Package: dovecot-*\nPin: version *\nPin-Priority: -1\n"),
            dest="/etc/apt/preferences.d/pin-dovecot",
        )
        apt.update(name="apt update", cache_time=24 * 3600)
        apt.upgrade(name="upgrade apt packages", auto_remove=True)

        apt.packages(
            name="Install curl",
            packages=["curl"],
        )

        apt.packages(
            name="Install rsync",
            packages=["rsync"],
        )

    def configure(self):
        # metadata crashes if the mailboxes dir does not exist
        self.ensure_directory(
            str(self.config.mailboxes_dir),
            owner="vmail",
            mode="700",
        )

        # This file is used by auth proxy.
        # https://wiki.debian.org/EtcMailName
        server.shell(
            name="Setup /etc/mailname",
            commands=[
                f"echo {self.mail_domain} >/etc/mailname; chmod 644 /etc/mailname"
            ],
        )


class FcgiwrapDeployer(Deployer):
    def install(self):
        apt.packages(
            name="Install fcgiwrap",
            packages=["fcgiwrap"],
        )

    def activate(self):
        self.ensure_service("fcgiwrap.service")


class GithashDeployer(Deployer):
    def activate(self):
        try:
            git_hash = subprocess.check_output(["git", "rev-parse", "HEAD"]).decode()
        except Exception:
            git_hash = "unknown\n"
        try:
            git_diff = subprocess.check_output(["git", "diff"]).decode()
        except Exception:
            git_diff = ""
        self.put_file(src=StringIO(git_hash + git_diff), dest="/etc/chatmail-version")


def get_tls_deployer(config, mail_domain):
    """Select the appropriate TLS deployer based on config."""
    tls_domains = [mail_domain, f"mta-sts.{mail_domain}", f"www.{mail_domain}"]

    if config.tls_cert_mode == "acme":
        return AcmetoolDeployer(config.acme_email, tls_domains)
    elif config.tls_cert_mode == "self":
        return SelfSignedTlsDeployer(mail_domain)
    elif config.tls_cert_mode == "external":
        return ExternalTlsDeployer(config.tls_cert_path, config.tls_key_path)
    else:
        raise ValueError(f"Unknown tls_cert_mode: {config.tls_cert_mode}")


def deploy_chatmail(config_path: Path, disable_mail: bool, website_only: bool) -> None:
    """Deploy a chat-mail instance.

    :param config_path: path to chatmail.ini
    :param disable_mail: whether to disable postfix & dovecot
    :param website_only: if True, only deploy the website
    """
    config = read_config(config_path)
    check_config(config)
    bare_host = config.mail_domain_bare

    if website_only:
        Deployment().perform_stages([WebsiteDeployer(config)])
        return

    # Check if mtail_address interface is available (if configured)
    if config.mtail_address and config.mtail_address not in (
        "127.0.0.1",
        "::1",
        "localhost",
    ):
        ipv4_addrs = host.get_fact(hardware.Ipv4Addrs)
        all_addresses = [addr for addrs in ipv4_addrs.values() for addr in addrs]
        if config.mtail_address not in all_addresses:
            Out().red(
                f"Deploy failed: mtail_address {config.mtail_address} is not available (VPN up?).\n"
            )
            exit(1)

    if not is_in_container():
        port_services = [
            (["master", "smtpd"], 25),
            ("unbound", 53),
        ]
        if config.tls_cert_mode == "acme":
            port_services.append(("acmetool", 402))
        port_services += [
            (["imap-login", "dovecot"], 143),
            # acmetool previously listened on port 80,
            # so don't complain during upgrade that moved it to port 402
            # and gave the port to nginx.
            (["acmetool", "nginx"], 80),
            ("nginx", 443),
            (["master", "smtpd"], 465),
            (["master", "smtpd"], 587),
            (["dovecot", "imap-login"], 993),
            ("iroh-relay", 3340),
            ("mtail", 3903),
            (["dovecot", "stats"], 3904),
            ("nginx", 8443),
            (["master", "smtpd"], config.postfix_reinject_port),
            (["master", "smtpd"], config.postfix_reinject_port_incoming),
            ("filtermail", config.filtermail_smtp_port),
            ("filtermail", config.filtermail_smtp_port_incoming),
            ("filtermail", config.filtermail_http_port_incoming),
            ("filtermail", config.filtermail_lmtp_port_transport),
        ]
        for service, port in port_services:
            print(f"Checking if port {port} is available for {service}...")
            running_service = host.get_fact(Port, port=port)
            services = [service] if isinstance(service, str) else service
            if running_service:
                if running_service not in services:
                    Out().red(
                        f"Deploy failed: port {port} is occupied by: {running_service}"
                    )
                    exit(1)

    tls_deployer = get_tls_deployer(config, bare_host)

    all_deployers = [
        ChatmailDeployer(config),
        LegacyRemoveDeployer(),
        FiltermailDeployer(),
        JournaldDeployer(),
        UnboundDeployer(config),
        TurnDeployer(bare_host),
        IrohDeployer(config.enable_iroh_relay),
        tls_deployer,
        WebsiteDeployer(config),
        ChatmailVenvDeployer(config),
        MtastsDeployer(),
        *([] if config.ipv4_relay else [OpendkimDeployer(bare_host)]),
        # Dovecot should be started before Postfix
        # because it creates authentication socket
        # required by Postfix.
        DovecotDeployer(config, disable_mail),
        PostfixDeployer(config, disable_mail),
        FcgiwrapDeployer(),
        NginxDeployer(config),
        MtailDeployer(config.mtail_address),
        GithashDeployer(),
    ]

    Deployment().perform_stages(all_deployers)

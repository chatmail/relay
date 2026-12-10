import shlex

from pyinfra.operations import server

from ..basedeploy import Deployer


def openssl_selfsigned_args(domain, cert_path, key_path, days=36500):
    """Return the openssl argument list for a self-signed certificate.

    The certificate uses an EC P-384 key with SAN entries for *domain*,
    ``www.<domain>`` and ``mta-sts.<domain>``.
    """
    return [
        "openssl", "req", "-x509",
        "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-384", "-sha384",
        "-noenc", "-days", str(days),
        "-keyout", str(key_path),
        "-out", str(cert_path),
        "-subj", f"/CN={domain}",
        # Mark as end-entity cert so it cannot be used as a CA to sign others.
        "-addext", "basicConstraints=critical,CA:FALSE",
        "-addext", "extendedKeyUsage=serverAuth,clientAuth",
        "-addext",
        f"subjectAltName=DNS:{domain},DNS:www.{domain},DNS:mta-sts.{domain}",
    ]


def selfsigned_cert_script(domain, cert_path, key_path, reload):
    """Return a shell script that replaces a missing or non-P-384 certificate.

    Earlier releases made P-256 certificates and we replace them once
    so that a (future) client pinning self-signed certificates on first sight sees P-384.
    *reload* runs after a replacement:
    dovecot, nginx and postfix otherwise keep the old certificate until reloaded.
    """
    cert, key = shlex.quote(str(cert_path)), shlex.quote(str(key_path))
    args = openssl_selfsigned_args(domain, f"{cert_path}.new", f"{key_path}.new")
    return f"""set -e
if openssl x509 -in {cert} -noout -text 2>/dev/null | grep -q 'NIST CURVE: P-384'; then
    exit 0
fi
{shlex.join(args)}
mv {key}.new {key}
mv {cert}.new {cert}
{reload}
"""


class SelfSignedTlsDeployer(Deployer):
    """Generates a self-signed TLS certificate for all chatmail endpoints."""

    def __init__(self, mail_domain):
        self.mail_domain = mail_domain
        self.cert_path = "/etc/ssl/certs/mailserver.pem"
        self.key_path = "/etc/ssl/private/mailserver.key"



    def configure(self):
        reload = "systemctl try-reload-or-restart dovecot nginx postfix"
        script = selfsigned_cert_script(
            self.mail_domain, self.cert_path, self.key_path, reload
        )
        server.shell(
            name="Generate self-signed P-384 TLS certificate if not present",
            commands=[script],
        )

    def activate(self):
        pass



"""Run one NEO application on HTTPS for the HUD and HTTP for existing LAN clients."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import http.client
import ipaddress
import os
import socket
import ssl
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from hypercorn.asyncio import serve
from hypercorn.config import Config

from neo_core.config import Settings

PORT = 8443
LAN = tuple(
    ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def address(cfg: Settings) -> ipaddress.IPv4Address:
    ip = ipaddress.IPv4Address(cfg.hud_https_ip)
    if not any(ip in block for block in LAN):
        raise ValueError("El HUD necesita una IPv4 privada de la red doméstica.")
    return ip


def origin(cfg: Settings) -> str:
    return f"https://{address(cfg)}:{PORT}"


def directory(cfg: Settings) -> Path:
    if not cfg.lab_secrets_dir:
        raise ValueError("Falta NEO_LAB_SECRETS_DIR.")
    path = Path(cfg.lab_secrets_dir).resolve() / "hud-https"
    if path.is_symlink() or path.resolve().is_relative_to(Path(cfg.workspace_root).resolve()):
        raise ValueError("El certificado del HUD debe quedar fuera del espacio del agente.")
    return path


def public_certificate(cfg: Settings) -> bytes:
    # Parse and re-encode only the public CA. Never send a caller-supplied path.
    cert = x509.load_der_x509_certificate((directory(cfg) / "neo.cer").read_bytes())
    return cert.public_bytes(serialization.Encoding.DER)


def _template(name: str, key, now: datetime, days: int, *, issuer: bool):
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=10))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=issuer, path_length=0 if issuer else None), True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=not issuer,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=issuer,
                crl_sign=issuer,
                encipher_only=False,
                decipher_only=False,
            ),
            True,
        )
    )


def provision(cfg: Settings) -> None:
    """Issue a single server certificate. The signing key only exists during issuance."""
    ip = address(cfg)
    root = directory(cfg)
    if root.exists():
        tls_config(cfg)
        return
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = datetime.now(UTC)
    issuer = ec.generate_private_key(ec.SECP256R1())
    private = ec.generate_private_key(ec.SECP256R1())
    name = f"NEO HUD {ip} - {now:%Y%m%d}"
    authority = (
        _template(name, issuer, now, 400, issuer=True)
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .sign(issuer, hashes.SHA256())
    )
    leaf = (
        _template(str(ip), private, now, 365, issuer=False)
        .issuer_name(authority.subject)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.public_key()), False
        )
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .sign(issuer, hashes.SHA256())
    )
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        stage = Path(tmp)
        (stage / "neo.cer").write_bytes(authority.public_bytes(serialization.Encoding.DER))
        (stage / "hud.pem").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
        with os.fdopen(
            os.open(stage / "hud.key", os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "wb"
        ) as fd:
            fd.write(
                private.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        stage.rename(root)


def tls_config(cfg: Settings) -> Config:
    root = directory(cfg)
    cert = x509.load_pem_x509_certificate((root / "hud.pem").read_bytes())
    cert.verify_directly_issued_by(x509.load_der_x509_certificate(public_certificate(cfg)))
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    if san.get_values_for_type(x509.IPAddress) != [address(cfg)]:
        raise ValueError("El certificado no corresponde a la IP configurada.")
    if not cert.not_valid_before_utc <= datetime.now(UTC) < cert.not_valid_after_utc:
        raise ValueError("Compruebe el reloj y la vigencia del certificado del HUD.")
    config = Config()
    config.certfile = str(root / "hud.pem")
    config.keyfile = str(root / "hud.key")
    config.bind = [f"0.0.0.0:{PORT}"]
    config.insecure_bind = ["0.0.0.0:8080"]
    config.workers = 1
    config.graceful_timeout = 10
    check = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    check.load_cert_chain(config.certfile, config.keyfile)
    return config


def check_listeners(cfg: Settings, http_port: int = 8080, tls_port: int = PORT) -> None:
    """Wait for both sockets, validating HTTPS with this installation's own certificate."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cadata=public_certificate(cfg))
    for _ in range(60):
        try:
            with socket.create_connection(("127.0.0.1", tls_port), timeout=2) as raw:
                with tls.wrap_socket(raw, server_hostname=str(address(cfg))) as sock:
                    sock.sendall(
                        b"GET /health HTTP/1.1\r\n"
                        + f"Host: {address(cfg)}:{tls_port}\r\nConnection: close\r\n\r\n".encode()
                    )
                    with http.client.HTTPResponse(sock) as result:
                        result.begin()
                        if result.status != 200:
                            raise OSError("HTTPS sin respuesta")
            check = http.client.HTTPConnection("127.0.0.1", http_port, timeout=2)
            try:
                check.request("GET", "/health")
                if check.getresponse().status == 200:
                    return
            finally:
                check.close()
        except ssl.SSLCertVerificationError:
            raise
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(1)
    raise SystemExit("No se pudo verificar el HUD en los dos puertos.")


def main():
    parser = argparse.ArgumentParser(description="HUD HTTPS de NEO")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--prepare", action="store_true")
    group.add_argument("--info", action="store_true")
    group.add_argument("--check", action="store_true")
    args = parser.parse_args()
    cfg = Settings()
    if args.prepare:
        provision(cfg)
    config = tls_config(cfg)
    if args.check:
        check_listeners(cfg)
        print("HUD verificado por HTTPS y HTTP.")
        return
    if args.info or args.prepare:
        ca = public_certificate(cfg)
        fingerprint = hashlib.sha256(ca).hexdigest().upper()
        leaf = x509.load_pem_x509_certificate((directory(cfg) / "hud.pem").read_bytes())
        print(f"HUD privado    {origin(cfg)}/")
        print(f"Válido hasta   {leaf.not_valid_after_utc:%Y-%m-%d} UTC")
        print(f"SHA-256        {fingerprint}")
        if args.info:
            print("En PowerShell, para verificar y abrir el certificado público sin instalarlo:")
            print(f"$f = Join-Path $env:TEMP 'NEO-HUD-{fingerprint[:12]}.cer'")
            print(
                f"Invoke-WebRequest -UseBasicParsing -Uri 'http://{address(cfg)}:8080/hud/neo.cer' "
                "-MaximumRedirection 0 -OutFile $f -ErrorAction Stop"
            )
            print(
                f"if ((Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash -eq '{fingerprint}') "
                "{ Invoke-Item -LiteralPath $f } else { throw 'El certificado no coincide' }"
            )
        return
    from neo_core.main import app

    asyncio.run(serve(app, config))


if __name__ == "__main__":
    main()

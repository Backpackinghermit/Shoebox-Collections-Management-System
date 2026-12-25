"""Network discovery, LAN URL builder, local SVG QR code, self-signed HTTPS certificate, and host validation."""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import os
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import qrcode
import qrcode.image.svg
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.services.setup_service import detect_lan_ips, get_setting

ALWAYS_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}


def certs_dir(config: AppConfig) -> Path:
    """Return managed directory for local TLS certificate and private key."""
    d = config.data_dir / "certs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cert_paths(config: AppConfig) -> tuple[Path, Path]:
    """Return (cert_pem_path, key_pem_path)."""
    d = certs_dir(config)
    return d / "cert.pem", d / "key.pem"


def inspect_self_signed_cert(config: AppConfig) -> dict[str, Any]:
    """Inspect existing self-signed TLS certificate if present on disk."""
    cert_path, key_path = cert_paths(config)
    if not cert_path.is_file() or not key_path.is_file():
        return {
            "exists": False,
            "cert_path": str(cert_path),
            "key_path": str(key_path),
            "fingerprint_sha256": None,
            "expires_label": None,
            "san_entries": [],
        }

    try:
        pem_bytes = cert_path.read_bytes()
        cert = x509.load_pem_x509_certificate(pem_bytes)
        fp_bytes = cert.fingerprint(hashes.SHA256())
        fp_colon = ":".join(f"{b:02X}" for b in fp_bytes[:16]) + "…"
        full_fp = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest().upper()
        formatted_fp = ":".join(full_fp[i : i + 2] for i in range(0, 32, 2))
        not_after = cert.not_valid_after_utc.strftime("%Y-%m-%d")

        san_list: list[str] = []
        try:
            ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            for name in ext.value:
                san_list.append(str(name.value))
        except x509.ExtensionNotFound:
            pass

        return {
            "exists": True,
            "cert_path": str(cert_path),
            "key_path": str(key_path),
            "fingerprint_sha256": formatted_fp or fp_colon,
            "expires_label": not_after,
            "san_entries": san_list,
        }
    except Exception:
        return {
            "exists": False,
            "cert_path": str(cert_path),
            "key_path": str(key_path),
            "fingerprint_sha256": None,
            "expires_label": None,
            "san_entries": [],
        }


def ensure_self_signed_cert(
    config: AppConfig,
    *,
    institution_name: str = "Collections Database",
    extra_hosts: list[str] | None = None,
    force_regenerate: bool = False,
) -> dict[str, Any]:
    """Generate an on-demand self-signed TLS certificate covering localhost, hostname, and LAN IPs."""
    cert_path, key_path = cert_paths(config)
    if not force_regenerate and cert_path.is_file() and key_path.is_file():
        existing = inspect_self_signed_cert(config)
        if existing["exists"]:
            return existing

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    hostname = socket.gethostname() or "collections-host"
    clean_org = (institution_name or "Collections Database").strip()[:64] or "Collections Database"

    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, clean_org),
            x509.NameAttribute(NameOID.COMMON_NAME, hostname[:64]),
        ]
    )

    dns_names: list[str] = ["localhost"]
    ip_addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [
        ipaddress.ip_address("127.0.0.1"),
    ]

    candidates = [hostname, f"{hostname}.local", *detect_lan_ips(), *(extra_hosts or [])]
    for item in candidates:
        token = (item or "").strip()
        if not token:
            continue
        try:
            ip_obj = ipaddress.ip_address(token)
            if ip_obj not in ip_addrs:
                ip_addrs.append(ip_obj)
        except ValueError:
            if token not in dns_names and re.fullmatch(r"[A-Za-z0-9._-]+", token):
                dns_names.append(token)

    san_items: list[x509.GeneralName] = [x509.DNSName(d) for d in dns_names] + [
        x509.IPAddress(ip) for ip in ip_addrs
    ]

    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(san_items), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(private_key, hashes.SHA256())
    )

    key_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_bytes = cert.public_bytes(serialization.Encoding.PEM)

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(key_path, flags, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key_bytes)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    cert_path.write_bytes(cert_bytes)

    return inspect_self_signed_cert(config)


def generate_url_qr_svg(url: str) -> str:
    """Render a compact, crisp inline SVG QR code locally with zero external calls."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=6,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    svg = img.to_string(encoding="unicode")
    # Replace physical mm width/height with responsive CSS-friendly dimensions
    svg = re.sub(r'\swidth="[^"]+"', ' width="164"', svg, count=1)
    svg = re.sub(r'\sheight="[^"]+"', ' height="164"', svg, count=1)
    return svg


def parse_allowed_hosts(raw: str | None) -> list[str]:
    """Parse a comma- or newline-separated allowed hosts/origins list into normalized hostnames/IPs."""
    if not raw:
        return []
    items: list[str] = []
    for part in re.split(r"[,\n;]+", raw):
        token = part.strip().lower()
        if not token:
            continue
        if "://" in token:
            parsed = urlparse(token)
            host = (parsed.hostname or "").lower()
        else:
            host = token.split(":")[0].strip("[]").lower()
        if host and host not in items:
            items.append(host)
    return items


def _extract_host_and_port(host_header: str | None) -> tuple[str, int | None]:
    """Extract (lowercase_hostname, port_or_None) from an HTTP Host header."""
    raw = (host_header or "").strip()
    if not raw:
        return "", None
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return raw.lower(), None
        host = raw[1:end].lower()
        rest = raw[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, None
    if ":" in raw:
        host_part, port_part = raw.rsplit(":", 1)
        if port_part.isdigit():
            return host_part.lower(), int(port_part)
    return raw.lower(), None


def parse_allowed_origin_ports(raw: str | None) -> set[tuple[str, int | None]]:
    """Parse explicit (hostname, port) entries from allowed_hosts for proxy/non-default port setups."""
    if not raw:
        return set()
    entries: set[tuple[str, int | None]] = set()
    for part in re.split(r"[,\n;]+", raw):
        token = part.strip().lower()
        if not token:
            continue
        if "://" in token:
            parsed = urlparse(token)
            host = (parsed.hostname or "").lower()
            try:
                port = parsed.port
            except ValueError:
                port = None
            if host:
                entries.add((host, port))
        else:
            host, port = _extract_host_and_port(token)
            if host and port is not None:
                entries.add((host, port))
    return entries


def extract_request_hostname(host_header: str | None) -> str:
    """Extract lowercase hostname/IP without port from an HTTP Host header."""
    host, _ = _extract_host_and_port(host_header)
    return host


def is_request_host_and_origin_allowed(
    *,
    method: str,
    host_header: str | None,
    origin_header: str | None,
    allowed_hosts_raw: str | None,
    referer_header: str | None = None,
    request_scheme: str = "http",
    enforce_host_allowlist: bool = True,
) -> tuple[bool, str]:
    """Validate incoming Host, Origin, and Referer headers against configured allowed_hosts and request port."""
    configured = set(parse_allowed_hosts(allowed_hosts_raw))
    explicit_host_ports = parse_allowed_origin_ports(allowed_hosts_raw)
    req_host, req_port = _extract_host_and_port(host_header)

    if enforce_host_allowlist and configured and req_host and req_host not in ALWAYS_ALLOWED_HOSTS and req_host not in configured:
        return False, f"Host '{req_host}' is not in the configured allowed hosts list."

    if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        source_header = (origin_header or "").strip()
        header_label = "Origin"
        if not source_header and referer_header and referer_header.strip():
            source_header = referer_header.strip()
            header_label = "Referer"

        if source_header:
            if source_header.lower() == "null":
                return False, "Origin 'null' is not permitted."
            parsed = urlparse(source_header)
            src_scheme = (parsed.scheme or "").lower()
            src_host = (parsed.hostname or "").lower()
            try:
                src_port = parsed.port
            except ValueError:
                return False, f"Malformed {header_label} header."
            if src_scheme not in ("http", "https") or not src_host:
                return False, f"Malformed {header_label} header."
            if (request_scheme or "").lower() == "https" and src_scheme != "https":
                return False, f"{header_label} scheme '{src_scheme}' is not permitted over HTTPS."

            permitted_hosts = ({req_host} if req_host else set()) | ALWAYS_ALLOWED_HOSTS | configured
            if src_host not in permitted_hosts:
                return False, f"{header_label} '{src_host}' is not permitted."

            norm_src_port = (
                None
                if (src_port in (None, 80) and src_scheme == "http")
                or (src_port in (None, 443) and src_scheme == "https")
                else src_port
            )
            norm_req_port = None if req_port in (None, 80, 443) else req_port
            if norm_src_port != norm_req_port and (src_host, src_port) not in explicit_host_ports:
                return False, f"{header_label} port '{src_port or 'default'}' does not match host port."

    return True, ""


def get_network_panel_context(db: Session, config: AppConfig) -> dict[str, Any]:
    """Assemble full network access & 'Connect other computers' panel state for Settings and Setup."""
    lan_ips = detect_lan_ips()
    hostname = socket.gethostname() or "localhost"

    lan_enabled = get_setting(db, "lan_enabled", "false").lower() == "true"
    https_enabled = get_setting(db, "https_enabled", "false").lower() == "true"
    bind_host = "0.0.0.0" if lan_enabled else "127.0.0.1"

    try:
        port = int(get_setting(db, "port", str(config.default_port)) or config.default_port)
    except ValueError:
        port = config.default_port

    preferred_ip = get_setting(db, "preferred_lan_ip", "").strip()
    if preferred_ip and preferred_ip in lan_ips:
        selected_ip = preferred_ip
    elif lan_ips:
        selected_ip = lan_ips[0]
    else:
        selected_ip = ""

    scheme = "https" if https_enabled else "http"
    local_url = f"{scheme}://127.0.0.1:{port}"
    primary_share_url = f"{scheme}://{selected_ip}:{port}" if selected_ip else local_url
    hostname_url = f"{scheme}://{hostname}:{port}"
    all_lan_urls = [f"{scheme}://{ip}:{port}" for ip in lan_ips]

    qr_target_url = primary_share_url if lan_enabled and selected_ip else local_url
    qr_svg = generate_url_qr_svg(qr_target_url)

    return {
        "lan_enabled": lan_enabled,
        "https_enabled": https_enabled,
        "bind_host": bind_host,
        "port": port,
        "hostname": hostname,
        "lan_ips": lan_ips,
        "selected_lan_ip": selected_ip,
        "preferred_lan_ip": preferred_ip,
        "allowed_hosts": get_setting(db, "allowed_hosts", ""),
        "scheme": scheme,
        "local_url": local_url,
        "primary_share_url": primary_share_url,
        "hostname_url": hostname_url,
        "all_lan_urls": all_lan_urls,
        "qr_target_url": qr_target_url,
        "qr_svg": qr_svg,
        "cert_info": inspect_self_signed_cert(config),
    }

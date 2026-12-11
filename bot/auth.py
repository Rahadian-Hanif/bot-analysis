import os
import re
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from psycopg.conninfo import make_conninfo


SESSION_TTL_SECONDS = 8 * 60 * 60
USERNAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")

# Cloudflare's published proxy ranges: www.cloudflare.com/ips-v4 and /ips-v6.
CLOUDFLARE_NETWORKS = tuple(map(ip_network, (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22", "2400:cb00::/32",
    "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32",
)))


def normalize_username(value: str) -> str:
    username = value.strip().lower()
    return username if USERNAME_PATTERN.fullmatch(username) else ""


def bool_setting(name: str, default: str) -> bool:
    value = os.getenv(name, default).strip().lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


@dataclass(frozen=True)
class AuthSettings:
    dsn: str = field(repr=False)
    admin_username: str
    admin_password: str = field(repr=False)
    cookie_secure: bool
    public_origin: str
    trust_proxy: bool

    @property
    def cookie_name(self) -> str:
        return "__Host-bot-analysis" if self.cookie_secure else "bot-analysis-session"

    @classmethod
    def from_env(cls) -> "AuthSettings":
        if os.getenv("DB_CONNECTION", "pgsql") != "pgsql":
            raise ValueError("DB_CONNECTION must be pgsql for dashboard authentication")
        db_password = os.getenv("DB_PASSWORD", "")
        if not db_password:
            raise ValueError("DB_PASSWORD is required for dashboard authentication")

        username = normalize_username(os.getenv("AUTH_ADMIN_USERNAME", "admin"))
        if not username:
            raise ValueError("AUTH_ADMIN_USERNAME must be a valid username")
        password = os.getenv("AUTH_ADMIN_PASSWORD", "")
        if password and not 15 <= len(password) <= 1024:
            raise ValueError("AUTH_ADMIN_PASSWORD must contain 15 to 1024 characters")

        secure = bool_setting("AUTH_COOKIE_SECURE", "true")
        trust_proxy = bool_setting("AUTH_TRUST_PROXY", "false")
        origin = os.getenv("AUTH_PUBLIC_ORIGIN", "").strip().rstrip("/").lower()
        parsed = urlsplit(origin)
        if origin and (
            parsed.scheme not in ({"https"} if secure else {"http", "https"})
            or not parsed.hostname or parsed.username is not None or parsed.path
            or parsed.query or parsed.fragment
        ):
            raise ValueError("AUTH_PUBLIC_ORIGIN must be the dashboard scheme and hostname")
        if trust_proxy and (not origin.startswith("https://") or not secure):
            raise ValueError("AUTH_TRUST_PROXY requires HTTPS AUTH_PUBLIC_ORIGIN and secure cookies")
        if trust_proxy:
            bind = parse_ip(os.getenv("APP_BIND", "127.0.0.1"))
            if bind is None or not bind.is_loopback:
                raise ValueError("AUTH_TRUST_PROXY requires APP_BIND on loopback")

        dsn = make_conninfo(
            host=os.getenv("DB_HOST", "localhost"),
            port=os.getenv("DB_PORT", "5432"),
            dbname=os.getenv("DB_DATABASE", "ppid"),
            user=os.getenv("DB_USERNAME", "postgres"),
            password=db_password,
            connect_timeout=5,
            application_name="bot-analysis-auth",
        )
        return cls(dsn, username, password, secure, origin, trust_proxy)


def validate_origin(request: Request, settings: AuthSettings) -> None:
    origin = request.headers.get("origin")
    if origin is None:
        return
    scheme = "https" if settings.cookie_secure else "http"
    expected = settings.public_origin or f"{scheme}://{request.headers.get('host', '')}"
    if origin.lower() != expected.lower():
        raise HTTPException(403, "Asal permintaan tidak diizinkan.")


def parse_ip(value: str) -> IPv4Address | IPv6Address | None:
    try:
        ip = ip_address(value)
    except ValueError:
        return None
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def client_key(request: Request, trust_proxy: bool) -> str:
    # Only enable for a loopback Compose gateway whose public reverse proxy overwrites X-Real-IP.
    if trust_proxy:
        peer = parse_ip(request.headers.get("x-real-ip", ""))
        if peer is not None:
            if any(peer in network for network in CLOUDFLARE_NETWORKS):
                visitor = parse_ip(request.headers.get("cf-connecting-ip", ""))
                if visitor is not None:
                    return str(visitor)
            return str(peer)
    return request.client.host if request.client else "unknown"

"""Security audit log.

Events hold only a fixed event name and non-secret identifiers (usernames, workspace/document ids,
an opaque target). Never pass passwords, tokens, cookies, titles, paths of private text or document
content here. Retention pruning is the only deletion path.
"""

import ipaddress
import socket
import threading
import time
from collections.abc import Callable

from sqlalchemy import delete
from teacher_common.config import get_settings
from teacher_common.models import AuditEvent

PRUNE_INTERVAL_SECONDS = 24 * 3600
_last_prune = 0.0
_prune_lock = threading.Lock()


def record(db, event: str, actor: str | None = None, target: str | None = None, ip: str | None = None) -> None:
    db.add(AuditEvent(timestamp=int(time.time()), event=event[:64], actor=actor[:64] if actor else None,
                      target=str(target)[:256] if target is not None else None, source_ip=ip))
    _maybe_prune(db)


def prune(db) -> None:
    days = get_settings().audit_retention_days
    if days:
        db.execute(delete(AuditEvent).where(AuditEvent.timestamp < int(time.time()) - days * 86400))


def _maybe_prune(db) -> None:
    """Prune at most once a day while the API runs, so a long-running service still honours retention."""
    global _last_prune
    now = time.monotonic()
    with _prune_lock:
        if _last_prune and now - _last_prune < PRUNE_INTERVAL_SECONDS:
            return
        _last_prune = now
    prune(db)


_windows: dict[str, float] = {}


def first_in_window(key: str, seconds: int = 60) -> bool:
    """True once per key per window: rate-limits audit writes that unauthenticated clients can trigger."""
    now = time.monotonic()
    with _prune_lock:
        if len(_windows) > 10_000:
            _windows.clear()
        last = _windows.get(key)
        if last is not None and now - last < seconds:
            return False
        _windows[key] = now
        return True


class TrustedProxies:
    """Peers whose ``X-Forwarded-For`` is believed: host names (resolved on use), addresses or networks.

    Only the compose proxy is listed (``TEACHER_TRUSTED_PROXIES=proxy``): any other peer on the private network,
    such as the ingestion or voice service, is taken at its own address whatever header it sends.
    """

    def __init__(self, spec: str, resolve: Callable[[str], set[str]] | None = None, retry: float = 5.0) -> None:
        self.networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        self.hosts: list[str] = []
        for item in (part.strip() for part in spec.replace(";", ",").split(",")):
            if not item:
                continue
            try:
                self.networks.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                self.hosts.append(item)
        self._resolve = resolve or _resolve
        self._retry = retry
        self._resolved: set[str] = set()
        self._resolved_at = float("-inf")
        self._lock = threading.Lock()

    def _lookup(self) -> set[str]:
        addresses: set[str] = set()
        for host in self.hosts:
            addresses |= self._resolve(host)
        with self._lock:
            self._resolved, self._resolved_at = addresses, time.monotonic()
        return addresses

    def __contains__(self, address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if any(ip in network for network in self.networks):
            return True
        if not self.hosts:
            return False
        with self._lock:
            known = address in self._resolved
            stale = time.monotonic() - self._resolved_at >= self._retry
        # A name is trusted only for the address it has now: when the proxy is recreated, Docker may give its old
        # address to another service, so a match is always looked up again. The last answer only spares a lookup
        # for peers that were not the proxy a moment ago (at most one every few seconds, so a restarted proxy's
        # new address is found).
        if known or stale:
            return address in self._lookup()
        return False


def _resolve(host: str) -> set[str]:
    try:
        return {str(info[4][0]) for info in socket.getaddrinfo(host, None)}
    except OSError:  # not running (no proxy overlay): nobody is trusted
        return set()


trusted_proxies = TrustedProxies(get_settings().teacher_trusted_proxies)


def client_ip(request) -> str | None:
    """The client's address: the directly connected peer, or, when that peer is a trusted proxy, the address it
    forwarded. The proxy sends exactly one (it replaces what a client sent); the last entry is the one it set."""
    peer = request.client.host if request.client else None
    if peer and peer in trusted_proxies:
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return peer[:64] if peer else None

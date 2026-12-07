"""Container privileges and client-address trust in the compose files (docs/security.md, "Containers")."""

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "compose"
# Capabilities a service may keep: writing data folders that may belong to another host account, and the
# proxy's low ports. Anything else (NET_RAW, SETUID, SYS_*, ...) stays dropped.
ALLOWED_CAPS = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "NET_BIND_SERVICE"}


def _defined_services():
    """Every service a compose file defines (it has an image or a build context), not overlays that extend one."""
    for path in sorted(COMPOSE.glob("docker-compose*.yml")):
        for name, service in ((yaml.safe_load(path.read_text()) or {}).get("services") or {}).items():
            if "image" in service or "context" in (service.get("build") or {}):
                yield path.name, name, service


def test_every_service_drops_capabilities_and_privilege_gain():
    seen = set()
    for file, name, service in _defined_services():
        seen.add(name)
        assert "no-new-privileges:true" in service.get("security_opt", []), f"{file}: {name}"
        assert service.get("cap_drop") == ["ALL"], f"{file}: {name}"
        assert set(service.get("cap_add", [])) <= ALLOWED_CAPS, f"{file}: {name}"
        assert not service.get("privileged"), f"{file}: {name}"
    assert {"api", "ingestion", "qdrant", "ollama", "proxy", "voice", "ollama-second", "egress_probe"} <= seen
    proxy = next(service for _, name, service in _defined_services() if name == "proxy")
    assert "NET_BIND_SERVICE" in proxy["cap_add"]


def test_api_believes_forwarded_addresses_from_the_proxy_only():
    """The API trusts X-Forwarded-For from the compose proxy alone (not every peer on the private network), and the
    proxy sends one address it worked out itself, trusting only upstreams that are configured for it."""
    base = yaml.safe_load((COMPOSE / "docker-compose.yml").read_text())["services"]["api"]
    assert base["environment"]["TEACHER_TRUSTED_PROXIES"] == "proxy"
    assert "FORWARDED_ALLOW_IPS" not in base["environment"], "uvicorn must not trust every peer"
    assert base["networks"] == ["private"] and "ports" not in base
    proxy = yaml.safe_load((COMPOSE / "docker-compose.proxy.yml").read_text())["services"]["proxy"]
    assert proxy["environment"]["TEACHER_PROXY_TRUSTED_UPSTREAMS"] == "${TEACHER_PROXY_TRUSTED_UPSTREAMS:-127.0.0.1/32}"
    caddyfile = (COMPOSE / "proxy" / "Caddyfile").read_text()
    assert "trusted_proxies static {$TEACHER_PROXY_TRUSTED_UPSTREAMS:127.0.0.1/32}" in caddyfile
    assert "trusted_proxies_strict" in caddyfile
    assert "header_up X-Forwarded-For {client_ip}" in caddyfile

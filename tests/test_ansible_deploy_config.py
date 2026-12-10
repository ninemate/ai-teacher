"""Deploy configuration: the env template matches .env.example, safe proxy bind, ignored prod values, backup timer."""

import re
import subprocess
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]
ANSIBLE = ROOT / "ansible"
ROLE = ANSIBLE / "playbooks/roles/teacher_stack"
GROUP_VARS = ANSIBLE / "inventory/group_vars"

# Set by tasks (read from the host or generated), not by group_vars.
FACT_VARS = {
    "teacher_ingest_token_effective": "token",
    "teacher_proxy_trusted_upstreams_effective": "127.0.0.1/32",
    "teacher_backup_dir_effective": "/srv/teacher-agent/backups",
}


def _vars(*names: str) -> dict:
    merged: dict = {}
    for name in ("all", *names):
        merged.update(yaml.safe_load((GROUP_VARS / f"{name}.yml").read_text()) or {})
    return merged


def _env(text: str) -> dict[str, str]:
    return dict(re.findall(r"(?m)^([A-Z][A-Z0-9_]*)=(.*)$", text))


def _jinja() -> jinja2.Environment:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(ROLE / "templates"), undefined=jinja2.StrictUndefined)
    env.filters["lower"] = lambda value: str(value).lower()
    return env


def _render_env(variables: dict) -> dict[str, str]:
    context = {**variables, **FACT_VARS}
    return _env(_jinja().get_template(".env.j2").render(**context))


def test_env_template_carries_every_key_of_env_example():
    rendered = _render_env(_vars())
    example = _env((ROOT / ".env.example").read_text())
    assert not set(example) - set(rendered), sorted(set(example) - set(rendered))
    for key in ("TEACHER_HSTS", "TEACHER_TLS_DIR", "TEACHER_BACKUP_DIR", "BACKUP_KEEP_LAST"):
        assert key in rendered


def test_env_template_defaults_match_env_example():
    rendered = _render_env(_vars())
    example = _env((ROOT / ".env.example").read_text())
    # Values the deploy deliberately sets differently from a local checkout.
    deploy_specific = {
        "TEACHER_AUTH_USERS", "TEACHER_INGEST_TOKEN", "TEACHER_GPU_ENABLED", "TEACHER_COOKIE_SECURE",
        "EMBEDDING_DEVICE", "COMPOSE_PROJECT_NAME",
    }
    for key, value in example.items():
        if key in deploy_specific:
            continue
        assert rendered[key].strip("'") == value.strip("'"), key


def test_proxy_binds_loopback_by_default():
    # Safe defaults only. A host's own override (selfhosted.yml, a local prod.yml, a vars file) is the operator's choice.
    assert _vars()["teacher_proxy_bind"] == "127.0.0.1"
    for name in ("dev", "prod.example"):
        assert "teacher_proxy_bind" not in (yaml.safe_load((GROUP_VARS / f"{name}.yml").read_text()) or {})


def test_real_prod_values_are_ignored_and_the_example_is_tracked():
    assert (GROUP_VARS / "prod.example.yml").is_file()
    tracked = subprocess.run(
        ["git", "ls-files", "ansible"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    assert "ansible/inventory/group_vars/prod.yml" not in tracked
    assert "ansible/inventory/prod.ini" not in tracked
    for path in ("ansible/inventory/group_vars/prod.yml", "ansible/inventory/prod.ini"):
        ignored = subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT)
        assert ignored.returncode == 0, path
    # The example keeps its placeholders.
    example = yaml.safe_load((GROUP_VARS / "prod.example.yml").read_text())
    assert example["share_server"] == "nas.example.lan"
    assert example["teacher_share_credentials_password"] == "change-me-with-vault"


def test_compose_forwards_every_env_example_setting_the_api_reads():
    api = yaml.safe_load((ROOT / "compose/docker-compose.yml").read_text())["services"]["api"]["environment"]
    for key in ("MEDIA_VISION_MODEL", "MEDIA_OCR_TIMEOUT_SECONDS", "MEDIA_MAX_ITEMS_PER_USER"):
        assert key in api


def test_backup_timer_units_render_from_variables():
    variables = {**_vars(), **FACT_VARS, "teacher_backup_oncalendar": "Sun *-*-* 01:00:00"}
    env = _jinja()
    timer = env.get_template("teacher-agent-backup.timer.j2").render(**variables)
    service = env.get_template("teacher-agent-backup.service.j2").render(**variables)
    assert "OnCalendar=Sun *-*-* 01:00:00" in timer
    assert "Persistent=true" in timer
    assert "backup_restore.py backup" in service
    assert "WorkingDirectory=/opt/teacher-agent" in service
    assert _vars()["teacher_backup_timer_enabled"] is True
    assert _vars("dev")["teacher_backup_timer_enabled"] is False
    assert _vars()["teacher_backup_keep_last"] >= 1

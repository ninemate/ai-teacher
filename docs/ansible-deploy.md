# Ansible Deploy

The deployment path assumes this repository is the source of truth and copies the stack onto a dedicated host or VM under `/opt/teacher-agent`. For the order of everything around it (driver, secrets, share, certificate, models, first sign-in), see [first-install.md](first-install.md). The roles use `apt`, so the target is a Debian or Ubuntu host.

## Ansible Collection Requirement

Install the required collection before running playbooks:

```bash
ansible-galaxy collection install -r ansible/requirements.yml
```

## Playbooks

- `deploy.yml`: full deploy
- `stop.yml`: stop the stack
- `restart.yml`: restart running containers
- `healthcheck.yml`: wait for container health, then run the egress audit (containers on the internal network only, no ports, live probe; see docs/security.md)
- `mount-share.yml`: mount the library share only
- `reindex.yml`: trigger manual reindex

## Default Directories

- Stack files: `/opt/teacher-agent`
- Runtime data: `/srv/teacher-agent`
- Network share mount: `/mnt/library`

## Example

```bash
ansible-playbook -i ansible/inventory/dev.ini ansible/playbooks/deploy.yml
# a real host: your own inventory, and secrets in an encrypted vars file outside the repository
ansible-playbook -i ansible/inventory/prod.ini ansible/playbooks/deploy.yml \
  -e @~/teacher-vars.yml --ask-vault-pass --ask-become-pass
```

`make deploy-prod` runs against `prod.example.ini`, which is a template with a placeholder host: it cannot deploy anything until you copy it to `prod.ini` and use the command above.

The deploy rewrites `/opt/teacher-agent/.env` from its template each time. Change settings through the Ansible variables, never by editing that file on the host. Settings the template does not carry (for example `TEACHER_HSTS`, `TEACHER_TLS_DIR`, `TEACHER_BACKUP_DIR`) keep their compose defaults.

## Inventory Strategy

- `dev.ini` is local-machine friendly
- `selfhosted.ini` targets the self-hosted GitHub Actions runner host (Ansible runs on the same host it deploys to); the CI deploy job uses this
- `prod.example.ini` is a template only; copy it to `prod.ini` (git-ignored) for a real host
- real production inventory and vault files stay out of git. Note that `ansible/inventory/group_vars/prod.yml` is tracked and holds placeholders, so pass real values (and every secret) with `-e @file` from outside the repository instead of editing it

Group variables live in `ansible/inventory/group_vars/` (next to the inventories). Each inventory adds its hosts to the `teacher` group and then maps a matching child group (`dev`, `selfhosted`, `prod`) so the corresponding `group_vars/<group>.yml` is loaded. Roles live in `ansible/playbooks/roles/` so role resolution works regardless of the working directory.

## Secrets

Use Ansible Vault or external secret injection for:

- network share credentials
- app login users: `teacher_auth_users`, `username:argon2-hash` entries separated by `;` (see `docs/security.md`)
- reverse proxy credentials

The CI deploy job is started by hand only; what it needs is in [first-install.md](first-install.md#14-turning-on-the-ci-deploy-job). It reads `teacher_auth_users` from the GitHub secret `TEACHER_AUTH_USERS`. Until that secret is set the app starts but nobody can log in.

`teacher_ingest_token` can stay empty: the deploy keeps the token already in the host's `.env`, or generates one on the first deploy. `reindex.yml` reads it from there.

## GPU Path

If `teacher_gpu_enabled=true`, the deploy role adds the NVIDIA Compose overlay and, with `teacher_gpu_vendor: nvidia`, installs the NVIDIA Container Toolkit and configures Docker for it. The host's NVIDIA driver is not installed by the playbooks. Which card each service uses is set with `teacher_ollama_gpu_device_id`, `teacher_api_gpu_device_id`, `teacher_ingestion_gpu_device_id` and `teacher_voice_gpu_device_id` (see [model-selection.md](model-selection.md#per-service-gpu-placement)); the voice overlay for the GPU needs `teacher_voice_gpu_enabled`, and the second Ollama instance is added through `teacher_compose_overlays`.

## Network

The deployment always includes the compose proxy (`docker-compose.proxy.yml`): the private services sit on an internal network, publish no host ports, and the proxy is the only entry point (`TEACHER_PROXY_HOST`/`TEACHER_PROXY_BIND`/`TEACHER_HTTPS_PORT` set from `group_vars`; see docs/security.md). `teacher_enable_reverse_proxy=true` additionally installs a host-level Caddy in front of the stack proxy (real certificates etc.); it forwards to `https://127.0.0.1:{{ teacher_https_port }}` and skips the stack's internal CA. Set `teacher_proxy_host` to the same name as `teacher_caddy_domain` (the compose proxy only answers for that name; the role checks it), and the deploy sets `TEACHER_PROXY_TRUSTED_UPSTREAMS` so clients keep their own addresses for login limits and the audit log (docs/security.md, Client Addresses).

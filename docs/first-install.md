# First install: from a bare host to a working app

This is the order to do things in, once, on a new host. Each step says what to run, what success looks like and what to do when it fails, and links to the page that holds the details instead of repeating it. For the local development stack on a laptop use [local-dev.md](local-dev.md) instead.

```mermaid
flowchart TD
  S1[1 Prepare the host] --> S2[2 Inventory and variables]
  S2 --> S3[3 Secrets: first admin, share, vault]
  S3 --> S4[4 TLS certificate]
  S4 --> S5[5 Mount the NAS share]
  S5 --> S6[6 Watched folders and schedule]
  S6 --> S7[7 First deploy]
  S7 --> S8[8 Pull the models: temporary edge network]
  S8 --> S9[9 Healthcheck and egress audit]
  S9 --> S10[10 First sign-in]
  S10 --> S11[11 First indexing run]
  S11 --> S12[12 Backup and restore test]
  S12 --> S13[13 Acceptance on the target hardware]
  S13 -.-> S14[14 Optional: CI deploy job]
```

Models come after the first deploy, not before it: pulling a model needs the running `ollama` container. The stack starts and passes its health checks without a model; chat answers only once step 8 is done.

## Before you start

You need:

- A Debian or Ubuntu host (the Ansible roles use `apt`) with one or more NVIDIA GPUs, root access (`sudo`), and enough disk for the data directory (`/srv/teacher-agent` by default: model cache, vectors, SQLite, OCR cache, backups). Size it for the library, see [operations.md](operations.md#disk-management).
- Internet access for the host from step 1 to step 8: apt packages (steps 1, 5 and 7), pip (step 3), container images, the embedding model baked into the images at build time, and the chat model. After step 8 the WAN can be cut (acceptance item a4).
- A NAS share with a read-only account, and the folders you want indexed (see [network-share.md](network-share.md)).
- A way for phones to reach the host privately: a VPN such as WireGuard or Tailscale (see [mobile-access.md](mobile-access.md)). The repository does not install a VPN; `teacher_enable_wireguard` is only a flag.
- The name or address clients will type, for example `192.0.2.10` or `teacher.example.internal`. The certificate is issued for exactly that string.

Conventions below. Run everything on the new host itself, in a checkout of this repository (the Ansible inventory uses a local connection, and the `stack` helper and the Docker commands act on the machine they run on). Install `git` first, then define two helpers once per shell:

```bash
sudo apt install -y git
git clone <repository url> ~/ai-teacher && cd ~/ai-teacher

# Run an Ansible playbook with your inventory and your vars file (step 2 and 3).
play() { ansible-playbook -i ansible/inventory/prod.ini -e @"$HOME/teacher-vars.yml" \
           --ask-vault-pass --ask-become-pass "ansible/playbooks/$1.yml"; }

# Run a Makefile target against the deployed stack in /opt/teacher-agent. The deploy copies
# compose/, config/, services/, scripts/ and writes .env there, but not the Makefile.
stack() { sudo make -C /opt/teacher-agent -f "$HOME/ai-teacher/Makefile" "$@"; }
```

Do not edit `/opt/teacher-agent/.env` by hand: every deploy rewrites it from the Ansible variables. Change a variable and deploy again.

## 1. Prepare the host

Run:

```bash
nvidia-smi                                   # the driver is yours to install; the playbooks do not
sudo apt install -y git make python3 python3-venv ansible
ansible --version
python3 --version                            # 3.11 or newer at /usr/bin/python3: the scheduled backup needs it
ansible-galaxy collection install -r ansible/requirements.yml
df -h /srv /opt                              # room for the data directory
```

The deploy installs a nightly backup timer that runs `/usr/bin/python3`, and it checks for 3.11 or newer before installing it. On a host that cannot meet that, set `teacher_backup_timer_enabled: false` in your vars file (step 2) and schedule backups another way ([operations.md](operations.md#scheduled-backups)).

Docker, the Compose plugin and the NVIDIA Container Toolkit are installed by the first deploy (roles `docker` and `nvidia_container_toolkit_optional`). If you install them yourself first, use the same packages the roles expect (`docker-ce` from Docker's apt repository, `nvidia-container-toolkit`), so the roles find them already in place instead of conflicting with another packaging. Details of the GPU side: [model-selection.md](model-selection.md#nvidia-notes).

Note the GPU index of each card in the `nvidia-smi` listing. Those numbers are what step 2 uses to place services on cards.

Success: `nvidia-smi` lists every card, `ansible --version` prints a version, the collection installs without error.

If it fails:

- `nvidia-smi` says no driver or fails: install the vendor driver for your distribution, reboot, repeat. Nothing later works without it.
- `ansible` is too old for the collection or modules: install a newer `ansible-core` with `pipx install ansible-core` and repeat the collection install.
- Little disk: set `teacher_data_dir` (step 2) to a bigger volume.

## 2. Inventory and variables

The real inventory and the secrets never go into git. Copy the template inventory to the git-ignored `prod.ini` and edit the host line:

```bash
cp ansible/inventory/prod.example.ini ansible/inventory/prod.ini
```

```ini
[teacher]
teacher-host ansible_connection=local                 ; this runbook runs on the host itself

[prod:children]
teacher
```

The `prod` group loads `ansible/inventory/group_vars/prod.yml` on top of `all.yml` when that file exists. The repository tracks only the placeholder template `prod.example.yml`; copy it if you want host settings kept next to the inventory (the real `prod.yml` is git-ignored, so it cannot be committed by accident):

```bash
cp ansible/inventory/group_vars/prod.example.yml ansible/inventory/group_vars/prod.yml
```

Secrets and the values you change most go in one vars file outside the repository, passed with `-e @file` (the `play` helper does):

```yaml
# ~/teacher-vars.yml  (encrypted in step 3)
teacher_proxy_host: 192.0.2.10        # what clients type; see step 4
teacher_proxy_bind: 192.0.2.10        # the VPN or LAN interface address, not 0.0.0.0, unless a firewall limits it
teacher_gpu_enabled: true
teacher_ollama_gpu_device_id: "0"     # chat model
teacher_api_gpu_device_id: "1"        # embeddings (api and ingestion: same card)
teacher_ingestion_gpu_device_id: "1"
teacher_embedding_device: cuda        # cpu is the default; cuda uses the card above
teacher_llm_model: qwen2.5:7b-instruct-q4_K_M   # first candidate; step 8 and model-selection.md
teacher_enable_voice: false           # true adds the voice overlay (docs/voice-hungarian.md)
# teacher_data_dir: /srv/teacher-agent
```

Every inventory inherits `teacher_proxy_bind: 127.0.0.1` from `all.yml`, which phones cannot reach, so set it as above ([security.md](security.md#exposure-rules) asks for the VPN interface, not every interface). A VPN interface that is not up at boot makes the proxy container fail to start; bring the VPN up first, or bind `0.0.0.0` behind a host firewall that only lets the VPN reach the HTTPS port). GPU placement across several cards, a second Ollama instance and Whisper on the GPU are explained in [model-selection.md](model-selection.md#per-service-gpu-placement); the variable list is in `ansible/inventory/group_vars/all.yml`.

Run:

```bash
ansible-inventory -i ansible/inventory/prod.ini --graph
ansible -i ansible/inventory/prod.ini teacher -m ping
ansible-playbook -i ansible/inventory/prod.ini ansible/playbooks/deploy.yml -e @$HOME/teacher-vars.yml --syntax-check
```

Success: the graph shows your host under `teacher` and `prod`, `ping` answers `pong`, the syntax check prints the playbook name.

If it fails: a missing variable is a typo in the vars file; a YAML error points at the line. See [ansible-deploy.md](ansible-deploy.md) for what each variable does.

## 3. Secrets and the first admin

Users are not created in the app: they come from configuration. The first admin is one account in `teacher_auth_users` whose name is also in `teacher_auth_admins`. See [security.md](security.md#app-login).

Make the password hash on the machine where you keep the vars file (the app image does not exist yet, so use the local route):

```bash
python3 -m venv ~/hash-venv && ~/hash-venv/bin/pip install argon2-cffi
~/hash-venv/bin/python -c "import getpass; from argon2 import PasswordHasher; print(PasswordHasher().hash(getpass.getpass()))"
```

Add to `~/teacher-vars.yml`, in single quotes because the hash contains `$` (several users: separate entries with `;`):

```yaml
teacher_auth_users: 'alice:$argon2id$v=19$m=65536,t=3,p=4$...'
teacher_auth_admins: alice
# NAS read-only account (step 5)
share_server: nas.example.lan
share_path: /library
teacher_share_credentials_username: library-reader
teacher_share_credentials_password: "..."
```

Then encrypt the file and keep the vault password somewhere safe (not on the same disk as the file):

```bash
ansible-vault encrypt ~/teacher-vars.yml
chmod 600 ~/teacher-vars.yml
```

The ingestion token needs nothing from you: the first deploy generates it into `.env` and keeps it afterwards. Do not set `teacher_auth_disabled`. Do not commit `.env`, the vars file or the vault password.

Success: `ansible-vault view ~/teacher-vars.yml` asks for the password and shows the values.

If it fails:

- The API refuses to start with "malformed entry" in its log: a plaintext password or a missing quote in `teacher_auth_users`; the value must be `name:hash`.
- `TEACHER_AUTH_USERS` empty after the deploy: the app starts closed and nobody can log in. Fix the variable and deploy again.
- An admin name that is not in `teacher_auth_users` stops the API from starting.

## 4. TLS certificate

Decide now; the choice changes what you do before the first deploy. Details and phone steps: [https.md](https.md).

**Default, internal CA (`teacher_tls: internal`).** Nothing to prepare. After the first deploy Caddy creates its own root, and every device that opens the app must trust that root once (step 10). Fine for a VPN-only setup with a few devices.

**Real certificate** (a name your devices already trust, a Tailscale certificate, an internal CA). Put the files on the host before the first deploy, because the proxy container fails to start with a certificate path that does not exist:

```bash
sudo install -d -m 0750 /opt/teacher-agent/certs
sudo install -m 0644 fullchain.pem /opt/teacher-agent/certs/fullchain.pem
sudo install -m 0600 privkey.pem  /opt/teacher-agent/certs/privkey.pem
```

and in the vars file:

```yaml
teacher_proxy_host: teacher.example.internal    # a name in the certificate
teacher_tls: "/certs/fullchain.pem /certs/privkey.pem"
```

The deploy does not touch `certs/`. HSTS stays off (`teacher_hsts: max-age=0`, the default) until real certificates work; then add `teacher_hsts: max-age=31536000` to the vars file. If the certificates are not in `/opt/teacher-agent/certs`, set `teacher_tls_dir` to their folder. Renewal is yours: replace the files and run `docker compose --env-file .env -f compose/docker-compose.yml -f compose/docker-compose.proxy.yml restart proxy` in `/opt/teacher-agent`.

Success (checked in step 7 and 10): the proxy container is healthy and the browser shows a clean padlock.

If it fails: `sudo docker logs teacher-agent-proxy-1` names the certificate problem (missing file, key does not match, name not in the certificate). A name mismatch on a phone means `teacher_proxy_host` differs from what you typed.

## 5. Mount the NAS share

The `network_share` role writes an `/etc/fstab` entry (read-only, `x-systemd.automount`, `soft`, `nofail`) and the credentials file; the deploy runs it too, but run it alone first so a mount problem does not hide inside a long deploy. All options: [network-share.md](network-share.md).

Run:

```bash
play mount-share
sudo ls /mnt/library | head          # the first access triggers the automount
findmnt /mnt/library
sudo scripts/check-library.sh /mnt/library
```

Create a marker file once, from the NAS side (the mount is read-only), for example an empty `.teacher-library` in the share root, and set `teacher_library_sentinel: .teacher-library` in the vars file. With it, a run that finds the share unmounted is skipped instead of looking like a deleted library.

Success: `findmnt` shows a `cifs` (or `nfs`) mount on `/mnt/library`, `ls` shows your folders, and `check-library.sh` ends with `Library check passed.` (it warns that there is no ingestion config yet; step 6 adds it).

If it fails:

- `mount error` or an empty/hanging `ls`: `sudo journalctl -u mnt-library.automount -u mnt-library.mount -n 50`. Wrong credentials, wrong `share_path`, NAS name not resolving, or the SMB dialect: set `teacher_share_smb_version: "2.1"` only for an old server.
- The share needs a domain: `teacher_share_credentials_domain`.
- `/mnt/library` is a plain empty folder: the automount unit is not active; `sudo systemctl daemon-reload && sudo systemctl start mnt-library.automount`.
- On an NFS export, set `share_type: nfs` and `mount_options`, see the example in network-share.md.

## 6. Watched folders and the schedule

Only the folders you list are indexed; with none, nothing is indexed. Put the content of `config/ingestion/ingestion.yml` into the vars file as `teacher_ingest_config` (same structure as [`config/ingestion/ingestion.example.yml`](../config/ingestion/ingestion.example.yml)). Paths are relative to the share. Use the first admin's private workspace, `user:<username>`, so that account sees the documents:

```yaml
teacher_ingest_config:
  schedule: {enabled: true, cron: "30 2 * * *", timezone: Europe/Budapest}
  watch:
    exclude: ["#recycle", "@eaDir"]
    folders:
      - {path: Books/Physics, workspace: "user:alice"}
      - {path: Scans/Lecture notes, workspace: "user:alice"}
```

A folder without `workspace` goes to the restricted `legacy` workspace (see [security.md](security.md#roles-and-workspace-isolation)). The schedule only fills the index at night; the first run is started by hand in step 11, and scheduled ticks are skipped while a run is going. More on the file, OCR time limits and the removal guard: [operations.md](operations.md#watched-folders-and-schedule), [document-ingestion.md](document-ingestion.md).

Success (after step 7): `/opt/teacher-agent/config/ingestion/ingestion.yml` holds your folders, and `stack check-library` ends with `Library check passed.` and an `ok  watched folder ...` line per folder.

If it fails: `watched folder X missing` is a path typo or a case difference; the names must match the share exactly. With no `ingestion.yml` on the host the deploy prints a warning and nothing is indexed.

## 7. First deploy

Run:

```bash
play deploy
sudo make nvidia-check
```

The deploy installs Docker and the NVIDIA toolkit, mounts the share, copies the stack to `/opt/teacher-agent`, writes `.env`, builds the images (the embedding model and, with voice, the speech models are downloaded here) and starts the stack. The first build takes a long time; a re-run is safe.

Success: the play recap shows `failed=0`, and:

```bash
sudo docker ps --format 'table {{.Names}}\t{{.Status}}'
```

lists `teacher-agent-qdrant-1`, `-ollama-1`, `-api-1`, `-ingestion-1` and `-proxy-1` (plus `-voice-1` if enabled) as `healthy` or `Up`. `make nvidia-check` prints the GPU table from inside a container.

If it fails:

- `apt` or repository errors: not a Debian or Ubuntu host, or no internet.
- `nvidia-check` fails after the deploy: the Docker runtime was not configured or the driver is missing; `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker`.
- A container restarts in a loop: `sudo docker logs teacher-agent-<service>-1`. The api logs a warning that the chat model is missing; that is expected until step 8.
- `bind source path ... does not exist` on the library: the share mount point is missing; repeat step 5.
- Proxy unhealthy: certificate files missing (step 4).

## 8. Pull the models (the temporary edge-network step)

The private services have no route to the internet, so models are an explicit step: `scripts/model-update.sh` makes a backup, connects the running `ollama` container to the edge network, pulls, disconnects it again, and also stocks the `busybox:1.36` image the egress probe needs. This is the only moment the container can reach the internet. Background: [security.md](security.md#model-updating-is-offline-work). Which model to pick, and how to compare candidates on Hungarian material with `make eval-models`: [model-selection.md](model-selection.md#choosing-the-chat-model-candidates-and-evaluation).

Run:

```bash
stack model-update                                       # pulls teacher_llm_model
# several models: sudo bash /opt/teacher-agent/scripts/model-update.sh <tag> <tag>
sudo docker exec teacher-agent-ollama-1 ollama list
```

Success: the output ends with `Update finished; the container is disconnected again.` and `ollama list` shows the model. To change the chat model later, change `teacher_llm_model`, deploy, and run this step again.

If it fails:

- The pull stalls or errors: the host has no internet, or DNS fails; the run disconnects the container anyway.
- `FAIL: ... is still attached to the routable edge network`: run the `docker network disconnect` command the script prints, then step 9. Do not continue until the egress check passes.
- The pre-update backup fails: read its message; the api must be up so the database exists.

## 9. Healthcheck and egress audit

Run:

```bash
play healthcheck
stack test-egress
```

`healthcheck.yml` waits for the private service containers (qdrant, ollama, api, ingestion, and voice if enabled) to be healthy; it does not look at the proxy, so check that in step 7's `docker ps` and step 10, audits the deployment's real compose file list, checks that the private network is internal and each private container is on it only, with no published ports, and runs a probe from inside the private network that must fail to reach public addresses. `test-egress` runs the same three layers with the standard file set. See [security.md](security.md#network-egress).

Success: the health summary shows every service `healthy`, the audit prints no `FAIL`, the probe prints `ok: ... blocked` lines, and `test-egress` ends with `PASS: private services have no egress to the internet`.

If it fails:

- `the probe image busybox:1.36 is not on this host`: step 8 did not finish; `sudo docker pull busybox:1.36`.
- A `FAIL: ... is reachable from the private network` or a container with a port or an extra network: stop, do not put users on it. Look for an added overlay, `docker network connect`, or host routing, fix, and repeat. Acceptance row h3 depends on this.
- `unhealthy` services: `sudo docker logs`; qdrant and ollama go first, the api waits for both.

## 10. First sign-in as the first admin

Trust the certificate if you use the internal CA, then open the app. Phone steps for iOS and Android: [https.md](https.md#trust-it-on-a-phone), [mobile-access.md](mobile-access.md).

Run:

```bash
curl -o teacher-ca.crt http://192.0.2.10:8088/ca.crt     # internal CA only; then import it
openssl x509 -in teacher-ca.crt -noout -subject -fingerprint -sha256   # compare with the host
curl --cacert teacher-ca.crt -si https://192.0.2.10:8443/health | head -n 1
```

Then open `https://192.0.2.10:8443` (your `teacher_proxy_host`), sign in as the admin, and open the Admin tile. The same check without a browser, with the password kept out of the shell history:

```bash
read -rs TEACHER_PASSWORD && export TEACHER_PASSWORD TEACHER_USER=alice
TEACHER_PROXY_HOST=192.0.2.10 CURL_INSECURE=1 make test-chat
```

Success: `/health` answers `200` with security headers, the login page appears, sign-in works, the Admin tile is there (regular users do not see it), and `test-chat` prints an answer. With the real certificate the padlock is clean; with the internal CA it is clean once the root is trusted.

If it fails:

- The browser warns: the root is not trusted yet, or the name differs from `teacher_proxy_host`.
- Login is refused with the right password: the hash was altered in transit (quotes, `$`), or the account is not in `teacher_auth_users`; check `sudo grep -c '^TEACHER_AUTH_USERS=' /opt/teacher-agent/.env` and the api log. After 10 wrong attempts in 15 minutes the page answers `429`; wait or restart the api.
- No Admin tile: the name is missing from `teacher_auth_admins`.
- `test-chat` fails with a model error: step 8.
- Unreachable from a phone: VPN, `teacher_proxy_bind`, or the host firewall.

Add more users later by extending `teacher_auth_users` and deploying again (a user's hash is a secret too).

## 11. First indexing run

Start an incremental run of the watched folders and follow it (the ingestion service publishes no port; both commands go through `docker compose exec`):

```bash
stack ingest-now
stack test-ingest            # repeat; prints status and counts of the last run
# or: play reindex           # the same run through Ansible
```

Success: `status` goes from `running` to `completed` with `scanned`, `indexed` and `failed` counts, and the Admin tile's indexing view shows the run. Then ask a question about a document you know, and open the cited page or chapter (acceptance b3).

A library with many scanned PDFs takes hours: OCR is CPU-only, one file at a time, bounded per file by `OCR_TIMEOUT_SECONDS`, and a file cut off is continued by the next run; the nightly schedule works through the rest. Interrupted runs are safe. See [operations.md](operations.md#long-ocr-runs).

If it fails:

- `status: skipped`: read `message`. A missing watched folder, an unmounted share or a missing sentinel; fix step 5 or 6.
- `status: failed`: `sudo docker logs teacher-agent-ingestion-1`.
- `409`: a run is already going.
- No documents for the user: the folder's `workspace` is not the account's `user:<name>`.
- An answer without sources: the index is still filling, or the retrieval threshold finds nothing; see [rag-design.md](rag-design.md).

## 12. Backup and restore test

A backup holds the SQLite database (sessions, quizzes, decks and review history, Document Intelligence results, speaking-practice attempts), a Qdrant snapshot and the non-secret config, with checksums. It does not hold `.env`, the vault, TLS keys or the NAS: keep the vars file, its vault password and the keys in your secret store. Details: [operations.md](operations.md#backups).

Run:

```bash
stack backup                                  # prints "Backup created: <directory>"
sudo ls -l /srv/teacher-agent/backups
stack test-backup-restore                     # isolated trial; touches no live data
```

Then rehearse a real restore once, with real data:

1. In the app make a visible change, for example save a quiz or create a second knowledge base. Run `stack backup`, then make a second change.
2. Stop the writers and restore:
   ```bash
   cd /opt/teacher-agent
   sudo docker compose --env-file .env -f compose/docker-compose.yml stop api ingestion
   stack restore CONFIRM=YES RESTORE_FROM=backup-<timestamp>     # prints the undo backup's path
   sudo docker compose --env-file .env -f compose/docker-compose.yml start api ingestion
   ```
3. Sign in again (all sessions are cleared) and check that the second change is gone and the first is there. To undo the restore, repeat step 2 with the printed undo folder.

Copy backups off the host (the default folder is on the same disk as the data) to storage outside the library share. The deploy installs a systemd timer that runs the backup every night (`systemctl list-timers teacher-agent-backup.timer`; schedule, retention and switching it off are in [operations.md](operations.md#scheduled-backups)). To write backups elsewhere, run with `sudo env TEACHER_BACKUP_DIR=/path make ...` (the folder must be outside the library).

Success: `Backup created:` with a timestamped directory (mode `0700`, a `manifest.json`), the trial prints a pass, and the rehearsal restores the earlier state.

If it fails: `checksum` errors mean the backup is damaged: use an older one. A restore that fails partway rolls back to the undo point it printed. Qdrant must be running during backup and restore. Acceptance rows i1 and i2 are this step.

## 13. Acceptance items that wait for the target hardware

[acceptance.md](acceptance.md) lists every criterion. The ones that cannot be proven before this host exists:

| Row | What to do on the host | Success |
|---|---|---|
| a4 offline operation | Cut the WAN uplink at the router or firewall (not the VPN or LAN path you work through). From a phone, ask a HU→EN and an EN→HU translation and a question about a library document. Restore the uplink. | All three answer, with sources on the library question. |
| d4 photo from a phone | On a phone over the deployed HTTPS address, open Média, photograph a printed page. | Text, translation and uncertainty marks appear. |
| f4 interpreter on the GPUs | Repeat the interpreter latency, accuracy and concurrency measurements (f1–f3, [interpreter.md](interpreter.md)) with your final GPU placement. | Numbers recorded next to the placement. |
| h3 egress on the host | `stack test-egress`, then try a public AI API from a private container: `sudo docker exec teacher-agent-api-1 python -c "import urllib.request; urllib.request.urlopen('https://api.openai.com', timeout=8)"`. | The check passes and the request raises a connection error. |
| i3 restore on the host | Step 12 again once the library is indexed, with the real backup target. | The change is gone, the index answers. |

Also worth doing here, because they depend on the real network and share ([network-share.md](network-share.md#not-verified-without-a-real-share)): reboot with the NAS down, then up, and confirm the share mounts and `sudo docker exec teacher-agent-ingestion-1 ls /library` lists the files; start a reindex with the NAS unplugged and confirm it reports `skipped` and removes nothing. And the manual rows that need the real library: b3, c2 (two accounts, no cross-visibility), g2 (audiobook resume on a phone). Voice and listening speed on the target host are also not yet measured; see [voice-hungarian.md](voice-hungarian.md).

Record each result (date, host, pass or fail) in your own install record; the status column in acceptance.md changes only when the proof itself changes.

## 14. Turning on the CI deploy job

The `deploy` job in `.github/workflows/ci.yml` runs only by hand: `workflow_dispatch` on `main` with the `deploy` box ticked, after the `build` job passes. Pushes never start it, because there is no self-hosted runner for it to queue on yet. To use it:

1. **A runner on the target host.** Register a self-hosted runner for the repository (Settings → Actions → Runners → New self-hosted runner) with the default labels `self-hosted`, `linux`, `x64`, install it as a service, and keep it online. Ansible runs on the same host it deploys to (`ansible/inventory/selfhosted.ini`, local connection).
2. **Tools and rights on that host.** `ansible-playbook` and `ansible-galaxy` on the runner's `PATH`, `python3`, and passwordless `sudo` for the runner user (the playbooks use `become`). The NVIDIA driver is installed.
3. **The secret** `TEACHER_AUTH_USERS` in the repository's Actions secrets (`username:argon2-hash` entries separated by `;`). Without it the app starts but nobody can log in.
4. **Host settings in `ansible/inventory/group_vars/selfhosted.yml`**, because that file is all the job reads besides the secret: data directory, GPU switches and placement, proxy host and bind (loopback until you set `teacher_proxy_bind` there), and `teacher_share_enabled` (it is off there until the share is wired). The job passes no vault values: the admin names (`teacher_auth_admins`), the NAS credentials and `teacher_ingest_config` cannot be given to it today except as plain, non-secret values in that file, and share credentials not at all.
5. **Install by hand first (steps 1 to 12).** The job deploys but does not pull models, and its healthcheck step needs `busybox:1.36` on the host, which step 8 provides; on a host that never had it the step retries for ten minutes and fails. After the first install, CI deploys are updates.
6. **Start it:** Actions → CI → Run workflow, branch `main`, tick `deploy` (or `gh workflow run ci.yml --ref main -f deploy=true`).

A self-hosted runner executes workflow code on the host. Do not let pull requests from forks use it; this job only runs from `main` by hand. To make deployments follow every push to `main`, change the job's `if:` condition once a runner exists; that is a deliberate later change.

## Quick reference

| Task | Command |
|---|---|
| Deploy or apply a changed variable | `play deploy` |
| Health and egress audit | `play healthcheck`, `stack test-egress` |
| Pull or update a model | `stack model-update` (see [operations.md](operations.md#manually-approved-model-and-component-updates)) |
| Start a run, read its status | `stack ingest-now`, `stack test-ingest` |
| Backup, restore | `stack backup`, `stack restore CONFIRM=YES RESTORE_FROM=...` |
| Library check | `stack check-library` |
| Logs | `cd /opt/teacher-agent && sudo docker compose --env-file .env -f compose/docker-compose.yml logs -f --tail=200 api ingestion` |
| Restart or stop | `play restart`, `play stop` |

Never use `make dev-up` or `make dev-down` on this host: they ignore the NVIDIA overlays the deploy added. Everyday operations: [operations.md](operations.md).

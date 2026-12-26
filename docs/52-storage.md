# 52 — Storage Manager

Contract: [storage-api.md](storage-api.md). Admin only. No database tables and no migration.

- `deploy/storage-agent/storage_agent.py`: host program, the only one that changes files. Ordinary
  user, standard library, no network. Its `config.json` is the allowlist of folders.
- `app/services/storage_manager.py`, `app/api/v1/storage.py`: read the agent's published state and
  file requests. Settings: `app/storage_settings.py`.
- State: `/mnt/spasta-data/ai-storage/storage-manager/` (`state/`, `inbox/`, `trash/`, `moved/`).

## Rules

- The API cannot delete anything. A change needs an admin session, CSRF, a plan, the password and
  a confirmation; the agent then checks every item again on the disk.
- Never listed: credentials, `.git`, packages. Never changed: databases, Docker volumes and
  containers, tagged or rollback images, backups, other apps' libraries, and files that are open,
  recent, linked, hard-linked or referenced by their project.
- Trash is a rename on the same disk. Expired trash is only offered for purging, never purged.
- Audit: `audit.audit_events` (`storage_*`), committed before the request is filed, and the
  agent's own `state/audit.jsonl`.

- A folder can be trashed only when every file below it could be. Restore never overwrites.
- SSD previews: the agent opens the file and passes a read-only descriptor over `preview.sock`.
  The API container has no mount of the SSD.
- Moves and hashing wait while a reel is produced (`busy_locks`); HDD copies run at 2 MB/s because
  faster ones made OpenSEO restart.

## Where data lives

- SSD: the system, code, Docker's images and build cache, and projects being worked on.
- HDD (`/mnt/spasta-data`): every database, Redis, OpenSEO, backups, and all finished or shared
  media. New application data goes to a bind mount here, never to a Docker volume on the SSD.
- Spasta Studio: `/mnt/spasta-data/ai-storage/spasta-studio/`.

## Install (once, needs sudo)

    sudo install -m 644 deploy/storage-agent/aureon-storage-agent.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now aureon-storage-agent

`inbox/` must be writable by the API's user (10001) only:
`setfacl -m u:10001:rwx <state dir>/inbox`. Stop: `sudo systemctl disable --now aureon-storage-agent`;
the app then shows the agent as stale and refuses changes.

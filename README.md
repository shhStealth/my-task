# My Task

A self-hosted app for assigning tasks to people you live or work with, with a point system and encrypted photo/video proof. You run it on your own server, the same way you'd run Jellyfin or Immich.

- **Assign tasks** to another person: one-time (with an optional due date), daily, weekly, monthly, or on specific weekdays (for example Mon/Wed/Fri).
- **Anytime tasks** have no due date. They can be done whenever, and earn points each time, up to a daily limit you set (default once a day).
- **Edit tasks anytime**: the assigner can change everything about a task except who it's for, including its schedule. Changes apply from today on; past results and points already earned stay as they are.
- **Choose how a task is completed**: they tick a checkbox, or they upload a **photo**, a **video**, or either one as evidence.
- **Point targets**: you give each person a target per day, week or month, and you decide how many points each task is worth.
  - **Shortfall**: the missing points go to *you* as "special points". You spend them on special task assignments.
  - **Surplus**: the extra points go to *them* as reward points. They spend them on rewards such as skipping a task, assigning a task back to you, or custom rewards you define (for example "movie night").
- **Review**: you see completions and evidence. You can **approve** a completion (the other person is notified, and the approval is final) or reject it. Rejecting removes the points. If the task's window is still open they can redo it. If the period has already been settled, the balances are corrected automatically.
- **Catch up on earlier days**: on Today, step back to a previous day, complete a missed task and add evidence if it needs it. The points count once the assigner approves, towards the period that day belongs to. If that period is already settled, the shortfall ("special points") shrinks or the surplus (reward points) grows.
- **Gallery**: every photo and video from tasks you assigned or were assigned, in one place, for both people.
- **Push notifications** through [ntfy](https://ntfy.sh).
- **Encrypted evidence**: photos and videos are encrypted on disk with keys protected by users' passwords.
- Works on phones. You can add it to your home screen, and on mobile the upload button opens the camera.

## Install (Docker)

```bash
git clone https://github.com/shhStealth/my-task.git
cd my-task
cp .env.example .env        # set your timezone, public URL, etc.
mkdir -p data
docker compose up -d --build
```

By default the container is published on `127.0.0.1:8095` only. Put HTTPS in front of it. The simplest option is [Tailscale](https://tailscale.com):

```bash
sudo tailscale serve --bg --https=8095 http://127.0.0.1:8095   # once; persists across reboots
```

Then open `https://<your-machine>.<tailnet>.ts.net:8095`. With this setup, HTTPS through Tailscale is the only way in. A phone running Tailscale on your home network connects to the server directly over the LAN (WireGuard encrypted, at LAN speed), so uploads are never sent in the clear. Any other reverse proxy with TLS works too (Caddy, Traefik, nginx).

**First run:** whoever opens the app first becomes the **admin**. Admin only means managing accounts; it has nothing to do with who assigns tasks. The admin is shown a **recovery key**: save it in a password manager. They then go to **Users → Invite someone** and send each person a one-time link, where that person picks their own username and password.

### Updating

```bash
cd my-task
git pull
docker compose up -d --build
```

Database changes are applied automatically at startup. After a restart, photos and videos stay locked until someone logs in (see [Security & privacy](#security--privacy)).

### Without Docker

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
MYTASK_TZ=America/New_York .venv/bin/uvicorn app.main:app_factory --factory --host 127.0.0.1 --port 8095
```

## How it works

1. **People → New connection.** Pick a person and say who assigns the tasks ("they assign tasks to me" or "I assign tasks to them"), plus a point target, for example 50 points per week. Either side can send the request, and the other person accepts it.
2. **Tasks → New task.** Set the points, the proof requirement and the schedule. The schedule can be one-time, daily, weekly, monthly, specific weekdays, or *anytime* with a max-per-day limit.
3. They see open tasks on **Today**, upload evidence if the task needs it, and mark the task complete.
4. You check results on **Review**.
5. At the end of each period the points are settled automatically, and the result shows under **Points**. The first period is prorated if the partnership starts partway through it.

| Reward type | Bought by | Effect |
|---|---|---|
| Skip a task | assignee | Marks one open task done. It earns no points, so it can't be used to farm points. |
| Turn the tables | assignee | Gives them a token to assign a one-time task to you. |
| Special assignment | you | Assign a one-time special task using your shortfall points. |
| Custom | either | A free-text reward. The other person marks it fulfilled. |

Each partnership gets these defaults. You can edit the costs, disable items or add your own on the Points page.

A person can be on both sides: Alice assigns to Bob, and Bob can set up a separate connection to assign to Alice.

## Notifications (ntfy)

Under **Account → Notifications**:

1. Press **Random** to generate a topic.
2. Subscribe to the same topic in the [ntfy app](https://ntfy.sh).
3. Press **Send test**.

You'll be notified when someone:
- assigns you a task
- completes one of your tasks
- sends a task back
- uses a reward
- sends or accepts a connection request

Admins also get a notification when the server restarts and photos need unlocking.

Messages are deliberately vague (for example "Alice completed a task"). They never include task titles, notes or images, because anyone who knows a topic name on public ntfy.sh can read it. Self-hosted ntfy servers with access tokens are supported under "Advanced".

## Security & privacy

**Encryption at rest works like a password-protected zip, except every user has their own password.**

- There is one random master key. It is never stored on disk in readable form. Instead it is stored once per user, locked with a key derived from that user's login password (Argon2id, 64 MiB), plus once locked with the recovery key.
- Logging in unlocks the master key, and the server keeps it **in memory only**.
- After a reboot or restart, photos and videos stay **locked** until someone enters their password. Checkbox tasks keep working while it's locked.
- A copy of the drive, the `data/` folder or a backup is useless without a user's password or the recovery key.
- Each file has its own key, and is encrypted with AES-256-GCM in authenticated 1 MiB chunks **as it uploads**, so the unencrypted file never touches the disk. Video seeking still works.
- Invite links carry their own locked copy of the key. New people can join even while the server is locked, and invite links are single-use.
- Changing your password re-locks your copy of the key with the new password. An admin resetting someone's password needs the server to be unlocked.
- **If every password and the recovery key are lost, the evidence is gone for good.** An admin can generate a new recovery key on the Users page.

**Deleting.** Deleting evidence removes the encrypted file and its key ("crypto-shredding"). Without the key the file is random noise, so nothing is overwritten and there is no extra disk wear. `MYTASK_EVIDENCE_RETENTION_DAYS` deletes evidence automatically after N days.

**Access.**
- Only the two people on a task can view its evidence. Admins can't.
- File types are checked by content: only JPEG, PNG, HEIC, AVIF, WebP, GIF, MP4, MOV and WebM are accepted.
- Evidence is served with `Cache-Control: no-store`.
- Other protections: Argon2 password hashing, HttpOnly + Secure + SameSite=Strict session cookies, CSRF protection, rate limiting on login and unlock, and a strict Content-Security-Policy.

**Not encrypted:** task titles, notes and points in the SQLite database. Use host disk encryption if those matter to you.

## Maintenance

**Monthly**, and sooner if a serious vulnerability is announced:
- Update the host OS, Docker and Tailscale.
- Rebuild on a fresh base image: `docker compose build --pull --no-cache && docker compose up -d`. A plain `up --build` reuses cached layers and won't pick up security fixes.
- Check the pinned Python packages: `pip install pip-audit && pip-audit -r requirements.txt`. If it reports something, raise the version in `requirements.txt`, run the tests and rebuild.
- Look over the devices and users in the Tailscale admin console, and remove any you don't recognise or no longer use.

**Backups:** copy `data/` while the container is stopped (`docker compose stop`, copy, `docker compose start`), and keep a copy on another machine. Keep the recovery key somewhere else. Try restoring one occasionally.

**Exposure:** in `tailscale funnel status`, this app should be marked `(tailnet only)`. `(Funnel on)` means it is published to the whole internet; turn that off. Keep `MYTASK_BIND=127.0.0.1`, and don't forward a router port to it.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `MYTASK_DATA_DIR` | `./data` (`/data` in Docker) | Database and encrypted media |
| `MYTASK_TZ` | `UTC` | Timezone that decides when days, weeks and months roll over |
| `MYTASK_NTFY_SERVER` | `https://ntfy.sh` | Default ntfy server (users can override) |
| `MYTASK_PUBLIC_URL` | – | App address, used as the tap-through link in notifications |
| `MYTASK_SECURE_COOKIES` | `false` | Set to `true` when served over HTTPS (the compose file does) |
| `MYTASK_EVIDENCE_RETENTION_DAYS` | `0` (keep) | Auto-delete evidence older than N days |
| `MYTASK_MAX_UPLOAD_MB` | `1024` | Maximum size per uploaded file |
| `MYTASK_SESSION_DAYS` | `30` | How long a login lasts |
| `MYTASK_SYNC_INTERVAL` | `900` | Seconds between background runs (settlement, missed tasks, retention) |

## Development

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

Stack: FastAPI, SQLAlchemy and SQLite on the server; a dependency-free JavaScript frontend in `static/` with no build step.

Code layout:
- `app/crypto.py`: encryption
- `app/vault.py`: password-locked master key
- `app/notify.py`: ntfy
- `app/schedule.py`: recurrence
- `app/points.py`: settlement and balances
- `app/routers/`: the API

# musicsync

Keep your Spotify and YouTube Music libraries in step, on your own server, and see your own
listening stats. Your keys and tokens never leave your machine.

- **Likes, both ways.** A song you like on one service gets liked on the other.
- **Playlists, both ways.** Every playlist you own is paired by name. A missing copy is made
  (private) and new songs are copied across.
- **Never deletes.** It never unlikes or removes anything. If you take a song out on one side after
  it was synced, it is not added back.
- **Asks when unsure.** Songs are matched by title, artist and length. Uncertain matches wait on
  the Review page for you to pick; nothing is guessed.
- **Daily, with a preview.** Runs every day at a time you choose. The first real sync only happens
  when you start it, after a Preview that lists every change.
- **Stats from day one.** Top artists and songs, plays logged every 30 minutes, likes and playlist
  history kept for your own charts later.

## What you need

- A server or computer that stays on (1 CPU, 512 MB RAM is plenty) with Docker, or Python 3.12+.
- A domain or subdomain with HTTPS pointing at it (Caddy, nginx or a Cloudflare tunnel; examples below).
- **Spotify Premium** on the account that creates the Spotify app (Spotify's rule for personal apps).
- A Google account to create a free Google Cloud project for YouTube Music sign-in.

## Install with Docker

```bash
git clone https://github.com/parthchandak02/musicsync.git && cd musicsync
cp .env.example .env
nano .env          # MUSICSYNC_BASE_URL, MUSICSYNC_PASSWORD, MUSICSYNC_TZ
docker compose up -d --build
```

The app listens on `127.0.0.1:8821`. Put HTTPS in front of it (next section), open your address,
sign in with your password and follow **Setup**: it shows every value to copy (your exact Spotify
redirect URI included), links straight to the right Spotify and Google Cloud pages, and ticks each
step off as it is done.

### HTTPS in front

| Tool | Example |
|---|---|
| Caddy (gets the certificate by itself) | [`deploy/proxy/Caddyfile`](deploy/proxy/Caddyfile) |
| nginx + certbot | [`deploy/proxy/nginx.conf`](deploy/proxy/nginx.conf) |
| Cloudflare Tunnel (no open ports) | [`deploy/proxy/cloudflared.yml`](deploy/proxy/cloudflared.yml) |

Spotify only accepts `https://` redirect addresses (or `http://127.0.0.1`), so set
`MUSICSYNC_BASE_URL` to the exact public address, without a trailing slash.

### Without Docker

```bash
sudo useradd --system --home /var/lib/musicsync musicsync
sudo git clone https://github.com/parthchandak02/musicsync.git /opt/musicsync && cd /opt/musicsync
sudo cp .env.example .env && sudo nano .env && sudo chmod 640 .env && sudo chgrp musicsync .env
sudo uv sync --frozen --no-dev            # https://docs.astral.sh/uv/ ; or: python3 -m venv .venv && .venv/bin/pip install .
sudo cp deploy/systemd/musicsync.service /etc/systemd/system/
sudo systemctl enable --now musicsync
```

## Setup in the app

**Spotify** (about 3 minutes)
1. developer.spotify.com/dashboard › Create app. Name it anything, paste the **Redirect URI** the
   Setup page shows, and tick **Web API** if it asks which API.
2. Settings › Basic Information: paste the Client ID and secret into Setup. Sign in.
3. Syncing someone else's account: add their email under User Management (up to 5 people).

**YouTube Music** (about 3 minutes, on a computer)

Recommended: browser headers. YouTube Music currently refuses Google sign-in (OAuth) tokens for
many accounts with "HTTP 400 Request contains an invalid argument"
([ytmusicapi#813](https://github.com/sigma67/ytmusicapi/issues/813)); its maintainer recommends
browser headers.
1. Open music.youtube.com signed in (a private window works; close it afterwards without signing out).
2. DevTools (F12) › Network, filter `browse`, click Library on the page.
3. Click a POST `browse` request. Chrome / Edge: right-click › Copy › Copy request headers.
   Firefox: Headers › Request Headers › Raw, select all, copy.
4. Paste into Setup. musicsync makes a real library call before saving and only shows
   Connected when it works. The headers work like your signed-in browser and last as long as
   that sign-in does (usually months).

Other way, Google sign-in: turn on YouTube Data API v3 in a Google Cloud project, publish its
consent screen (otherwise sign-in ends after 7 days), create an OAuth client of type **TVs and
Limited Input devices** (Desktop or Web clients are refused), paste its ID and secret into Setup
and enter the code on Google's page. If Setup then says "Needs attention", use headers.

Then on Home: **Preview sync**, check the list, **Sync now**. From then on it runs daily.

## Configuration

All settings live in `.env` (see [`.env.example`](.env.example)):

| Name | What | Default |
|---|---|---|
| `MUSICSYNC_BASE_URL` | public address, used for the Spotify redirect | `http://127.0.0.1:8821` |
| `MUSICSYNC_PASSWORD` | sign-in password | none (required with `password` auth) |
| `MUSICSYNC_AUTH` | `password`, or `proxy` when something in front already asks | `password` |
| `MUSICSYNC_TZ` | time zone for the schedule and the pages | `UTC` |
| `MUSICSYNC_SYNC_AT` | daily sync time, `HH:MM` | `04:00` |
| `MUSICSYNC_SCHEDULER` | `1` runs the schedule inside the app; `0` if cron runs the CLI | `1` |
| `MUSICSYNC_SECRET_KEY` | signs the sign-in cookie | generated in the data folder |
| `MUSICSYNC_BACKUP_DIR` | backup folder | `<data>/backups` |
| `MUSICSYNC_DATA_DIR` | database folder | `/data` in Docker |

Command line (inside the container: `docker compose exec musicsync musicsync ...`):

```
musicsync sync [--dry-run]   sync now (or only list what would change)
musicsync plays              log recently played songs
musicsync backup             copy the database to the backup folder (keeps 14)
```

## Updating

```bash
git pull && docker compose up -d --build
```

The database upgrades itself on start. A backup is made before every daily sync.

## Backups

Everything is one SQLite file, `musicsync.sqlite`, in the data folder (the `musicsync-data`
Docker volume, or `/var/lib/musicsync`), with daily copies in its `backups/` folder. Copy them
somewhere else now and then:

```bash
docker compose exec musicsync musicsync backup
docker compose cp musicsync:/data/backups ./musicsync-backups
```

To move to a new server, copy the data folder and `.env`.

## Security

- The whole site is behind your password (or your proxy's sign-in). Wrong guesses are rate limited.
- Spotify and Google keys and sign-in tokens are kept only in the database, which is readable by
  the app's user alone (mode 0600). After saving, keys are never shown again, only the first and
  last characters of the ID.
- Sign-ins use a one-time state check; forms refuse requests from other sites; pages send strict
  security headers and load no scripts, styles or fonts from elsewhere (fonts are bundled). Only
  album and artist pictures come from Spotify and Google.
- Spotify access is limited to the scopes listed on the Setup page. Google sign-in only covers
  YouTube and can be revoked at myaccount.google.com/permissions.
- Keep `.env` and the data folder out of git (the included `.gitignore` does).

## How matching works

Each song is searched on the other service and scored on title (ignoring "Remastered", "feat." and
the like), artists and length. A score of 0.82 or more is added; 0.6 to 0.82 goes to Review; lower
is skipped and searched again after 30 days. Up to 700 new songs are looked up per run, so a big
library catches up over a few days. Results are remembered, so each song is searched once.

## Limits

- YouTube Music has no official API; this uses [ytmusicapi](https://github.com/sigma67/ytmusicapi),
  which can break when YouTube changes things. Updating usually fixes it.
- Spotify's personal (Development Mode) apps allow up to 5 users and need Premium on the owner.
- Local files and podcasts are skipped.

## Development

```bash
uv sync && uv run pytest
MUSICSYNC_DATA_DIR=./data MUSICSYNC_AUTH=proxy uv run musicsync serve --port 8821
uv run python scripts/seed_demo.py   # fake data for screenshots (point MUSICSYNC_DATA_DIR at a throwaway folder)
```

Fonts: Instrument Sans and Instrument Serif, SIL Open Font License (`src/musicsync/static/fonts`).

## License

MIT

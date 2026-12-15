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
- **Official APIs.** Spotify Web API and YouTube Data API v3, each with your own app keys.
- **Works with Claude.** An optional connector lets Claude search, like, add songs to playlists,
  check the sync and answer stats questions, on both services at once.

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

**YouTube Music** (about 5 minutes)

YouTube Music has no public API, but its library is made of ordinary YouTube objects: liked songs
are the "Liked Music" playlist, and its playlists are YouTube playlists. musicsync uses the
official **YouTube Data API v3** with your own Google sign-in.
1. Google Cloud console: turn on YouTube Data API v3 in a project.
2. Set up the consent screen (Audience: External) and **publish** it, or the sign-in ends after 7 days.
3. Create an OAuth client of type **TVs and Limited Input devices** (Desktop or Web clients are refused).
4. Paste its ID and secret into Setup, open Google's page and enter the code shown.

The Data API has a free daily quota of 10,000 units (resets at midnight Pacific). Reading your
library costs a few units; a like or a playlist song costs 50; a search costs 100. musicsync
counts every call, stops at 9,000 and continues the next day, so about 150 YouTube changes happen
per day. A big first sync can take a few days; Preview tells you roughly how many. To keep searches
rare, Spotify songs are first matched against your own YouTube Music library (likes and every
playlist), and YouTube songs are found on Spotify with Spotify's free search.

Optional, **listening history**: paste request headers copied from music.youtube.com (DevTools ›
Network, filter `browse`, copy a POST request's headers) and Stats also logs what you play on
YouTube Music. This uses the unofficial
[ytmusicapi](https://github.com/sigma67/ytmusicapi); the headers can expire, and syncing never
needs them. (Signing in to that unofficial API with Google is currently refused for many accounts:
[ytmusicapi#813](https://github.com/sigma67/ytmusicapi/issues/813). That is why the sync uses the
official API.)

Then on Home: **Preview sync**, check the list, **Sync now**. From then on it runs daily.

## Use with Claude

The app has a built-in MCP connector at `https://<your host>/mcp`. Claude signs in to it with
your musicsync password (OAuth); your Spotify and Google keys never leave the server.

- **claude.ai, Claude Desktop and the mobile apps:** Settings › Connectors › **Add custom
  connector**, paste `https://<your host>/mcp`, then **Connect** and sign in. Added once, it works
  in all of them.
- **Claude Code:** `claude mcp add --transport http musicsync https://<your host>/mcp`, then run
  `/mcp` in Claude Code and pick musicsync to sign in.

Claude can then search (your library first, so Spotify's small search quota is kept for new
songs), like or unlike a song on both services, add to or take out of a paired playlist, make a
paired playlist, see what is waiting, preview or start a sync, settle Review items, and answer
questions from your stats. It asks before every change. Unlikes and removals made through Claude
stick: the daily sync never adds them back. Writes wait while a sync is running.

To let Claude play, pause and queue songs on Spotify, sign in to Spotify once more after
updating (Setup shows the button): playback needs three extra Spotify permissions. Setup lists
connected apps; **Disconnect** or **Disconnect all** ends their access, and so does changing the
password. Set `MUSICSYNC_MCP=0` to turn the connector off. Behind `MUSICSYNC_AUTH=proxy`, let
`/mcp`, `/.well-known/` and `/oauth/` through your proxy's sign-in (they check their own tokens).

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
| `MUSICSYNC_MCP` | `0` turns off the Claude connector (`/mcp`) | `1` |

Command line (inside the container: `docker compose exec musicsync musicsync ...`):

```
musicsync sync [--dry-run]   sync now (or only list what would change)
musicsync plays              log recently played songs
musicsync catchup            sync now if songs wait for Spotify and its search quota reopened
                             (run it every 30 minutes, e.g. from a timer; the built-in schedule does)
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
- The Claude connector uses OAuth 2.1 with PKCE; only hashes of its codes and tokens are stored.
  Access tokens last an hour and refresh tokens rotate on every use.
- Keep `.env` and the data folder out of git (the included `.gitignore` does).

## How matching works

Each song is looked up on the other service and scored on title (ignoring "Remastered", "feat." and
the like), artists and length. Songs are first compared with what is already known from the other
side (your library, playlists and earlier search results) and only searched when not found there.
A score of 0.82 or more is added; 0.6 to 0.82 goes to Review; lower is skipped and searched again
after 30 days. Results are remembered, so each song is searched once.

Spotify gives personal (Development Mode) apps a search quota shared by all apps of your developer
account: about 575 searches, then a pause until 24 hours after the first one (a 429 with reason
`QUOTA_EXCEEDED`). musicsync stops at that answer, shows on Home how many songs are left and when
they will be done, and `musicsync catchup` starts a sync as soon as the quota reopens. Only
Spotify's Extended Quota Mode (for organisations) lifts it.

## How sync works

```
Spotify  ⇄  your server  ⇄  home relay (optional, keeps the YouTube sign-in)  ⇄  YouTube Music
```

1. **Read.** Every day at the time you choose (or when you press Sync), the server reads likes
   and playlists on both services.
2. **Match.** Each new song is matched (above). Matches are remembered; unsure ones go to Review.
3. **Add.** Missing likes and playlist songs are added on the other side, and missing playlists
   are made (private). Nothing is removed.

Home shows the run live (what it is doing, how many of how many, time left) and a Waiting panel
with what is left and which route it takes. Spotify always uses its official API. YouTube Music
uses the home relay when it is online and signed in, and the official YouTube Data API (about 150
changes a day) as the backup.

## Optional: home relay (no daily limit)

The YouTube Data API allows about 150 changes a day, so a large first sync takes weeks.
YouTube Music's own web API has no daily limit, but YouTube blocks it from data-center
addresses. If your server runs in a data center, run the small relay in `relay/` on a computer at
home that is always on (a Mac with Google Chrome), and reach it over SSH or a private network:

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(36))" > ~/musicsync-relay.token
chmod 600 ~/musicsync-relay.token
MUSICSYNC_RELAY_TOKEN_FILE=~/musicsync-relay.token python3 relay/relay.py --host 127.0.0.1 --port 8833
# on the server, keep an SSH tunnel open to it (for example as a systemd service):
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8833:127.0.0.1:8833 <home-computer>
```

Then set `MUSICSYNC_RELAY_URL=http://127.0.0.1:8833` and `MUSICSYNC_RELAY_TOKEN` on the server
and press **Sign in on my Mac** in Setup. A Chrome window opens on the home computer, in the
relay's own Chrome profile; sign in to YouTube Music there and it closes by itself. The sign-in
stays on the home computer (`session.json`, mode 600) and never reaches the server: the relay adds
it to each request. The relay refreshes it every 10 minutes (`musicsync relay` on the server, or
its timer) and reloads YouTube Music in the background every 6 hours, so it lasts. If it ever
drops, Home says "sign-in needed" and the same button opens the window again.

Searches, likes and playlist changes then go through the relay, paced at about one request a
second, with no daily limit; the official API takes over when the relay is offline or signed out.
The relay uses only the Python standard library, allows only YouTube's hosts and never logs
requests. Keep it on a private network: anyone with the token can send requests through your home
connection.

## Limits

- YouTube Music has no official API of its own. Without the home relay, syncing uses the official
  YouTube Data API, whose daily quota allows about 150 changes a day. Optional listening history uses the unofficial
  ytmusicapi and can break when YouTube changes things.
- YouTube Music listening history is only kept with the optional headers; Spotify's is always kept.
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

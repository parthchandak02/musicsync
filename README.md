# musicsync

Your likes and playlists, the same on Spotify and YouTube Music. Your listening stats, on one page.
It runs on your own computer or server, with your own keys.

![Home and Stats, with made-up data](docs/screenshot.png)

## Try it now

One command on a Mac or Linux computer that has git and [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
uvx --from git+https://github.com/parthchandak02/musicsync musicsync serve
```

It prints an address and a password, and opens your browser. Sign in, and the app walks you through
the rest, one step per screen: about 10 minutes, most of it on Spotify's and Google's own pages.
You don't edit any files and you don't need a domain.

You need **Spotify Premium** (Spotify's rule for personal apps) and the Google account you use for
YouTube Music.

## What it does

- **Likes and playlists, both ways.** A like on one side becomes a like on the other. Playlists are
  paired by name, and a missing copy is made (private).
- **Only adds.** It never unlikes or removes anything. A song you take out yourself is not added back.
- **Shows you first.** The first sync starts only after a preview that lists every change.
- **Asks when unsure.** Songs are matched by title, artist and length. Unsure ones wait in
  Library › To check.
- **Runs daily**, at a time you choose, while the app is running.
- **Stats.** Top artists and songs, what you liked each month, and your plays from the day you connect.
- **Works with Claude**, if you want: search, like and ask about your music on both services.

## Keep it running

Syncs happen while the app runs, so put it on a computer that stays on.

**On your own computer**

```bash
uv tool install git+https://github.com/parthchandak02/musicsync
musicsync serve
```

Your data is in `~/.local/share/musicsync`. Update with `uv tool upgrade musicsync`.

**With Docker**

```bash
git clone https://github.com/parthchandak02/musicsync.git && cd musicsync
docker compose up -d --build
docker compose logs musicsync     # shows the password
```

Open http://127.0.0.1:8821 on that computer.

**On a server, with its own address** (to use it from your phone, or with Claude)

A public address needs HTTPS: Spotify accepts only `https://` addresses, or `http://127.0.0.1`.

```bash
cp .env.example .env
nano .env          # MUSICSYNC_BASE_URL (your exact address, no slash at the end) and MUSICSYNC_PASSWORD
docker compose up -d --build
```

The app listens on `127.0.0.1:8821`. Put one of these in front:

| Tool | Example |
|---|---|
| Caddy (gets the certificate by itself) | [`deploy/proxy/Caddyfile`](deploy/proxy/Caddyfile) |
| nginx + certbot | [`deploy/proxy/nginx.conf`](deploy/proxy/nginx.conf) |
| Cloudflare Tunnel (no open ports) | [`deploy/proxy/cloudflared.yml`](deploy/proxy/cloudflared.yml) |

<details><summary>A server without Docker</summary>

```bash
sudo useradd --system --home /var/lib/musicsync musicsync
sudo git clone https://github.com/parthchandak02/musicsync.git /opt/musicsync && cd /opt/musicsync
sudo cp .env.example .env && sudo nano .env && sudo chmod 640 .env && sudo chgrp musicsync .env
sudo uv sync --frozen --no-dev            # or: python3 -m venv .venv && .venv/bin/pip install .
sudo cp deploy/systemd/musicsync.service /etc/systemd/system/
sudo systemctl enable --now musicsync
```

</details>

Moving from your computer to an address later: copy the data folder, then add the new redirect
address in your Spotify app (Basic Information, Edit).

## What setup asks for

The app shows each of these with the link and the exact text to paste. For reference:

**Spotify.** An app of your own at developer.spotify.com, with the redirect address setup shows.
Then its Client ID and secret. Spotify ends a sign-in after 6 months, so twice a year the app asks you
to sign in again. To sync someone else's account, add their email
under User Management (up to 5 people).

**YouTube Music.** A free Google Cloud project with **YouTube Data API v3** turned on, a consent
screen (Audience: External) that is **published**, and an OAuth
client of type **TVs and Limited Input devices** (other types are refused). Then its ID and secret,
and a short code to type on Google's page. Both pairs of keys are checked the moment you paste them.
Google may refuse to publish until you give a homepage and a privacy page on a domain of yours. Without
one, stay in Testing and add yourself as a test user: everything works, but the sign-in ends every 7 days.

YouTube Music has no public API, but its library is made of ordinary YouTube objects: liked songs
are the "Liked Music" playlist, and its playlists are YouTube playlists. The Data API has a free
daily quota of 10,000 units (resets at midnight Pacific). Reading your library costs a few units; a
like or a playlist song costs 50; a search costs 100. musicsync counts every call, stops at 9,000
and continues the next day, so about 150 YouTube changes happen per day. A big first sync can take
a few days; the preview tells you roughly how many. To keep searches rare, Spotify songs are first
matched against your own YouTube Music library, and YouTube songs are found on Spotify with
Spotify's free search.

**Optional, after the first sync: YouTube Music plays.** In Settings, paste request headers copied
from music.youtube.com and Stats also counts what you play there. This uses the unofficial
[ytmusicapi](https://github.com/sigma67/ytmusicapi); the headers can expire, and syncing never
needs them. (Signing in to that unofficial API with Google is refused for many accounts:
[ytmusicapi#813](https://github.com/sigma67/ytmusicapi/issues/813). That is why the sync uses the
official API.)

## Use with Claude

The app has a built-in MCP connector at `https://<your host>/mcp` (claude.ai needs a public address;
Claude Code on the same computer can use `http://127.0.0.1:8821/mcp`). Claude signs in to it with
your musicsync password (OAuth); your Spotify and Google keys never leave the server.

- **claude.ai, Claude Desktop and the mobile apps:** Settings › Connectors › **Add custom
  connector**, paste `https://<your host>/mcp`, then **Connect** and sign in. Added once, it works
  in all of them.
- **Claude Code:** `claude mcp add --transport http musicsync https://<your host>/mcp`, then run
  `/mcp` in Claude Code and pick musicsync to sign in.

Claude can then search (your library first, so Spotify's small search quota is kept for new
songs), like or unlike a song on both services, add to or take out of a paired playlist, make a
paired playlist, see what is waiting, preview or start a sync, settle the songs to check, and answer
questions from your stats. It asks before every change. Unlikes and removals made through Claude
stick: the daily sync never adds them back. Writes wait while a sync is running.

To let Claude play, pause and queue songs on Spotify, sign in to Spotify once more after
updating (Settings shows the button): playback needs three extra Spotify permissions. Settings lists
connected apps; **Disconnect** or **Disconnect all** ends their access, and so does changing the
password. Set `MUSICSYNC_MCP=0` to turn the connector off. Behind `MUSICSYNC_AUTH=proxy`, let
`/mcp`, `/.well-known/` and `/oauth/` through your proxy's sign-in (they check their own tokens).

## Configuration

All settings are optional and live in `.env` (or the environment) (see [`.env.example`](.env.example)):

| Name | What | Default |
|---|---|---|
| `MUSICSYNC_BASE_URL` | public address, used for the Spotify redirect | `http://127.0.0.1:8821` |
| `MUSICSYNC_PASSWORD` | sign-in password | made up on first start, kept in `<data>/password.txt` |
| `MUSICSYNC_AUTH` | `password`, or `proxy` when something in front already asks | `password` |
| `MUSICSYNC_TZ` | time zone for the schedule and the pages | the computer's own (`UTC` in Docker) |
| `MUSICSYNC_SYNC_AT` | daily sync time, `HH:MM` | `04:00` |
| `MUSICSYNC_SCHEDULER` | `1` runs the schedule inside the app; `0` if cron runs the CLI | `1` |
| `MUSICSYNC_SECRET_KEY` | signs the sign-in cookie | generated in the data folder |
| `MUSICSYNC_BACKUP_DIR` | backup folder | `<data>/backups` |
| `MUSICSYNC_DATA_DIR` | database folder | `~/.local/share/musicsync`; `data/` in a git checkout; `/data` in Docker |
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
Docker volume, `~/.local/share/musicsync`, or `/var/lib/musicsync`), with daily copies in its `backups/` folder. Copy them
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
- Spotify access is limited to the scopes listed in Settings. Google sign-in only covers
  YouTube and can be revoked at myaccount.google.com/permissions.
- The Claude connector uses OAuth 2.1 with PKCE; only hashes of its codes and tokens are stored.
  Access tokens last an hour and refresh tokens rotate on every use.
- Keep `.env` and the data folder out of git (the included `.gitignore` does).

## How matching works

Each song is looked up on the other service and scored on title (ignoring "Remastered", "feat." and
the like), artists and length. Songs are first compared with what is already known from the other
side (your library, playlists and earlier search results) and only searched when not found there.
A score of 0.82 or more is added; 0.6 to 0.82 waits in Library › To check; lower is skipped and searched again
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
2. **Match.** Each new song is matched (above). Matches are remembered; unsure ones wait for you in Library › To check.
3. **Add.** Missing likes and playlist songs are added on the other side, and missing playlists
   are made (private). Nothing is removed.

Home shows the run live (what it is doing, how many of how many, time left) and, when
something is left for later, a Waiting list with what is left and which route it takes. Spotify always uses its official API. YouTube Music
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
and press **Sign in on my Mac** in Settings. A Chrome window opens on the home computer, in the
relay's own Chrome profile; sign in to YouTube Music there and it closes by itself. The sign-in
stays on the home computer (`session.json`, mode 600) and never reaches the server: the relay adds
it to each request. The relay refreshes it every 10 minutes (`musicsync relay` on the server, or
its timer) and reloads YouTube Music in the background every 6 hours, so it lasts. If it ever
drops, Settings says "sign-in needed" and the same button opens the window again.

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

Font: Instrument Sans, SIL Open Font License (`src/musicsync/static/fonts`).

## License

MIT

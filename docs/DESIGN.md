# Design

Who: one person per install (the owner of the Spotify and Google accounts), on a phone and on a
laptop. The first visit is Setup; after that, a glance at Home and the odd Review.

## Family look

musicsync shares a design language with its maintainer's other self-hosted apps (a stock
screener, a song mixer, a trip planner, a family tree). Shared, so they feel like one family:

- One accent per app, light and dark both designed from tokens, `color-scheme` set.
- A display serif for the app name and page titles; a plain sans for every control, status and
  piece of information. Digits even-width.
- Sticky top bar with the name left and sections right on wide screens; on phones the sections
  move to a bottom tab bar (icon + one word, 44 px+), the name stays on top.
- Framed panels (1 px line, 12 px radius) with a header bar; numbers as shared-border tiles.
- Pill buttons, 44 px: main = filled accent (one per screen), other = neutral outline with an
  accent icon, small = text + accent icon, removing = red outline that names what it removes.
- Status = soft tinted tag, never boxed or pressable. Information = small muted text.
- Lists are slim rows; rows that open something end in ›.
- Few words: titles 1 or 2 words, help as one muted line or behind a tap. "–" for missing numbers.
- Every time shows its zone.

Own to musicsync: accent green (#0d7a5f light, #3ddc97 dark); Spotify green and YouTube red only
as small service dots; Instrument Serif + Instrument Sans, bundled (no font requests elsewhere).

## Parts (static/app.css, templates/icons.html)
`.panel` `.ph` `.pb`, `.tiles`, `.rows` (`.links` for rows that open), `.tag` (`.ok` `.bad`
`.warn`), `.btn` (`.main` `.small` `.danger`), `.toggle` + `.switch`, `.seg` view bar,
`.steps` (numbered, ✓ when done), `.copy` (value + Copy button). One icon set in icons.html.

Added in the Dec 2026 polish pass:
- **Quiet panels.** The panel header has no rule under it; rows are split by hairlines inset 20 px
  from both edges (`li + li::before`), so panels read as one calm block. Light theme panels carry
  a soft `--lift` shadow; dark has none.
- **Cover art** `art(src, label, cls)` macro in icons.html: fixed square (44 px; `.sm` 40, `.lg` 52,
  `.round` for artists), `loading="lazy"`, sizes from classes only (CSP: no inline styles). The
  label's first letter sits underneath, so a missing or broken picture (app.js drops it) shows the
  letter on a soft tile. Pictures come from `tracks.extra.image` (Spotify album art, YouTube
  thumbnails); `cover` filter only lets `https:` and `data:image/` through.
- `.badge`: art with the service dot on its corner (recently played, review).
- `.covers`: overlapping covers. Home: a fanned stack of the 3 newest liked covers above each
  side's count. Playlists: Spotify cover in front, YouTube behind; a side still to make shows a
  dashed ghost tile. Playlist covers come from the newest snapshot's first song with a picture.
- `.mark`: round status icon before a run row (✓ done, eye preview, × failed, clock partial or
  running); on phones the run's tag is visually hidden and the mark carries the status.
- `.hint`: one muted line with an info icon instead of a tinted note box for plain information.
- `.empty-state`: icon, short title, one line, and the next action when there is one.
- `.flow` stepper (How sync works): nodes joined by a line; across on wide screens, down on
  phones (no squeezed labels). The Mac node shows its state as a tag: signed in / sign-in needed /
  offline.
- `.facts`: short icon + text lines in a two-column grid (one column on phones).
- `.bar`: a `<progress>` per row for values against the week's top (Stats, This week).
- Live sync line `.live`: pulsing dot, phase + detail, slim bar with a slow sheen; no total yet =
  indeterminate sweep. All motion sits in `prefers-reduced-motion: no-preference`; with reduce,
  nothing moves. Page changes cross-fade (view transitions, 120 ms).
- Page titles 44 px serif on wide screens, 36 px on phones; stat numbers 34 px (Home 60 px).
- Playlists use two columns of rows from 980 px.

Added for the Stats page (Dec 2026):
- **Column chart** `columns(chart, first)` in templates/charts.html, numbers from `stats.columns()`:
  server-drawn SVG with x in % and y in px, so text stays sharp at any width and nothing needs an
  inline style. One colour (accent), two hairlines, a round axis top. `thick` (7 or so columns)
  writes the value on each column instead of an axis.
- `.tip` readout: pointer, tap and arrow keys show the value first, then what it is; it sits beside
  the column, the others fade. `.nums`: the same values as a table behind "Numbers", on every chart.
- `bars()`: picture, name, bar against the longest, count. `.years`: a card per year.
- `.move`: ▲▼ and places against the longer Spotify list, nothing when it is not on
  it (the list has 20 places: missing from it is not "new").
- `.more`: lists start short (5 rows), the rest behind "6 to 20".
- `.tiles.notes`: a number with what it covers under it. `.foot`: one muted line with what is
  counted and what is left out. Side by side panels stretch to one bottom edge (`.cols.even`).

Screenshots always come from `scripts/seed_demo.py` data
(made-up gradient covers as data: URLs; `relay` and `running` args add the Mac route and a sync in
progress), never the live site.

## Screens
- Home: before setup, two rows (Spotify, YouTube Music) and Start setup. After: likes on both
  sides, one main action (Preview sync before the first real sync, then Sync now), runs list.
- Setup: one panel per service, numbered steps with copy fields and direct links; a step gets a
  ✓ from the server once done. Connected services fold their steps away. Saved keys are shown
  masked with Replace; never echoed back.

- Stats: totals, then taste (likes per month, each year's artists, most liked artists, release
  years), Spotify's top lists, then logged listening. What is counted, in `stats.py`: a song on both
  services once; only likes the person made in anything dated; a library moved in on one day is
  left out and named; hours and weekdays from exact-time plays, hours after 7 days with plays, weekdays after 28 days of logging; this week
  against last only for services logged through both. Every
  number says its service and its period. No claim the log is too short for.

## Checks
`ux-check.json` + `scripts/deploy.sh` (390, 1024, 1440 px; dark and light).

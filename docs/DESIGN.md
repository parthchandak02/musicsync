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

## Screens
- Home: before setup, two rows (Spotify, YouTube Music) and Start setup. After: likes on both
  sides, one main action (Preview sync before the first real sync, then Sync now), runs list.
- Setup: one panel per service, numbered steps with copy fields and direct links; a step gets a
  ✓ from the server once done. Connected services fold their steps away. Saved keys are shown
  masked with Replace; never echoed back.

## Checks
`ux-check.json` + `scripts/deploy.sh` (390, 1024, 1440 px; dark and light).

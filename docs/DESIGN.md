# Design

Who: one person per install (the owner of the Spotify and Google accounts), on a phone and on a
laptop. The first visit is the guided setup; after that, a glance at Home, a read through Stats,
now and then a song to check.

## The idea

Music first. The covers in the person's own library are the colour of the site; everything else
is near-black (or white), bold type and space. Learned from Spotify, Apple Music, YouTube Music,
Last.fm and stats.fm: dark first, large covers, few lines and boxes, one accent, headlines that say
something. Nothing copied from them: no logos, no brand type, their colours only on the two discs of setup and empty pages.

- **Three places and a gear.** Home, Stats, Library; Settings behind the gear. Songs to check live
  inside Library, with a number on its tab and a prompt on Home only while some wait. Sync history is
  on Home. Old addresses (`/playlists`, `/review`, `/setup`) lead to the new ones.
- **One main action per page**, filled. Everything else is an outline or a text button.
- **Headlines carry the finding** ("49 new songs in the last 6 months"), the line beside them says
  what was counted.
- Few words. Titles 1 to 4 words, help behind a tap. "–" for a missing number. Every time shows
  its zone.

## Look (static/app.css)

- Tokens at the top of the file, dark and light both chosen by hand. Accent: mint `#3ddc97` on dark,
  `#0b7a56` on light. Which service: a small neutral letter, S or Y (`.svc`), so it never
  reads as a status. Spotify green and YouTube red only on the two discs (`twin`).
- One typeface, Instrument Sans, bundled. Titles bold and tight (-0.045em), 38 to 68 px; sections
  24 to 32 px; text 16 px; nothing under 12 px. Even-width digits only where numbers line up.
- Space separates, not lines: 48 px between sections on phones, 64 on wide screens. A surface
  (`--surf`, 14 px radius) means "press me" or "this is a form", never decoration.
- **Colour from the covers** (`glow` in icons.html): the page's first three covers, blurred by CSS
  behind the top. No canvas, no colour maths, no picture means no colour. Text on it uses `--on-glow`,
  which passes 4.5:1 even when every cover is pure white or pure black.
- Covers are square with 8 px corners, people are round. The first letter sits underneath, so a
  missing or broken picture shows the letter (`art`). A playlist shows four covers (`mosaic`).
- The top bar's blur sits on `::before`. On the bar itself it would trap the fixed phone tabs inside it.

## Parts

`.btn` (`.main` `.small` `.danger`), `.tag` (`.ok` `.bad` `.warn`, never pressable), `.note` (what
went wrong and what to do; the raw text small under it), `.mark` (round icon before a row), `.rows`
(`.links` open something and end in ›), `.fold` (a row that opens), `.prompt` (one thing that wants
attention), `.shelf` (covers: scrolls sideways on phones, six across on wide), `.seg` (view bar),
`.toggle`, `.copy` (value + Copy), `.empty-state`, `.live` (running sync). One icon set, icons.html.

The CSP allows no inline styles and no inline scripts: bars are `<progress>`, charts are SVG with
x in % and y in px. Outside requests: cover pictures only.

## Screens

- **Home**: says how things are in two words (In step, Syncing, Catching up, The last sync stopped,
  Finish connecting), the newest covers beside it on wide screens, one main action. A
  failed sync leads with the button that fixes it (`guide.fix`), Try again second. Then songs to check, what is
  waiting, new songs, artists on repeat, recent syncs. Nothing connected yet: straight to setup.
- **Stats**: the time range (4 weeks, 6 months, all time) stays in view over the parts it changes: top
  artists, songs, what you liked. It leaves with them. Then All time (year by year, release years) and
  the plays, which say their own period. Changing the range swaps the page in place. How things are
  counted sits under Numbers.
- **Run**: the title is the result ("Added 15 likes and 7 playlist songs"), then what to do next, then
  the changes; totals last, zeros left out.
- **Library**: playlists as covers with a switch each, those with something to add first; To check as cards, one choice each, no reload.
- **Settings**: a short row per connection and extra; details open in place.
- **Setup** (`guide.py`, `setup.html`): one task per screen, three bars for progress. Left: what to
  do, one main button. Right (between the two on phones): the other site's form, numbered, each value with
  Copy. A button of the other site is a dashed tag after the word Press, so it can't be taken for ours.
  Keys are checked the moment they are pasted, errors say what to do in plain words and nothing typed
  is lost. Google's approval is noticed by itself. It resumes on any device. Extras come after the
  first sync, in Settings.

What Stats counts, in `stats.py`: a song on both services once; only likes the person made in
anything dated; a library moved in on one day is left out and named; hours and weekdays from
exact-time plays, hours after 7 days with plays, weekdays after 28 days of logging; this week
against last only for services logged through both. Every number says its service and its period.
No claim the log is too short for.

## Charts (templates/charts.html)

`columns()`: server-drawn, two hairlines, a round top; with 7 or so columns the value is
written on each instead of an axis. Pointer, tap and arrow keys read one column (`.tip`), the others
fade. Plays per day stacks the services (mint, grey) with a legend, the last 7 days brighter. `.nums`: the same values as a table on every chart. `bars()`: picture, name, bar, count.
`.move`: places up or down against the longer Spotify list; nothing when it is not on that list (20
places long: missing from it is not "new").

## Motion

Page changes cross-fade in 160 ms, folds fade in, the running bar sweeps when there is no total.
All of it sits in `prefers-reduced-motion: no-preference`.

## Checks

`ux-check.json` + `scripts/deploy.sh` (390, 1024, 1440 px; dark and light). Screenshots come from
`scripts/seed_demo.py` (made-up data, gradient covers as data: URLs), never the live site. Its modes
cover every state: `setup`, `fresh`, `preview`, `full`, `failed`, `off`, plus `relay` and `running`.

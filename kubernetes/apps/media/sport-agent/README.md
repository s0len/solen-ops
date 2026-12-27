# sport-agent

Makes an **episode card** for every new sport file and a **season poster** for every event, and uploads them to
tvsportsdb, where Plex reads them. It is the sport sibling of `media/card-agent`: same image, same engine, but its own
pod, PVC, Hermes login, memory and review prompt.

- **worker** (`card-agent/engine/sport/worker.py`, uid 568): every 5 minutes lists `/data/media/sport`, finds each
  file's episode in tvsportsdb, renders up to five candidates and delivers the reviewer's pick.
- **hermes**: a cron job every 10 minutes, woken only when candidates wait. It has no NAS, cluster token or secrets.

## Rules (owner, 2026-12-25)

- **No spoilers.** No score, standings, podium, trophy or celebration on a card. Shows after a race take stills from an
  earlier session of the same weekend.
- **Posters follow the picked concept**, like the cards. In the racing series a round honours the winner of the round
  before ("ROUND 07 WINNER"), round 1 the last race of the season before. The last race of a weekend counts, and a
  cancelled round is skipped. Knockout rounds in football, NFL, NHL and NBA honour the reigning champion.
- **Posters made by hand** go in `sport-engine/approved/<show slug>/<round>.jpg` (`approved/motogp-2026/06.jpg`), or `show.jpg` for the show itself. The
  worker uploads them and moves them to `approved/uploaded`, or to `approved/kept-existing` when the place already has
  other art.
- **Existing art.** Only empty slots, TheSportsDB images and the "AWAITING IMAGE" placeholders are filled. All other
  art stays; the row is read again right before every upload.
- FIFA World Cup 2026 is ignored (`SPORT_IGNORE_SHOWS`).
- `sport-engine/old-art.json` lists the urls of earlier art that the owner wants in the new look (yes given 2026-12-27).
  Only those exact urls are replaced, so art added later is safe. A copy goes to `sport-engine/replaced/<show slug>/`.
  Show posters are never replaced this way.
- `sport-engine/dates.json` (`{"<episode id>": ["<stored date>", "<right date>"]}`) corrects dates that tvsportsdb has wrong
  until its sync is fixed. An entry stops counting once the stored date changes.
- `sport-engine/plex-old.json` lists pictures that were uploaded and locked inside Plex before the agent existed (Formula E and
  Champions League 2025-26). They give way to the new card. Any other picture chosen by hand in Plex stays.
- `sport-engine/never-make.json` (`{"<episode id>": "<title>"}`) lists tvsportsdb rows that will be removed. They get no
  card. An upload locks its row, and the tvsportsdb sync never renumbers or removes a season with a locked row.

## Going live

`SPORT_LIVE` in `app/helmrelease.yaml` lists the families that upload (`formula-1,motogp`, or `all`). Every other family
only writes to `Granska-kort/sport/<family>/{kort,posters}`. When a family goes live, the shadow pictures still in that
folder are uploaded; one you deleted is held instead.

## Pace

The reviewer's ChatGPT quota is shared with `card-agent` and `alert-agent`. The first backfill night used all of it, and
all three stopped. Files older than 3 days (`SPORT_NEW_FILE_DAYS`) and posters are therefore limited to
`SPORT_BACKFILL_PER_HOUR` (10). New files are not limited and go first, then posters, then old files. "Codex provider quota exhausted" in `/opt/data/cron/output`
means the quota is out; the line says when it is back.

While the file `sport-engine/agent/manual-review` exists, old files and posters go to `/exchange/manual/pending` instead,
without the limit and without Hermes. Whoever reviews writes `/exchange/manual/decisions/<job>.json` in the `cardctl`
format. When the file is removed, the jobs left there go to Hermes.

## Seasons without files

This season's shows (this year or later, or the newest season of a series when it began last year) get round posters also
when nothing is on disk. A round that honours a winner waits until that race is decided. Older seasons get posters only
when their files are on disk. `tributes` in a `sport.json` maps slug patterns to their own league when one recipe serves
several, or to `null` for no winner. Episode cards are only made for files.

## How an image is uploaded

As the web editor does it: `POST /media/upload` with the numeric row id, then `PUT url_poster` on the row. Only the PUT
writes a revision (so it can be reverted) and locks the field against the sync. The lock stays on shows and episodes: the sync
puts its own poster on an unlocked show. On seasons it is removed again, because a locked season is never pruned when a calendar changes, and the sync sets no season posters.

API keys on tvsportsdb only raise the rate limit and give no role, so the agent logs in as its own editor user
(`HERMES_USER`, `HERMES_PASS` in the 1Password item `tvsportsdb`, no 2FA). Afterwards it refreshes the season in Plex with `force=1`: refreshing only the episode keeps the old picture. Plex ignores a second refresh of the same season within about a minute, so the worker compares the picture in Plex with the uploaded one and asks again until they match (`plex: shown` in the state).

Season rows get renumbered to other events (F1 round 23 went from Qatar to Abu Dhabi). The agent remembers which event
a poster was made for and makes a new one when the row changes. A file whose title differs from its row is never carded.

## Winners

From TheSportsDB (`engine/sport/tribute.py`): the last edition is found by event name, then by venue, up to three years
back. The show's own year is never read. Double-headers match race by race. Each family says how a winner is chosen.

## Held items

`SportAgentItemHeld` goes to Pushover when no candidate passes after three rounds or a render fails three times. Look in
`/exchange/done/<job>`, then either publish the recipe again (releases the family's held items) or deliver one by hand in
the worker container:

`mv /exchange/done/<job> /exchange/pending/<job> && cardctl decide <job> --pick N --why "..."`

## Where to look

`/posters/_maker/sport-engine/agent/`: `status.json`, `held.json`, `waiting.json`, `recent.json`, `missing-assets.json`
(badges and flags a hook lacks) and `uncovered.json` (shows with no recipe, and files whose episode tvsportsdb has no
row for: those wait quietly as `no_row` and are checked again every hour). `touch run-now` starts a cycle.
A file `redo` there with lines like `snooker-uk-championship S2026E00` makes delivered or held pictures again; the new one
replaces ours after review.

## The login

Its own login, never shared with another pod:

```sh
kubectl -n media exec -it deploy/sport-agent -c hermes -- /command/s6-setuidgid hermes hermes auth add openai-codex
```

## Changing things

- **A look:** publish from the workstation, no commit needed; see "Sport recipes" in `card-agent/engine/RECIPES.md`.
- **The engine:** commit; `Card Agent Image` builds it; bump the tag in both `card-agent` and `sport-agent`.
- **The review prompt:** `app/resources/hermes-review-prompt.md`; the job is recreated on the next pod start.

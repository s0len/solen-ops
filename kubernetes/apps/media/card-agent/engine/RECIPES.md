# Card recipes: what the workstation gives the card agent

The card agent (`media/card-agent`, README next to this folder) renders a card for every new episode of a show
that has a **published recipe**. The workstation makes the look; the agent only repeats it. If a show has no
recipe, the agent makes nothing for it and lists it in `agent/new-shows.json`. It never fetches MediUX cards.

Paths on the workstation (the cluster mounts the NAS at the same paths):

| What | Where |
| --- | --- |
| Engine home | `/mnt/truenas/data/posters/_maker/cards-engine/` |
| Published recipes | `…/cards-engine/recipes/<slug>/` |
| Shared fonts | `…/cards-engine/fonts/` (`~/.local/share/cl2k-poster-tools/cards/fonts` points here) |
| LaMa model | `…/cards-engine/models/big-lama.pt` |
| Agent status | `…/cards-engine/agent/` (`status.json`, `held.json`, `waiting.json`, `new-shows.json`, `recent.json`) |
| Engine code | `kubernetes/apps/media/card-agent/engine/` in solen-ops; the toolkit `$T=~/.local/share/cl2k-poster-tools/cards` links to it |

## Adding a new show

1. Make the show in a run dir as always (`$T/BRIEF.md`, or `$T/REDESIGN_BRIEF.md` for a concept-first look),
   until the owner approves the look and the cards are delivered.
2. Write `agent.json` in the show dir (fields below). The one decision that matters is `title_source`.
3. Publish and check:

   ```sh
   uv run --project $T python $T/recipe.py publish ~/.cache/cl2k-poster-runs/<run>/shows/<slug>
   ```

   `publish` copies the recipe to the NAS and then runs `check`: it renders a made-up next episode (`SxxE9yy`)
   from the show's last file exactly as the agent will. `OK` means the agent can take the show. Look at the
   card with `recipe.py check <slug> --out /tmp/x` if you changed anything big.
4. `touch /mnt/truenas/data/posters/_maker/cards-engine/agent/run-now` to make the agent look within a minute.

Re-publishing replaces the recipe (the old one goes to `recipes/.replaced/`) and releases every episode the
agent held for that show, so they are tried again with the new recipe.

## What a recipe holds

`publish` copies these from the show dir; nothing else is needed:

- `show.json`: `slug`, `title`, `year`, `ids` (tmdb/tvdb/imdb as in the card file names), `name_prefix`
  (the card file name before ` - SxxEyy.jpg`), `library`, `lang`, `logo`, `poster`, `episodes`. The agent
  finds a show by any of its ids, and reads Plex titles through an episode `rk`.
- `style.json` and, if used, `render_hook.py` with `render(img, ep, style, show, show_dir)`.
- `picks.json` (hooks may read it), `REPORT.md`, `fonts/` (show-only fonts), and every file or folder
  `render_hook.py` or `style.json` names in quotes (`'dove.png'`, `'data'`, …).

Hooks must work for an episode they have never seen: `ep` has only `s`, `e`, `code`, `title`, `generic`,
`file`, `duration_ms`. A hook that needs per-episode data (a quote, a place) cannot run unattended: set
`"auto": false`. Hooks may write files in `show_dir`; in the cluster that is a scratch copy.

## agent.json

| Field | Default | Meaning |
| --- | --- | --- |
| `title_source` | `plex` | `sonarr`: English Sonarr title. `plex`: Plex's title (Swedish library). Owner's rule: adult shows English unless Swedish speech; kids shows Swedish. |
| `auto` | `true` | `false` holds every new episode for the workstation; say why in `auto_reason`. |
| `titleframes` | `null` | `{"seasons": [2, 3], "from": 0, "to": 420, "min_score": 86, "langs": ["sv", "en"]}`: in these seasons, first look for the show's own on-screen title (EasyOCR) and offer it as a candidate. |
| `frames` | `{"n": 16, "lo": 0.06, "hi": 0.75}` | where in the episode stills are taken. |
| `candidates` | `3` | stills rendered per round for the reviewer. |
| `untitled_days` | none | a title still `TBA` after this many days renders as a generic title (the show logo or name). For shows whose episodes never get titles, such as reality TV. Keep it below 21, when the agent holds instead. |
| `channel_logo` | `auto` | `off` skips the svt/TV4 logo removal (use only if it ever paints out something real). |
| `notes` | `""` | one or two lines the reviewer reads, e.g. "the title goes left; pick stills with calm space on the left". |

## Reading what the agent left for you

- `held.json`: episodes a person must handle, with the reason (title still TBA after 21 days and no `untitled_days`, the reviewer
  held it, the render failed three times, the show is `auto: false`). Fix the recipe and re-publish, or make
  the card by hand and deliver it with `deliver_cards.py`; the agent counts any card in the artwork folder as done.
- `new-shows.json`: shows with new episodes and no recipe, MediUX shows included: candidates for a new recipe.
- `waiting.json`: episodes waiting for a title, a Plex scan or a file. Nothing to do unless one is old.
- `untitled.json`: cards made without a real title that the agent re-renders once Sonarr or Plex has one. If the
  reviewer turns the new card down, the old card stays (`refused_title`) until the title changes again.

## Changing the engine

`cardlib.py`, `render.py`, `frames.py`, `picks.py`, `titlescan.py`, `fonts.py`, `sheet.py`, `job.py`,
`recipe.py`, `bug.py`, `titles.py` are shared with the cluster. Hooks import `render` and `cardlib`, so keep
their functions' names and arguments. Commit and push; CI builds the image and the tag in
`app/helmrelease.yaml` is bumped. Workstation-only tools (`deliver_cards.py`, `replace_cards.py`, …) stay in `$T`.

## Sport recipes

`media/sport-agent` reads `_maker/sport-engine/`: `kit/` (shared `sportkit.py` and `assets/`), `recipes/<family>/` and
`placeholders.json` (md5 of images that may be replaced). Publish with:

```sh
python3 kubernetes/apps/media/card-agent/engine/sport/publish.py kit KIT_DIR
python3 kubernetes/apps/media/card-agent/engine/sport/publish.py recipe FAMILY_DIR
```

One recipe covers a family in every year. It holds `sport.json`, `style.json` (`plugin`, `poster_plugin`), the two hooks
and their assets. Every job renders in a fresh process.

- Card: `render(img, ep, style, show, show_dir)` returns 1920x1080. `ep` also has `date`, `summary` and `season`.
- Poster: `render_poster(stills, season, style, show, show_dir)` returns 1000x1500. `season` also has `episodes` and
  `tribute`: null or `year, winner, team, country, number, detail, images` (`number` is always null today). `stills` may be empty.
- Optional `missing(item, show, show_dir)` returns the assets the hook lacks, listed for a person.

`sport.json`:

| Field | Meaning |
| --- | --- |
| `match` | full-match regexes on the tvsportsdb show slug |
| `skip` | files that never get a card, such as a wrong recording: `["indycar-series-2026 S16E02"]` |
| `tribute` | `{"league": TheSportsDB id, "winner": "race"}`: the winner of the round before, `year` is then "ROUND 07" (round 1: "2025 FINALE"). Or `{"league", "winner": "champion", "rounds": regex}`: the club that won last season's final, only on rounds whose title matches. `series_champion` is the same for a best-of-seven final (NHL, NBA). Leave out when posters honour nobody |
| `frames`, `poster_frames` | `{"n", "lo", "hi"}`: where stills are taken; keep `hi` away from the finish |
| `posters` | `false` makes only cards for the family |
| `poster_source` | regex on the episode title: a poster without a tribute takes its still from that file of the event, and waits until one is on disk |
| `sessions` | `[{"match": regex on the episode title, "lo", "hi", "source", "stills", "candidates"}]`, first hit wins. `source` is a regex: stills come from an earlier session that matches it. `"stills": false` renders without a still |
| `candidates`, `channel_logo`, `notes` | as in `agent.json`; `channel_logo` is `off` by default |

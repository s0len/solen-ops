# card-agent

Makes an episode title card for every new episode, in the look the show's earlier cards already have.
One pod in `media`, two containers:

- **worker** (`engine/worker.py`, uid 568): every 30 minutes asks Sonarr what was imported, decides per episode
  what to do, renders up to three candidate cards with the show's recipe, and delivers the one the reviewer
  picks. It holds the Sonarr, Plex and Poster Flow credentials and is the only container with the NAS mounted.
- **hermes** (Hermes Agent on the ChatGPT seat, model `gpt-6-astra`, the only one on the seat that sees images
  natively): a cron job every 30 minutes whose pre-script (`cardctl gate`) wakes the model only when candidates
  wait. The model looks at the earlier cards and the candidates and records one decision per job with
  `cardctl decide`. It has no cluster token, no NAS, no secrets; its tools are `terminal` and `vision`.

They share one PVC: Hermes owns it (its login is at the root), the worker sees `exchange/` and `worker/` only.

## What happens to a new episode

| The show has | Result |
| --- | --- |
| a recipe in `/posters/_maker/cards-engine/recipes/` | rendered in that look, reviewed, delivered |
| MediUX cards and no recipe | fetched from MediUX when `title_cards.yaml` has the episode, else it waits |
| neither | listed in `cards-engine/agent/new-shows.json` for the workstation |

A recipe always wins: a show we gave our own look never gets MediUX cards again, and MediUX never overwrites
anything. An episode whose title is still `TBA` waits (21 days at most, then it is held for a person), unless the
recipe sets `untitled_days`: then it gets the show's generic card after that many days.

A card made without a real title (`TBA`, `Avsnitt 5`, the show logo) is watched: as soon as Sonarr or Plex has a
real title, the agent renders the episode again, Hermes reviews it, and the new card replaces the old one under the
same file name. A card counts as untitled only when both the card manifest and the recipe's `show.json` say so.
A held episode whose title was the problem is released the same way. Plex titles are matched by the TVDB episode
id, not the Plex number, because a few shows (Love is Blind Sverige S03, PAW Patrol) number episodes differently.
Swedish TV stills get their channel logo (svt, TV4) painted out with LaMa, as the existing sets were.

## Modes

`CARDS_MODE` on the worker:

- `shadow` (start here): chosen cards go to `/posters/_maker/Granska-kort/nya-avsnitt/` only. Delete any card
  you don't want there.
- `live`: cards go into `Solen-artwork/cards`, are logged in `Solen-artwork-claude-cards.json`, and the worker
  starts Poster Flow's **Sync to Drive** for Solen Artwork. Poster Flow's next workflow places and uploads them.
  On the switch, every shadow card still in `nya-avsnitt` is delivered; one you deleted is held instead.

## Nightly IDarr

In `live` mode the worker runs IDarr and then **Sync to Drive** for Solen Posters (target 0) and Solen Artwork
(target 1) once a night at `CARDS_IDARR_AT` (00:40, before Poster Flow's 01:12 workflow). IDarr matches files by
title and year and can rewrite a file's ids to another show (Monster (2022) became Monster High once). The worker
diffs each run by inode: a file whose existing ids changed is renamed back and its title is added to IDarr's
Ignored Titles before the sync. The result is in `cards-engine/agent/idarr.json`. If you are running IDarr
yourself at that time, it tries again 15 minutes later. `CARDS_IDARR_NIGHTLY: "0"` turns it off.

## Held episodes

An episode is held when the reviewer finds no good still after three rounds, flags the still as belonging to
another show or episode, or the worker cannot render it. It then gets no card until a person acts, and
`CardAgentEpisodeHeld` goes to Pushover (not to the alert agent) with the show, the episode and the reason. Open
the last round in `/exchange/done/<job>` (only the last one is kept) and either:

- deliver a candidate: in the worker container,
  `mv /exchange/done/<job> /exchange/pending/<job> && cardctl decide <job> --pick N --why "..."`. The worker
  delivers it and starts the Drive sync;
- or let the agent render it again: republish the show's recipe (`recipe.py publish`), which releases every
  held episode of that show. Fix the cause first when the episode file itself is wrong.

## Where to look

- `/posters/_maker/cards-engine/agent/`: `status.json`, `held.json` (needs a person), `waiting.json`,
  `new-shows.json`, `recent.json`. `touch run-now` there starts a cycle within a minute.
- `kubectl -n media logs deploy/card-agent -c worker`
- Hermes runs: `/opt/data/cron/output/` in the hermes container.
- Alerts: `CardAgentHeartbeatStale`, `CardAgentReviewStuck`, `CardAgentWorkerDown`, `CardAgentIdarrStale`,
  `CardAgentIdarrRelabel`, `CardAgentEpisodeHeld`.

## The login

The seat is logged in once with Hermes' device-code flow, as for the alert agent (runbook
`docs/agent-login.md` in the incidents repo). Sign in to chatgpt.com in the browser first, then run it as the
hermes user, or the gateway cannot read the credential:

```sh
kubectl -n media exec -it deploy/card-agent -c hermes -- /command/s6-setuidgid hermes hermes auth add openai-codex
kubectl -n media exec deploy/card-agent -c hermes -- /command/s6-setuidgid hermes hermes auth status openai-codex
```

It is its own login, separate from the alert agent's: two pods must never share one refresh token.
No restart is needed; the next review run uses it.

## Changing things

- **A show's look, a new show:** on the workstation, see `engine/RECIPES.md`. No commit needed.
- **The engine** (`engine/*.py`): commit; `Card Agent Image` builds `ghcr.io/s0len/card-agent:sha-<commit>`;
  bump the tag in `app/helmrelease.yaml`. The workstation runs the same files through symlinks, so test there first.
- **The review prompt or cron pins:** `app/resources/`; the bootstrap recreates a job whose prompt, script,
  schedule or pins differ, on the next pod start.
- **A Hermes bump:** change the `FROM` line, build, and run the config check before merging:

  ```sh
  podman run --rm -v "$PWD/app/resources:/opt/config-template:ro" -v "$PWD/smoke:/smoke:ro" <image> \
    bash -c 'API_SERVER_KEY=disabled bash /opt/config-template/hermes-init.sh && /opt/hermes/.venv/bin/python /smoke/check_config.py'
  ```

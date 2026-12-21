# NZRT-Activity-Dashboard

https://status.nzrtnetwork.com

Single-page activity board aggregating NZRT sources into one live timeline.

## How it works

```
aggregator.py  ──pulls feeds──►  activity.json  ──SSH push──►  status.nzrtnetwork.com  ◄──fetched every 60s──  index.html
```

- **Source:** `RPO-APP\RPO-nad` (repo `000NAD`)
- **aggregator.py** runs on SYS (Task Scheduler `\NZT\NZT-activity-feed`), writes `activity.json` and pushes it to the status site over SSH.
- **index.html** is self-contained; one same-origin fetch of `activity.json`, filterable timeline.

## Set up

Copy `.env.example` to `.env` and fill it in. `.env` is never committed.

## Sources

| Source | Feed |
|--------|------|
| WOR | `/wp-json/wp/v2/posts` + `/pages` — main site + pei, aca, ics, ite, ncs |
| FLA | `/public/api/discussions` |
| DOL | agenda RSS + REST ticket backfill |
| GIT | `gh` CLI — commits from the 5 most-recently-pushed `NZRTnetwork` repos, private repos included (000OBS, 000LLM) |
| OBS | Obsidian vault `*.md` mtime scan |
| CLA | Claude Code session transcripts |
| NCL | Activity OCS API |

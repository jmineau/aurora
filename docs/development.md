# Development

The code is at [github.com/opennight/opennight](https://github.com/opennight/opennight).
[`AGENTS.md`](https://github.com/opennight/opennight/blob/main/AGENTS.md) in the
repository is the detailed map: the module layout, the layer rules, the
conventions, and how each channel and the scoring core fit together. Read it
before changing the code.

If you use a coding agent, point its own local instruction file at `AGENTS.md`
(for Claude Code, a `CLAUDE.local.md` containing the line `@AGENTS.md`).

## Set up

```bash
git clone https://github.com/opennight/opennight
cd opennight
uv sync                    # the server and the dev tools
uv run pre-commit install  # once: lint and format on every commit
```

## Everyday commands

```bash
uv run just test           # the tests (offline), in parallel
uv run just quality-check  # lint, type check, import contracts and tests, as CI runs them
uv run just format         # fix lint and format
uv run just docs           # build this site into docs/_build/html
uv run just docs-serve     # serve it at http://127.0.0.1:8001, rebuilding on save
uv run just                # list the rest
```

The tests never touch the network: the real HTTP transport raises, and
upstream APIs are stubbed with `httpx.MockTransport`. Never send to a real
inReach from development or tests; each delivered message costs its owner.

## Running a second copy

To try a change without disturbing a running service, start another copy on a
spare port with a throwaway database. With no `.env` it is collect-only:

```bash
HOST=127.0.0.1 PORT=8765 DATABASE_URL=sqlite:////tmp/opennight-dev.db uv run opennight serve
```

Each cold start costs about 400 Open-Meteo calls for the map grid.

A copy started from the service's own checkout shares its `data/` folder, and
with it `data/grid_kept.json`: the copy starts with the map the service kept
when it last stopped, and as it stops it writes its own there, which the
service would show until its first build if it restarts within the hour.
Delete the file after stopping the copy, or start the copy from another
checkout.

## The rules that keep it extensible

- **The scoring core does no I/O.** `score.py`, `geometry.py` and the factor
  conversions never import FastAPI, Twilio or the database. A new data source
  is one module under `factors/` exposing `async fetch_*()`.
- **One delivery seam.** A new channel is one `Notifier` class registered in
  `channels/__init__.py`; nothing else changes.
- **Public code never imports the database**, so no subscriber data can reach
  the dashboard. An import-linter contract and the tests enforce it.
- **Live checks and the historical backfill build the same inputs.** Change
  one, change the other; a test holds them together.

## These docs

The site is built with Sphinx and MyST Markdown from the `docs/` folder and
published to GitHub Pages by the Documentation workflow on every push to
`main`. Pull requests build it too, and a warning fails the build.

## Plans

```{toctree}
:maxdepth: 1

/service-design
/roadmap
```

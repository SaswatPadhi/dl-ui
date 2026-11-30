# dl-ui

A small self-hosted web UI that queues downloads for **yt-dlp**, **gallery-dl** and **curl**, optionally through saved **proxy profiles** (SOCKS5/SOCKS5h/HTTP). It's built to run unattended in Docker on a home server.

> **Status:** early development. See [GOALS.md](GOALS.md) for progress and [docs/PLAN.md](docs/PLAN.md) for the design.

## Development

You need [uv](https://docs.astral.sh/uv/) and `curl`.

```sh
uv sync
DLUI_CONFIG_DIR=data/config DLUI_DOWNLOAD_DIR=data/downloads uv run dlui
# open http://localhost:8080

uv run pytest        # unit + integration tests (no internet needed)
uv run ruff check . && uv run ruff format --check .
```

## License

MIT

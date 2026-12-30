# OpenNight, a server for the night sky.  Build and run with docker compose: see docs/self-hosting.md.
# Multi-arch base (amd64 and arm64, so it builds on a Raspberry Pi as it is).
# Pinned to the uv that CI uses (pyproject.toml requires >=0.12); Dependabot moves it.
# Astral stopped the bookworm images at uv 0.9.30, hence trixie (Debian 13).
FROM ghcr.io/astral-sh/uv:0.13.14-python3.14-trixie-slim

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"

# Dependencies first, so editing the source does not reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

# The project is installed editable: the code finds its rasters and the fitted
# calibration in /app/data, which compose mounts from the host.
COPY src ./src
COPY data ./data
RUN uv sync --frozen --no-dev

# State (database, geocode cache, rasters) lives in /app/data.  World-writable
# so the container can run as whichever host user owns the mounted folder.
# The geocode cache is written to the working directory: point it into /app/data too.
RUN chmod 777 /app/data && ln -s /app/data/geocode_cache.pkl /app/geocode_cache.pkl
ENV HOST=0.0.0.0 PORT=8000 DATABASE_URL=sqlite:////app/data/aurora.db
EXPOSE 8000
HEALTHCHECK --interval=1m --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health', timeout=4)"

CMD ["opennight", "serve"]

# Aurora development tasks. CI runs these same recipes.

set positional-arguments

# Show available recipes
list:
    @just --list

# Install the project and dev tools into .venv
sync:
    uv sync

# Update uv.lock after changing dependencies
lock:
    uv lock

# Lint and check formatting (no changes)
lint:
    uv run ruff check
    uv run ruff format --check

# Fix lint and format the code
format:
    uv run ruff check --fix
    uv run ruff format

# Type check with pyrefly; errors already in pyrefly-baseline.json are not reported
type-check:
    uv run pyrefly check --baseline pyrefly-baseline.json

# Rewrite pyrefly-baseline.json after fixing type errors (only shrink it: do not baseline new ones)
type-baseline:
    uv run pyrefly check --baseline pyrefly-baseline.json --update-baseline

# Check the layer rules in pyproject.toml ([tool.importlinter])
imports:
    uv run lint-imports

# Run the tests in parallel (`-n 0` for serial); network and slow tests are skipped by pytest's own defaults
test *args:
    uv run pytest -n auto --maxprocesses=8 --dist worksteal "$@"

# Run the tests with coverage and list the 25 slowest
cov *args:
    just test --cov --durations=25 --cov-report=term "$@"

# Everything the Code Quality workflow checks, plus the tests
quality-check: lint type-check imports test

# Run every pre-commit hook on every file
pre-commit:
    uv run pre-commit run --all-files

# Build the Docker image as a self-hoster would (see docs/self-hosting.md)
docker-build:
    docker build -t aurora .

# Remove caches and coverage output
clean:
    rm -rf .pytest_cache .ruff_cache .pyrefly_cache .coverage coverage.xml htmlcov
    find . -path ./.venv -prune -o -type d -name __pycache__ -exec rm -rf {} +

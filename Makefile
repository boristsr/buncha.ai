# buncha.ai — dev task runner. Uses uv (https://docs.astral.sh/uv/).
# Run `make <target>` from the repo root. Bare `make` prints this help.

.DEFAULT_GOAL := help
.PHONY: help install sync lint fix typecheck tycheck test test-quick test-long check

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-11s\033[0m %s\n", $$1, $$2}'

sync: ## uv sync — create .venv, install the workspace + dev group
	@uv sync

lint: ## Ruff — lint the whole workspace (no formatting churn)
	@uv run ruff check .

fix: ## Ruff — lint + apply safe autofixes
	@uv run ruff check . --fix

typecheck: ## mypy — type-check all three packages
	@uv run mypy

tycheck: ## ty — fast type-check (Astral), same check surface as mypy
	@uv run ty check

test: ## Full suite — the gate before committing (~9.5 min)
	@uv run pytest

test-quick: ## Quick set (#354): the suite minus the `slow`-tagged files (~3.7 min)
	@uv run pytest -q -m "not slow"

test-long: ## Long set (#354): the `slow`-tagged files and tests (~5.7 min)
	@uv run pytest -q -m slow

check: lint typecheck tycheck test ## Full gate: lint + mypy + ty + tests
	@echo "✔ all checks passed"

# The GitHub repository is a mirror, not a second place to work (#418): `origin` stays Gitea, and the
# history that leaves this machine is the history reviewed here. **Only `main` and `dev`** are mirrored —
# feature branches stay on Gitea, and no `--prune` is used so a GitHub-only branch cannot be deleted by
# accident. **No tags** — a **release** tag is a deliberate act and this repository carries at least one
# stray tag (`clusterA-old`) that must not reach the mirror by accident.
#
# Do not read that as "mirroring builds nothing". Gitea runs no Actions runner, so the mirror is the
# only place `images.yml` can run, and #420 made it trigger on **two** things: a `v*` tag publishes a
# release, and a push to `dev` publishes the `dev` family (and `main` publishes `latest`) (`:dev`, `dev-<sha>`, `dev-<UTC stamp>Z`)
# for the code the deployed router is meant to be able to pull. So this target is what produces every
# `dev-*` tag in the registry — a mirror left behind means no image exists for current code at all,
# which is the measured failure in #653 (28 commits, 3 migrations, no build). See docs/deployment.md §5,
# which has said "the push that builds is `git push github <branch>`" all along.
#
# Cut a release with `git tag vX.Y.Z && git push github vX.Y.Z` — the tag has to reach the **mirror**,
# because a tag pushed only to `origin` builds nothing and says nothing about why.
mirror: ## Push main and dev to the GitHub mirror (#418)
	@git fetch origin
	@git push github origin/main:refs/heads/main origin/dev:refs/heads/dev

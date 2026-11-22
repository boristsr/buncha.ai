# LLM Router — dev task runner. Uses uv (https://docs.astral.sh/uv/).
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
# history that leaves this machine is the history reviewed here. **Branches only** — a release tag is a
# deliberate act, because pushing a tag is what triggers an image build, and this repository carries at
# least one stray tag (`clusterA-old`) that must not reach the mirror by accident. Cut a release with
# `git tag vX.Y.Z && git push github vX.Y.Z` — the tag has to reach the **mirror**, because Gitea runs no
# Actions runner, so a tag pushed only to `origin` builds nothing and says nothing about why.
mirror: ## Push every branch to the GitHub mirror (#418)
	@git push github --all --prune

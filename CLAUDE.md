# Agentic QA: project rules

## Git identity (always)

- Always commit and push as the GitHub user `masorg`.
  - `user.name` = `masorg`
  - `user.email` = `masorg@users.noreply.github.com`
- Before the first commit in a clone, set both with `git config user.name` and `git config user.email` (repo-local). Check with `git config user.name` before committing.
- Remote is `https://github.com/masorg/blueprint-agenticqa.git`. Commit and push to it. Do not commit as any other identity.

## Python

- Python 3.12 or newer (`requires-python` in `pyproject.toml`). Local setup, run, and tests: `make setup`, `make run`, `make test`.

## Blueprint standard

- This repo follows https://github.com/cloudera-applied-ai/Cloudera-Blueprints-Standard. Keep the README sections and `METADATA.yaml` fields in line with that template, and keep deployment configs under `deploy/`.

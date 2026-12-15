# AGENTS.md

## Release (PyPI: masaki39-zotero-mcp)

1. Bump the version in both `pyproject.toml` and `__version__` in `src/zotero_mcp/__init__.py`, then run `uv lock`.
2. Commit the change.
3. Clear old artifacts and build: `rm -rf dist && uv build`
4. Publish: `uvx twine upload dist/*` (credentials come from `~/.pypirc`; never print or commit tokens).
5. Push `main`.

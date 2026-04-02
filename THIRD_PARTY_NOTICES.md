# Third-Party Notices

This repository contains original scripts that depend on external tools and libraries.

## Runtime dependencies

### twitter-cli

- Project: `twitter-cli`
- Upstream: https://github.com/jackwener/twitter-cli
- License: Apache-2.0
- Usage in this repository:
  - bookmark export
  - bookmark sync
  - bookmark archive helpers

The scripts in this repository import `twitter_cli` at runtime. They do not vendor its source code.

## External tools

### GitHub CLI

- Project: `gh`
- Upstream: https://github.com/cli/cli
- Usage in this repository:
  - optional token discovery via `gh auth token`

### Safari and Obsidian Web Clipper

- Usage in this repository:
  - macOS browser automation for manual bookmark clipping

These tools are invoked externally and are not bundled with this repository.

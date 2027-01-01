# xian-migration

[![CI](https://github.com/xian-technology/xian-migration/actions/workflows/validate.yml/badge.svg)](https://github.com/xian-technology/xian-migration/actions/workflows/validate.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

`xian-migration` rehearses, offline, the move of a legacy Xian chain (the CPython engine)
to a V2 application genesis using the current compiler. It recovers contract source, recompiles the
contracts, carries over state and nonces, and proves the result by replaying it.

Networks on the V2 runtime start from their own genesis and do not need this tool. The
output holds application genesis and metadata only, so it cannot start a consensus node.

## Overview

```mermaid
flowchart LR
  Export["exported_state.json of the legacy node"] --> Tool["xian-legacy-genesis"]
  Contracts["Contracts of xian-configs"] --> Tool
  Tool --> Genesis["genesis.json"]
  Tool --> Report["Report and recovered sources"]
  Genesis --> Replay["State replay check"]
```

- Legacy transforms live here. Genesis and state primitives come from
  [`xian-abci`](https://github.com/xian-technology/xian-abci), the compiler from
  [`xian-contracting`](https://github.com/xian-technology/xian-contracting), both at pinned
  revisions.
- The tool needs no node and no Docker service.

## Status

This optional utility is maintained independently of the fresh V2 launch. Passing validation does not settle the open decisions about frozen
streams and allowance readers, which the [migration guide](docs/MIGRATION.md) describes.
After a migration, keep the exact tool revision, lockfile, input hashes, report and operator
decisions for audit. An older rehearsal that targets V1 requires the original tool
revision and its lockfile. Recompile and rehearse every contract you want to carry
over to V2. A matching state root alone cannot establish compatible behavior.

## Quick Start

You need Python 3.14, [`uv`](https://docs.astral.sh/uv/) and a Rust toolchain, which builds
the pinned compiler and VM.

```bash
uv sync --locked --group dev
uv run --locked xian-legacy-genesis --help
```

A local rehearsal, with every input given explicitly:

```bash
uv run --locked xian-legacy-genesis \
  --export /path/to/exported_state.json \
  --export-sha256 <expected-sha256> \
  --chain-id xian-migration-local \
  --genesis-time 2026-11-01T00:00:00Z \
  --network local \
  --contracts-dir ../xian-configs/contracts \
  --runtime-features '{"zk": false}' \
  --output /path/to/rehearsal/genesis.json
```

Review the report and the recovered sources before you accept a migration.

## Configuration

- The runtime revisions are pinned in `pyproject.toml` and `uv.lock`, the revision of the
  configuration fixtures in `runtime-manifest.json`.
- The tests need that revision of `xian-configs` beside this repo, or its `contracts`
  directory in `XIAN_MIGRATION_CONTRACTS_DIR`. If your checkout differs, use a separate
  clone. Do not reset it.

## Principles

- **Explicit inputs.** The target bundle and network are never guessed.
- **No silent key moves.** A storage-binding collision needs a reviewed source override or an
  explicit skip.
- **Reproducible.** The same inputs give the same genesis.
- **Independent of the node.** Generic code stays in the runtime repos.

## Key Directories

- `src/` — the `xian_migration` package and its command
- `scripts/` — `validate.sh`, the complete check
- `tests/` — tests with synthetic exports and temporary storage
- `docs/` — migration guide, architecture and backlog
- `runtime-manifest.json` — pinned configuration revision

## Validation

```bash
./scripts/validate.sh
uv run --locked pytest --cov=xian_migration --cov-report=term-missing
```

`validate.sh` installs from `uv.lock` into a disposable environment and tests the installed
package. The tests cover source recovery, balances, nonces, timestamps, reproducibility,
storage identity and the command line.

## Related Docs

- [AGENTS.md](AGENTS.md) — guidance for AI agents and contributors
- [docs/MIGRATION.md](docs/MIGRATION.md) — transformations and compatibility
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — components and dependency direction
- [docs/BACKLOG.md](docs/BACKLOG.md) — open migration decisions
- [PROVENANCE.md](PROVENANCE.md) — original implementation and repairs
- [`xian-meta`](https://github.com/xian-technology/xian-meta) — shared rules of the workspace

## License

MIT, see [LICENSE](LICENSE).

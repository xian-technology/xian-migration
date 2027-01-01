# Legacy Chain Migration

Install the pinned standalone package as described in the root README.
The target network, contracts directory and runtime features are explicit CLI inputs.

`xian-legacy-genesis` builds a `genesis.json` for the pinned V2 runtime
from the state of a legacy (pre-VM, CPython-engine) Xian chain. The legacy node's
`xian/tools/export_state.py` writes the input, `exported_state.json`: every
contract key/value pair (`genesis`) plus every sender nonce (`nonces`).

```bash
uv run xian-legacy-genesis \
  --export exported_state.json \
  --export-sha256 <sha256 of the export, published by whoever took it> \
  --chain-id xian-migration-local \
  --genesis-time 2026-11-01T00:00:00Z \
  --network local \
  --contracts-dir ../xian-configs/contracts \
  --runtime-features '{"zk": false}' \
  --output genesis.json \
  --sources-dir migrated-sources/
```

The command writes the genesis, a `genesis.report.json` covering every
decision, and (optionally) the deployed source of every migrated contract for
review. It verifies the genesis and checks that the artifact paths are distinct
from each other, the input export, and source overrides before writing files.
It exits non-zero if verification, path validation, or writing fails.
The V2 report uses `xian-legacy-migration-report/v2`. Review
`summary.contracts_with_decimal_values` and each contract’s `decimal_values`
count, which includes state keys with nested fractions. Verification checks
the export digest, chain ID and coverage of the legacy contract list.
Keep the original tool and lockfile to read V1 reports.

## Reproducibility

Every input is pinned: the export (by SHA-256), the network bundle, the genesis
time (which also becomes every genesis contract's submission time), and the
options. Two builds from the same inputs produce byte-identical files. Each
validator should rebuild the genesis independently and compare the
`app_hash` before launch.

## What Happens To Each Part Of The State

### User contracts

The legacy engine stored a transformed module under `<name>.__code__`, not the
authored source. `xian_migration.source.recover_legacy_source` inverts that
transform exactly (export decorators, the `____` constructor, `__`-prefixed
private functions and ORM objects, injected `contract=`/`name=` arguments). The
recovered source is compiled with the normal linter into `xian_vm_v2`
artifacts and installed with the legacy `__owner__`, `__developer__` and
`__submitted__` metadata. Constructors are not re-run; legacy state keeps its original keys. Untagged JSON fractions and legacy
`__fixed__` values become exact V2 fixed-point decimals. Values that need
rounding or exceed V2 bounds and duplicate JSON fields stop the import. Validation against the legacy `xian-1` export: re-running the legacy
compiler on the recovered source reproduces the stored code exactly for 341 of
345 contracts. The other 4 are the name collisions described below.

Two situations need an explicit, reported adjustment:

- **Compatibility rewrite `float_annotations`.** When compilation fails,
  the importer can replace a legacy `float` parameter annotation with
  `decimal`. It records the count and the original compiler error. Disable
  this change with `--no-compat-rewrites`. A reviewed source override is
  always compiled as supplied. The compiler accepts string literals in
  f-string fields, so the default import leaves those expressions intact.
- **Name collisions without persistent storage.** Legacy privatization let a
  private function or ORM handle share a name with a parameter or exported
  function. Private functions and foreign handles may get fresh names
  (`<name>_private` or `<name>_store`) without moving stored values. Disable
  these renames with `--no-collision-renames`.

Collisions involving a `Hash` or `Variable` in any scope stop the build, even
when automatic collision resolution is enabled. The current compiler derives
storage identity from the binding name and forbids an explicit `name=` alias.
Renaming the binding would break foreign readers; local storage declarations
also own persistent keys, and a foreign handle shadowing the same name does
not make that storage safe to rename.

Use a reviewed `--source-override NAME=PATH` that retains the original storage
binding names, or explicitly skip the contract. An override may need to change
a conflicting public function or argument, so review and update its callers
as part of that decision. Overrides are operator-supplied code: successful
compilation and value verification do not establish API or business-logic
equivalence. The migration never automatically moves user storage keys.

A contract that still does not compile stops the build. Fix it with
`--source-override NAME=PATH` or drop it, together with its state, using
`--skip-contract NAME`.

Test every public call that relies on formatting or arithmetic. V2 rejects
arithmetic on Booleans and fractional powers of decimals. Those expressions
can compile and still fail at execution. Review the intended behavior before
changing any business logic with a source override.

### System contracts

The importer refuses legacy exports that supply `_accounts` or the native
validator fields `consensus_key_type` and `consensus_public_keys`. A legacy
contract's state cannot establish account custody or select a new validator
signing key in the target genesis. The default import preserves existing
holder addresses. A separate custody manifest and explicit launch decision
are required for any post-quantum migration of those accounts.

The target network bundle's system contracts are deployed first, exactly as on
a fresh network. Legacy state is then layered on top:

| Legacy contract | Treatment |
| --- | --- |
| `currency` | Bundle code. The legacy ledger replaces the bundle allocation; allowances move from `balances:<owner>:<spender>` to `approvals:<owner>:<spender>`; `metadata:total_supply` is recomputed. Other legacy keys (e.g. `streams`) are copied as inert state. Total supply must match the legacy ledger exactly or the build fails. |
| `foundation` | Bundle code; owner taken from the legacy `foundation.owner`. |
| `dao`, `rewards` | Bundle code; legacy keys fill gaps, and the bundle value wins on conflicts (reported). |
| `masternodes` | Retired. Registration holdings are refunded from the `masternodes` currency balance to their depositors (`--keep-masternode-holdings` to skip). `masternodes.nodes` becomes the default genesis validator set. |
| `stamp_cost`, `members`, `submission` | Retired; replaced by `chi_cost`, `validators` and the built-in submission contract. |

### Nonces

Each legacy nonce becomes `__n.<sender>:` with the same value. This preserves
the last committed nonce for the sender. Check the per-account results in the
rehearsal. The separate balance-only launch process leaves legacy nonces behind.

### Heights

By default the new chain continues the legacy numbering:
`abci_genesis.number` is the export height and `initial_height` is
that height plus one. Use `--initial-height` to choose otherwise. The genesis
records the legacy app hash, height and export SHA-256 under
`abci_genesis.migration`.

## Verification

Before writing output, the tool replays the genesis the way `InitChain` does
(after a JSON round trip) and checks the state root, every nonce, every user
contract's artifacts and state values, and the complete balance and allowance
ledger, including refund recipients without a previous balance. Unexpected
nonzero balances, unexpected allowances, and inconsistent supply metadata fail
verification even when the genesis has a self-consistent app hash. An absent
balance and an explicit zero balance are equivalent. The verifier also rejects automatic recovery of storage-binding collisions and reports
from older migrations that moved storage keys; rebuild those with reviewed
overrides. Native regression tests cover both owning-contract and foreign
reads after an override that preserves storage identity.

## Follow-Ups The Report Flags

Stream and allowance compatibility remain unresolved migration policy
decisions. This tooling does not authorize a production cutover or silently
repair those differences; operators must decide their treatment separately.

- **Streams.** The current `currency` has no stream functions. Active legacy
  streams and the balances backing them (e.g. `dao_funding_stream`) are
  preserved but frozen until governance migrates them.
- **Allowance readers.** Contracts that read `currency.balances` through
  `ForeignHash` no longer see allowances there.
- **Validator keys.** The default validator set is the legacy
  `masternodes.nodes` list, with equal power. Pass `--validator PUBKEY[:POWER]`
  to choose explicitly. The result records validator accounts in application
  state and the report. Consensus configuration and signing keys are outside
  the scope of this offline export.

## Execution compatibility evidence

The regression corpus in `tests/compatibility/` captures authored source through
an independently installed pre-VM runtime at
`3b82001f2d587bbfb51f3d9235a2a8dcd0078a9a` (Python3.12.10 and that revision’s lock).
The capture records the actual transformed legacy code, successful and failed
export calls, results, writes and events. Its inputs are SHA-256 bound.

The migration test imports that transformed code as an export, runs the real
source-recovery and genesis pipeline, loads the resulting native artifacts, and
replays the calls. The fixture confirms that `True + 2` fails on V2. A reviewed
source override using `1 + 2` for that expression reproduces the six original
observations without changing the historical capture. It checks preserved state without constructor re-execution,
imported mutable references, lazy iteration, builtin behavior, hashing aliases,
events, and rollback followed by another successful transaction.

Regenerate with `python scripts/capture-execution-baseline.py` using the sibling
contracting repository’s pinned Git object. Do not replace expected outputs with
current-runtime results. This synthetic corpus is evidence for its covered
behavior, not approval of arbitrary deployed contracts. Real cutovers still
require representative calls against the authenticated export. Mismatches need
a reviewed source override or an explicit exclusion and caller review; successful
compilation alone does not justify accepting different business behavior.

The decimal regression confirms that legacy fractional powers fail without
committing writes. A separate fixed-point contract exercises exact multiplication,
rollback after division by zero and a successful follow-up call.

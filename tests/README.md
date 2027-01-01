# Tests

## Purpose

Synthetic legacy exports exercise source recovery and native genesis replay.
CLI tests call the package command with temporary files. Never add live exports
or private keys. Run the suite using the root validation script.

## Contents

- `test_legacy_genesis.py`, `test_legacy_source.py`, `test_legacy_storage_identity.py` and
  `test_bulk_state_import.py`: conversion of source, storage and state
- `test_cli.py`: the installed command
- `legacy_fixtures.py`: builders for the synthetic exports

`test_execution_compatibility.py` compares actual migrated native execution with
an independent pre-VM capture in `compatibility/legacy_execution.json`. The
capture script binds source and observer hashes and requires successful oracle
calls before writing evidence. An intentional failure tests rollback and a
subsequent call. It also covers explicit null metadata entry accounting.

The legacy Boolean arithmetic probe fails under V2 until the fixture supplies
an explicit source override. The original observation file remains unchanged.
`test_decimal_execution.py` verifies that an unsupported fractional power
leaves state intact and checks native fixed-point storage and rollback.

# Changelog

## Unreleased

### Breaking

- Legacy rehearsals now target V2. Retain the previous revision and lockfile to repeat a V1 rehearsal. Review the reported decimal annotations and rehearse calls whose arithmetic depends on legacy behavior.

### Changed

- The offline V2 rehearsal uses the ABCI 0.15.0, contracting 1.6.0 and VM 0.5.0
  sources with the matching configuration fixtures. Run `uv sync --locked`
  before generating or verifying a new rehearsal.

### Fixed

- Preserve exact JSON fractions when importing legacy data and reject values outside V2 precision. Verify recovered contract source and compiled artifacts during genesis replay.

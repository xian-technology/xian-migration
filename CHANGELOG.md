# Changelog

## Unreleased

### Breaking

- Legacy rehearsals now target V2. Retain the previous revision and lockfile to repeat a V1 rehearsal. Review the reported decimal annotations and rehearse calls whose arithmetic depends on legacy behavior.

### Fixed

- Preserve exact JSON fractions when importing legacy data and reject values outside V2 precision. Verify recovered contract source and compiled artifacts during genesis replay.

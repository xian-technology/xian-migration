from __future__ import annotations

import json
import sys
from argparse import ArgumentParser
from pathlib import Path

from xian_runtime_types.encoding import encode

from xian_migration.genesis import (
    DEFAULT_COMPAT_REWRITES,
    LegacyMigrationError,
    LegacyMigrationOptions,
    LegacyValidator,
    build_legacy_migration_genesis,
    load_legacy_export,
    verify_migration_genesis,
)


def _parse_validator(value: str) -> LegacyValidator:
    public_key, _, power = value.partition(":")
    return LegacyValidator(public_key=public_key.lower(), power=int(power) if power else 10)


def _parse_override(value: str) -> tuple[str, Path]:
    name, separator, path = value.partition("=")
    if not separator or not name or not path:
        raise ValueError(f"expected NAME=PATH, got {value!r}")
    return name, Path(path)


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(
        description=(
            "Build an offline V2 application genesis from a legacy Xian "
            "exported_state.json (contracts, state and nonces)"
        )
    )
    parser.add_argument("--export", required=True, help="Legacy exported_state.json")
    parser.add_argument(
        "--export-sha256", help="Refuse the export unless its SHA-256 matches this value"
    )
    parser.add_argument("--chain-id", required=True)
    parser.add_argument(
        "--genesis-time",
        required=True,
        help="RFC 3339 UTC time, e.g. 2026-11-01T00:00:00Z. Pinned so every "
        "party rebuilding the genesis gets the same app hash.",
    )
    parser.add_argument(
        "--network", required=True, help="Network contract bundle (contracts_<network>.json)"
    )
    parser.add_argument(
        "--contracts-dir", required=True, help="Directory holding the contract bundles"
    )
    parser.add_argument(
        "--runtime-features",
        required=True,
        help="JSON object of genesis runtime features",
    )
    parser.add_argument(
        "--initial-height",
        type=int,
        help="First block height of the new chain (default: legacy height + 1)",
    )
    parser.add_argument(
        "--validator",
        action="append",
        type=_parse_validator,
        help="Genesis validator as PUBKEY_HEX[:POWER]; repeatable. Defaults to the legacy "
        "masternodes.nodes list.",
    )
    parser.add_argument("--founder-key", help="Optional key that signs the genesis state")
    parser.add_argument(
        "--source-override",
        action="append",
        default=[],
        help="NAME=PATH: deploy this source instead of the recovered one; repeatable",
    )
    parser.add_argument(
        "--skip-contract",
        action="append",
        default=[],
        help="Drop a legacy contract and its state entirely; repeatable",
    )
    parser.add_argument(
        "--no-compat-rewrites",
        action="store_true",
        help=f"Disable compatibility rewrites ({', '.join(sorted(DEFAULT_COMPAT_REWRITES))})",
    )
    parser.add_argument(
        "--no-collision-renames",
        action="store_true",
        help="Disable safe private-function and foreign-handle renames; "
        "persistent storage collisions always require a reviewed source override",
    )
    parser.add_argument(
        "--keep-masternode-holdings",
        action="store_true",
        help="Do not refund legacy masternode registration holdings to their depositors",
    )
    parser.add_argument("--output", required=True, help="Path for the generated genesis.json")
    parser.add_argument(
        "--report", help="Path for the migration report (default: <output>.report.json)"
    )
    parser.add_argument(
        "--sources-dir", help="Write every deployed contract source here for review"
    )
    return parser


def _options(args, overrides: dict[str, Path]) -> LegacyMigrationOptions:
    return LegacyMigrationOptions(
        chain_id=args.chain_id,
        genesis_time=args.genesis_time,
        network=args.network,
        contracts_dir=Path(args.contracts_dir),
        runtime_features=json.loads(args.runtime_features),
        initial_height=args.initial_height,
        founder_private_key=args.founder_key,
        validators=args.validator,
        compat_rewrites=frozenset()
        if args.no_compat_rewrites
        else frozenset(DEFAULT_COMPAT_REWRITES),
        resolve_name_collisions=not args.no_collision_renames,
        source_overrides={
            name: path.read_text(encoding="utf-8") for name, path in overrides.items()
        },
        skip_contracts=frozenset(args.skip_contract),
        refund_masternode_holdings=not args.keep_masternode_holdings,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        overrides = dict(_parse_override(value) for value in args.source_override)
        options = _options(args, overrides)
        export_path = Path(args.export)
        export = load_legacy_export(export_path, expected_sha256=args.export_sha256)
        result = build_legacy_migration_genesis(export, options)
        verification = verify_migration_genesis(result.genesis, export, result.report)
        _write_outputs(args, result, verification, [export_path, *overrides.values()])
    except (LegacyMigrationError, ValueError, OSError) as exc:
        print(f"legacy migration failed: {exc}", file=sys.stderr)
        return 1

    return 0


def _file_identity(path: Path) -> Path | tuple[int, int]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return path.resolve()
    return stat.st_dev, stat.st_ino


def _validate_output_paths(outputs: list[tuple[str, Path, str]], inputs: list[Path]) -> None:
    occupied = {_file_identity(path): f"input {path}" for path in inputs}
    destinations = {path.resolve(): label for label, path, _ in outputs}
    for label, path, _ in outputs:
        identity = _file_identity(path)
        if identity in occupied:
            raise LegacyMigrationError(f"{label} path {path} overlaps {occupied[identity]}")
        if path.is_dir():
            raise LegacyMigrationError(f"{label} path {path} is a directory")
        for parent in path.resolve().parents:
            if parent in destinations:
                raise LegacyMigrationError(f"{destinations[parent]} path {parent} contains {path}")
        occupied[identity] = f"{label} path {path}"


def _write_outputs(args, result, verification, inputs: list[Path]) -> None:
    result.report["verification"] = verification
    output = Path(args.output)
    report_path = Path(args.report) if args.report else output.with_suffix(".report.json")
    outputs = [
        ("genesis", output, encode(result.genesis)),
        ("report", report_path, json.dumps(result.report, indent=2, sort_keys=True)),
    ]
    if args.sources_dir:
        sources_dir = Path(args.sources_dir)
        outputs.extend(
            ("recovered source", sources_dir / f"{name}.py", source)
            for name, source in sorted(result.recovered_sources.items())
        )
    _validate_output_paths(outputs, inputs)
    for _, path, _ in outputs:
        path.parent.mkdir(parents=True, exist_ok=True)
    for _, path, contents in outputs:
        path.write_text(contents, encoding="utf-8")

    summary = result.report["summary"]
    print(f"genesis:   {output}")
    print(f"report:    {report_path}")
    print(f"app_hash:  {verification['app_hash']}")
    print(f"contracts: {summary['user_contracts_migrated']} user contracts migrated")
    print(f"nonces:    {summary['nonces_carried']}")
    print(f"supply:    {summary['currency_supply']}")
    for warning in result.report["warnings"]:
        print(f"warning:   {warning}")


if __name__ == "__main__":
    raise SystemExit(main())

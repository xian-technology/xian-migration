"""Build a Xian genesis from a legacy (pre-VM) chain state export.

The legacy node's ``export_state`` tool writes ``exported_state.json`` with the
full contract key/value state (``genesis``) and the per-sender nonces
(``nonces``). This module builds an offline application genesis for the current
V2 runtime:

1. deploy the target network bundle's system contracts (currency, validators,
   governance, ...) exactly as a fresh network would;
2. recover the authored source of every legacy user contract, recompile it to
   ``xian_vm_v2`` artifacts and install it with its legacy metadata and state;
3. carry legacy state of system contracts the bundle replaces across under
   explicit rules (currency balances replace the bundle allocation, allowances
   move to ``approvals``, ...), and retire legacy-only system contracts;
4. carry every nonce, so no pre-migration transaction can be replayed;
5. hash, verify by replaying the genesis the way ``InitChain`` does, and emit
   a report of every decision.

Nothing is migrated silently: each transform is listed in the report, and any
contract that cannot be recompiled stops the build unless the operator
supplies an override source or explicitly skips it.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Context, Decimal, Inexact, InvalidOperation, Overflow
from pathlib import Path
from typing import Any

from contracting import constants as contracting_constants
from contracting.artifacts import XIAN_VM_V2_PROFILE, build_contract_artifacts
from contracting.names import is_safe_contract_name
from contracting.storage.driver import Driver
from xian.constants import Constants
from xian.genesis_builder import (
    DEFAULT_PRESET_GENESIS_PRIVATE_KEY,
    deploy_bundle_contracts,
    finalize_genesis_block,
    load_contract_bundle_config,
    normalize_genesis_time,
    parse_genesis_time,
)
from xian.state_root import StateRootCache
from xian.utils.block import stage_genesis_state
from xian_runtime_types.decimal import ContractingDecimal, canonical_fixed
from xian_runtime_types.encoding import encode, encode_wire
from xian_runtime_types.numeric_wire import decode_wire_numbers, normalize_wire_numbers
from xian_runtime_types.time import Datetime

from xian_migration.source import (
    LegacySourceError,
    apply_compat_rewrites,
    recover_legacy_source,
)

INDEX_SEPARATOR = contracting_constants.INDEX_SEPARATOR
DELIMITER = contracting_constants.DELIMITER

LEGACY_CODE_KEY = "__code__"
LEGACY_OWNER_KEY = "__owner__"
LEGACY_DEVELOPER_KEY = "__developer__"
REPORT_SCHEMA = "xian-legacy-migration-report/v2"
LEGACY_SUBMITTED_KEY = "__submitted__"
LEGACY_METADATA_KEYS = frozenset(
    {LEGACY_CODE_KEY, LEGACY_OWNER_KEY, LEGACY_DEVELOPER_KEY, LEGACY_SUBMITTED_KEY}
)

# Legacy system contracts with no counterpart in current network bundles.
# Their code is not carried over; their state is dropped except where a named
# transform below moves value out of them.
LEGACY_RETIRED_CONTRACTS = frozenset({"masternodes", "stamp_cost", "members", "submission"})
LEGACY_VALIDATOR_CONTRACT = "masternodes"
CURRENCY_CONTRACT = "currency"
FOUNDATION_CONTRACT = "foundation"

DEFAULT_COMPAT_REWRITES = frozenset({"float_annotations"})
SENDER_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class LegacyMigrationError(ValueError):
    pass


# Ledger arithmetic must be exact: legacy balances carry up to 30 decimal
# places, far beyond Python's default 28 significant digits. Any rounding raises.
_EXACT = Context(prec=200, traps=[Inexact, InvalidOperation, Overflow])


def _dsum(values) -> Decimal:
    total = Decimal(0)
    for value in values:
        total = _EXACT.add(total, value)
    return total


# --- Export loading ---------------------------------------------------------


@dataclass
class LegacyContract:
    name: str
    code: str | None = None
    owner: Any = None
    developer: Any = None
    submitted: Any = None
    metadata_entry_count: int = 0
    # variable path after "<contract>." (e.g. "balances:abc") -> value
    state: dict[str, Any] = field(default_factory=dict)


@dataclass
class LegacyExport:
    source_hash: str
    source_height: int
    contracts: dict[str, LegacyContract]
    nonces: dict[str, int]
    sha256: str
    entry_count: int


def load_legacy_export(path: Path, *, expected_sha256: str | None = None) -> LegacyExport:
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256.lower():
        raise LegacyMigrationError(
            f"export sha256 mismatch: expected {expected_sha256}, got {digest}"
        )
    return parse_legacy_export(decode_legacy_export(raw.decode("utf-8")), sha256=digest)


def _legacy_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise LegacyMigrationError("duplicate key in legacy JSON object")
    if set(fields) == {"__fixed__"}:
        if not isinstance(fields["__fixed__"], str):
            raise LegacyMigrationError("legacy __fixed__ requires decimal text")
        fields["__fixed__"] = canonical_fixed(fields["__fixed__"])
    return fields


def decode_legacy_export(text: str) -> dict[str, Any]:
    """Accept untagged legacy fractions without rounding through a binary float."""
    try:
        data = json.loads(
            text, parse_float=Decimal, parse_constant=Decimal, object_pairs_hook=_legacy_fields
        )
        return decode_wire_numbers(normalize_wire_numbers(data))
    except (TypeError, ArithmeticError) as error:
        raise LegacyMigrationError(f"unrepresentable legacy value: {error}") from error


def _require_contract_code(contracts: dict[str, LegacyContract]) -> None:
    for name, contract in contracts.items():
        if contract.code is None:
            raise LegacyMigrationError(f"legacy contract {name!r} has state but no __code__")


def _parse_contracts(entries: list[dict[str, Any]]) -> dict[str, LegacyContract]:
    contracts: dict[str, LegacyContract] = {}
    seen: set[str] = set()
    for entry in entries:
        key = entry["key"]
        if key in seen:
            raise LegacyMigrationError(f"duplicate key in legacy export: {key}")
        seen.add(key)
        contract_name, separator, variable = key.partition(INDEX_SEPARATOR)
        if not separator or not variable or contract_name.startswith("__"):
            raise LegacyMigrationError(f"unexpected key in legacy export: {key!r}")
        contract = contracts.setdefault(contract_name, LegacyContract(name=contract_name))
        value = entry["value"]
        field_name = {
            LEGACY_CODE_KEY: "code",
            LEGACY_OWNER_KEY: "owner",
            LEGACY_DEVELOPER_KEY: "developer",
            LEGACY_SUBMITTED_KEY: "submitted",
        }.get(variable)
        if field_name is None:
            contract.state[variable] = value
        else:
            setattr(contract, field_name, value)
            contract.metadata_entry_count += 1

    _require_contract_code(contracts)
    if not contracts:
        raise LegacyMigrationError("legacy export contains no contracts")

    return contracts


def _parse_nonces(entries: list[dict[str, Any]]) -> dict[str, int]:
    nonces: dict[str, int] = {}
    for entry in entries:
        sender = entry["key"]
        # Legacy exports strip the run-state delimiter; accept either form.
        sender = sender.removesuffix(DELIMITER)
        value = entry["value"]
        if not SENDER_PATTERN.fullmatch(sender):
            raise LegacyMigrationError(f"unexpected nonce sender: {sender!r}")
        if type(value) is not int or value < 0:
            raise LegacyMigrationError(f"invalid nonce for {sender}: {value!r}")
        if sender in nonces:
            raise LegacyMigrationError(f"duplicate nonce sender: {sender}")
        nonces[sender] = value

    return nonces


def parse_legacy_export(data: dict[str, Any], *, sha256: str = "") -> LegacyExport:
    if not isinstance(data, dict) or not isinstance(data.get("genesis"), list):
        raise LegacyMigrationError("legacy export must be an object with a 'genesis' list")

    contracts = _parse_contracts(data["genesis"])
    nonces = _parse_nonces(data.get("nonces", []))

    return LegacyExport(
        source_hash=str(data.get("hash", "")),
        source_height=int(data.get("number", 0) or 0),
        contracts=contracts,
        nonces=nonces,
        sha256=sha256,
        entry_count=len(data["genesis"]),
    )


# --- Migration options and report -------------------------------------------


@dataclass
class LegacyValidator:
    public_key: str
    power: int = 10
    name: str = ""


@dataclass
class LegacyMigrationOptions:
    chain_id: str
    genesis_time: str
    network: str
    contracts_dir: Path
    runtime_features: dict[str, Any] | None = None
    # None keeps legacy numbering: first new block = legacy height + 1
    initial_height: int | None = None
    founder_private_key: str | None = None
    validators: list[LegacyValidator] | None = None
    compat_rewrites: frozenset[str] = DEFAULT_COMPAT_REWRITES
    resolve_name_collisions: bool = True
    source_overrides: dict[str, str] = field(default_factory=dict)
    skip_contracts: frozenset[str] = frozenset()
    refund_masternode_holdings: bool = True


@dataclass
class LegacyMigrationResult:
    genesis: dict[str, Any]
    report: dict[str, Any]
    recovered_sources: dict[str, str]


def _as_decimal(value: Any) -> Decimal:
    if isinstance(value, ContractingDecimal):
        return Decimal(str(value))
    if isinstance(value, bool) or value is None:
        raise LegacyMigrationError(f"non-numeric balance: {value!r}")
    if isinstance(value, (int, Decimal)):
        return Decimal(str(value))
    raise LegacyMigrationError(f"non-numeric balance: {value!r}")


def _contains_decimal(value: Any) -> bool:
    if isinstance(value, ContractingDecimal):
        return True
    if isinstance(value, dict):
        return any(_contains_decimal(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_decimal(item) for item in value)
    return False


def _jsonable(value: Any) -> Any:
    return json.loads(encode(value))


# --- System contract adapters -----------------------------------------------


def _currency_balance_entries(
    state: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split legacy ``balances`` into account balances and allowances.

    Legacy currency stored allowances as ``balances:<owner>:<spender>``; the
    current contract keeps them in ``approvals:<owner>:<spender>``.
    """
    balances: dict[str, Any] = {}
    allowances: dict[str, Any] = {}
    prefix = f"balances{DELIMITER}"
    for variable, value in state.items():
        if not variable.startswith(prefix):
            continue
        parts = variable[len(prefix) :].split(DELIMITER)
        if len(parts) == 1:
            balances[parts[0]] = value
        elif len(parts) == 2:
            allowances[DELIMITER.join(parts)] = value
        else:
            raise LegacyMigrationError(f"unexpected currency balance key: {variable}")
    return balances, allowances


def _active_streams(state: dict[str, Any]) -> list[dict[str, Any]]:
    streams: dict[str, dict[str, Any]] = defaultdict(dict)
    prefix = f"streams{DELIMITER}"
    for variable, value in state.items():
        if variable.startswith(prefix):
            stream_id, _, field_name = variable[len(prefix) :].rpartition(DELIMITER)
            streams[stream_id][field_name] = value
    return [
        {
            "stream_id": stream_id,
            "sender": fields.get("sender"),
            "receiver": fields.get("receiver"),
            "rate": _jsonable(fields.get("rate")),
            "closes": _jsonable(fields.get("closes")),
            "claimed": _jsonable(fields.get("claimed")),
        }
        for stream_id, fields in sorted(streams.items())
        if fields.get("status") == "active"
    ]


# --- Build ------------------------------------------------------------------


class _Builder:
    def __init__(
        self,
        export: LegacyExport,
        options: LegacyMigrationOptions,
        driver: Driver,
        submission_time: Datetime,
    ):
        self.export = export
        self.submission_time = submission_time
        self.options = options
        self.driver = driver
        self.report: dict[str, Any] = {
            "contracts": {},
            "system_contracts": {},
            "warnings": [
                "Replay verifies stored data. Rehearse contract calls separately for V2 arithmetic and type compatibility."
            ],
        }
        self.recovered_sources: dict[str, str] = {}
        self.accounted_keys = 0

    def warn(self, message: str) -> None:
        self.report["warnings"].append(message)

    def set(self, key: str, value: Any) -> None:
        self.driver.apply_writes({key: deepcopy(value)})

    # -- validators and constructor overrides --

    def resolve_validators(self) -> list[LegacyValidator]:
        if self.options.validators:
            return list(self.options.validators)
        legacy = self.export.contracts.get(LEGACY_VALIDATOR_CONTRACT)
        nodes = legacy.state.get("nodes") if legacy is not None else None
        if not isinstance(nodes, list) or not nodes:
            raise LegacyMigrationError(
                "no validators supplied and the export has no masternodes.nodes list"
            )
        return [LegacyValidator(public_key=node) for node in nodes]

    def constructor_overrides(self, validators: list[LegacyValidator]) -> dict[str, dict]:
        bundle = load_contract_bundle_config(
            self.options.network, contracts_dir=self.options.contracts_dir
        )
        validator_args = next(
            (
                c.get("constructor_args") or {}
                for c in bundle["contracts"]
                if c["name"] == "validators"
            ),
            None,
        )
        overrides: dict[str, dict] = {}
        if validator_args is not None:
            validator_overrides: dict[str, Any] = {
                "genesis_nodes": [v.public_key for v in validators],
            }
            if "genesis_powers" in validator_args:
                validator_overrides["genesis_powers"] = {v.public_key: v.power for v in validators}
            if "genesis_reward_keys" in validator_args:
                validator_overrides["genesis_reward_keys"] = {
                    v.public_key: v.public_key for v in validators
                }
            overrides["validators"] = validator_overrides
        foundation = self.export.contracts.get(FOUNDATION_CONTRACT)
        if foundation is not None and isinstance(foundation.state.get("owner"), str):
            overrides[FOUNDATION_CONTRACT] = {"vk": foundation.state["owner"]}
        return overrides

    # -- user contracts --

    def compile_contract(self, contract: LegacyContract) -> tuple[dict[str, str], dict]:
        name = contract.name
        entry: dict[str, Any] = {"kind": "user"}
        override = self.options.source_overrides.get(name)
        if override is not None:
            source = override
            entry["source"] = "override"
        else:
            recovered = recover_legacy_source(
                name,
                contract.code,
                resolve_collisions=self.options.resolve_name_collisions,
            )
            source = recovered.source
            entry["source"] = "recovered"
            if recovered.collision_renames:
                entry["collision_renames"] = recovered.collision_renames
        try:
            artifacts = build_contract_artifacts(
                module_name=name, source=source, vm_profile=XIAN_VM_V2_PROFILE
            )
        except Exception as first_error:
            if override is not None or not self.options.compat_rewrites:
                raise
            rewritten, applied = apply_compat_rewrites(source, allowed=self.options.compat_rewrites)
            if not applied:
                raise
            artifacts = build_contract_artifacts(
                module_name=name, source=rewritten, vm_profile=XIAN_VM_V2_PROFILE
            )
            entry["compat_rewrites"] = applied
            entry["compile_error_before_rewrite"] = str(first_error).splitlines()[0]
        self.recovered_sources[name] = artifacts["source"]
        entry["source_sha256"] = hashlib.sha256(artifacts["source"].encode("utf-8")).hexdigest()
        return artifacts, entry

    def install_user_contract(self, contract: LegacyContract) -> None:
        name = contract.name
        if name in self.options.skip_contracts:
            self.report["contracts"][name] = {
                "kind": "user",
                "status": "skipped",
                "dropped_keys": len(contract.state) + self._metadata_count(contract),
            }
            self.accounted_keys += len(contract.state) + self._metadata_count(contract)
            return
        if not is_safe_contract_name(name):
            raise LegacyMigrationError(f"legacy contract name {name!r} is not valid on xian_vm_v2")

        artifacts, entry = self.compile_contract(contract)
        submitted = contract.submitted
        if submitted is None:
            # Never fall back to wall-clock time: the genesis must be reproducible.
            submitted = self.submission_time
            entry["submitted_defaulted_to_genesis_time"] = True
        self.driver.set_contract(
            name=name,
            source=artifacts["source"],
            vm_ir_json=artifacts["vm_ir_json"],
            owner=contract.owner,
            timestamp=submitted,
            developer=contract.developer,
            deployer=None,
            initiator=None,
        )
        decimal_values = 0
        for variable, value in contract.state.items():
            if _contains_decimal(value):
                decimal_values += 1
            self.set(f"{name}{INDEX_SEPARATOR}{variable}", value)
        self.accounted_keys += len(contract.state) + self._metadata_count(contract)
        entry["status"] = "migrated"
        entry["state_keys"] = len(contract.state)
        if decimal_values:
            entry["decimal_values"] = decimal_values
        self.report["contracts"][name] = entry

    @staticmethod
    def _metadata_count(contract: LegacyContract) -> int:
        return contract.metadata_entry_count

    # -- system contracts --

    def migrate_replaced_system_contract(self, contract: LegacyContract) -> None:
        name = contract.name
        entry: dict[str, Any] = {
            "policy": "replaced_by_bundle_code",
            "legacy_state_keys": len(contract.state),
        }
        if name == CURRENCY_CONTRACT:
            self.migrate_currency(contract, entry)
        else:
            copied, conflicts = self.copy_unset_system_state(name, contract.state)
            entry["copied_keys"] = copied
            if conflicts:
                entry["bundle_value_kept"] = conflicts
        self.accounted_keys += len(contract.state) + self._metadata_count(contract)
        self.report["system_contracts"][name] = entry

    def copy_unset_system_state(self, name: str, state: dict[str, Any]) -> tuple[int, dict]:
        copied, conflicts = 0, {}
        for variable, value in state.items():
            key = f"{name}{INDEX_SEPARATOR}{variable}"
            current = self.driver.get(key)
            if current is not None:
                if encode(current) != encode(value):
                    conflicts[variable] = {
                        "bundle": _jsonable(current),
                        "legacy": _jsonable(value),
                    }
                continue
            self.set(key, value)
            copied += 1
        return copied, conflicts

    def migrate_currency(self, contract: LegacyContract, entry: dict[str, Any]) -> None:
        state = contract.state
        balances, allowances = _currency_balance_entries(state)

        # The legacy ledger replaces the bundle's fresh allocation outright.
        bundle_balances = self.driver.items(
            f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}balances{DELIMITER}"
        )
        bundle_approvals = self.driver.items(
            f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}approvals{DELIMITER}"
        )
        for key in [*bundle_balances, *bundle_approvals]:
            self.driver.delete(key)
        entry["bundle_allocation_removed"] = {
            key.rsplit(DELIMITER, 1)[-1]: _jsonable(value) for key, value in bundle_balances.items()
        }

        for account, value in balances.items():
            self.set(
                f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}balances{DELIMITER}{account}",
                value,
            )
        for pair, value in allowances.items():
            self.set(f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}approvals{DELIMITER}{pair}", value)
        entry["balances"] = len(balances)
        entry["allowances_moved_to_approvals"] = len(allowances)

        other_state = {
            key: value for key, value in state.items() if not key.startswith(f"balances{DELIMITER}")
        }
        other_copied, conflicts = self.copy_unset_system_state(CURRENCY_CONTRACT, other_state)
        entry["other_keys_copied"] = other_copied
        if conflicts:
            entry["bundle_value_kept"] = conflicts

        streams = _active_streams(state)
        if streams:
            entry["active_streams"] = streams
            self.warn(
                f"currency: {len(streams)} active legacy streams were copied as inert state; "
                "the current currency contract has no stream functions, so stream balances "
                "(e.g. dao_funding_stream) stay frozen until governance migrates them"
            )

    def refund_masternode_holdings(self) -> dict[str, Any] | None:
        legacy = self.export.contracts.get(LEGACY_VALIDATOR_CONTRACT)
        if legacy is None:
            return None
        prefix = f"holdings{DELIMITER}"
        holdings = {
            variable[len(prefix) :]: _as_decimal(value)
            for variable, value in legacy.state.items()
            if variable.startswith(prefix) and _as_decimal(value) != 0
        }
        if not holdings:
            return {}
        escrow_key = (
            f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}balances{DELIMITER}{LEGACY_VALIDATOR_CONTRACT}"
        )
        escrow = _as_decimal(self.driver.get(escrow_key) or 0)
        total = _dsum(holdings.values())
        if total > escrow:
            raise LegacyMigrationError(
                f"masternode holdings {total} exceed the masternodes currency balance {escrow}"
            )
        for account, amount in sorted(holdings.items()):
            key = f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}balances{DELIMITER}{account}"
            current = _as_decimal(self.driver.get(key) or 0)
            self.set(key, ContractingDecimal(str(_EXACT.add(current, amount))))
        self.set(escrow_key, ContractingDecimal(str(_EXACT.subtract(escrow, total))))
        return {account: str(amount) for account, amount in sorted(holdings.items())}

    def retire_contract(self, contract: LegacyContract) -> None:
        self.accounted_keys += len(contract.state) + self._metadata_count(contract)
        entry: dict[str, Any] = {
            "policy": "retired",
            "dropped_state_keys": len(contract.state),
        }
        if contract.name == LEGACY_VALIDATOR_CONTRACT:
            entry["legacy_nodes"] = contract.state.get("nodes")
        if contract.name == "stamp_cost":
            entry["legacy_value"] = _jsonable(contract.state.get("S:value"))
        self.report["system_contracts"][contract.name] = entry

    # -- invariants --

    def migrate_contracts(self, bundle_contracts: set[str]) -> None:
        failures: dict[str, str] = {}
        for name, contract in sorted(self.export.contracts.items()):
            try:
                if name in LEGACY_RETIRED_CONTRACTS and name not in bundle_contracts:
                    self.retire_contract(contract)
                elif name in bundle_contracts:
                    self.migrate_replaced_system_contract(contract)
                else:
                    self.install_user_contract(contract)
            except (LegacySourceError, LegacyMigrationError) as exc:
                failures[name] = str(exc)
            except Exception as exc:  # noqa: BLE001 — collect diagnostics from multiple compiler backends
                failures[name] = str(exc).splitlines()[0] if str(exc) else repr(exc)
        if failures:
            details = "\n".join(f"  {name}: {reason}" for name, reason in sorted(failures.items()))
            raise LegacyMigrationError(
                f"{len(failures)} legacy contracts could not be migrated. Supply a source "
                f"override or skip them explicitly:\n{details}"
            )

    def currency_supply(self) -> Decimal:
        prefix = f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}balances{DELIMITER}"
        return _dsum(
            _as_decimal(value)
            for key, value in self.driver.items(prefix).items()
            if DELIMITER not in key[len(prefix) :]
        )


def _legacy_currency_supply(export: LegacyExport) -> Decimal:
    currency = export.contracts.get(CURRENCY_CONTRACT)
    if currency is None:
        return Decimal(0)
    balances, _ = _currency_balance_entries(currency.state)
    return _dsum(_as_decimal(value) for value in balances.values())


def _migrate_ledger(builder: _Builder) -> Decimal:
    export, options = builder.export, builder.options
    refunds = None
    if options.refund_masternode_holdings:
        refunds = builder.refund_masternode_holdings()
        if refunds:
            builder.report["system_contracts"][LEGACY_VALIDATOR_CONTRACT][
                "holdings_refunded_to_depositors"
            ] = refunds

    # Every key in the export must have been routed somewhere.
    if builder.accounted_keys != export.entry_count:
        raise LegacyMigrationError(
            f"accounted for {builder.accounted_keys} of {export.entry_count} export entries"
        )

    legacy_supply = _legacy_currency_supply(export)
    if CURRENCY_CONTRACT in export.contracts:
        migrated_supply = builder.currency_supply()
        if migrated_supply != legacy_supply:
            raise LegacyMigrationError(
                f"currency supply changed during migration: {legacy_supply} -> {migrated_supply}"
            )
        builder.set(
            f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}metadata{DELIMITER}total_supply",
            ContractingDecimal(str(legacy_supply)),
        )

    for sender, nonce in sorted(export.nonces.items()):
        builder.set(f"{Constants.NONCE_FILENAME}{INDEX_SEPARATOR}{sender}{DELIMITER}", nonce)

    return legacy_supply


def _matching_contracts(entries: dict, field: str, value: Any = True) -> list[str]:
    return sorted(name for name, entry in entries.items() if entry.get(field) == value)


def _migration_summary(entries: dict, legacy_supply: Decimal, nonce_count: int) -> dict:
    return {
        "user_contracts_migrated": len(_matching_contracts(entries, "status", "migrated")),
        "user_contracts_skipped": _matching_contracts(entries, "status", "skipped"),
        "compat_rewritten": sorted(
            name for name, entry in entries.items() if "compat_rewrites" in entry
        ),
        "collision_renamed": sorted(
            name for name, entry in entries.items() if "collision_renames" in entry
        ),
        "source_overrides": _matching_contracts(entries, "source", "override"),
        "currency_supply": str(legacy_supply),
        "nonces_carried": nonce_count,
        "contracts_with_decimal_values": sorted(
            name for name, entry in entries.items() if entry.get("decimal_values")
        ),
    }


def _migration_report(
    builder: _Builder,
    validators: list[LegacyValidator],
    genesis_time: str,
    initial_height: int,
    app_hash: str,
    legacy_supply: Decimal,
) -> dict:
    export, options = builder.export, builder.options
    contract_entries = builder.report["contracts"]
    report = {
        "schema": REPORT_SCHEMA,
        "source": {
            "export_sha256": export.sha256,
            "legacy_app_hash": export.source_hash,
            "legacy_height": export.source_height,
            "entries": export.entry_count,
            "contracts": len(export.contracts),
            "nonces": len(export.nonces),
        },
        "target": {
            "chain_id": options.chain_id,
            "network_bundle": options.network,
            "vm_profile": XIAN_VM_V2_PROFILE,
            "genesis_time": genesis_time,
            "initial_height": initial_height,
            "app_hash": app_hash,
            "validators": [v.__dict__ for v in validators],
        },
        "summary": _migration_summary(contract_entries, legacy_supply, len(export.nonces)),
        **builder.report,
    }
    report["contracts_reading_currency_balances"] = sorted(
        name
        for name, source in builder.recovered_sources.items()
        if re.search(r"foreign_contract\s*=\s*['\"]currency['\"]", source)
        and re.search(r"foreign_name\s*=\s*['\"]balances['\"]", source)
    )
    if report["contracts_reading_currency_balances"]:
        builder.warn(
            "contracts that read currency.balances through ForeignHash will no longer see "
            "allowances there (they moved to currency.approvals): "
            + ", ".join(report["contracts_reading_currency_balances"])
        )

    return report


def _reject_imported_authority(export: LegacyExport) -> None:
    if "_accounts" in export.contracts:
        raise LegacyMigrationError("legacy export cannot supply native account authority")
    validators_contract = export.contracts.get("validators")
    if validators_contract is not None:
        for key in validators_contract.state:
            if key.partition(DELIMITER)[0] in {"consensus_key_type", "consensus_public_keys"}:
                raise LegacyMigrationError(
                    f"legacy export cannot supply validator authority: {key}"
                )


def build_legacy_migration_genesis(
    export: LegacyExport,
    options: LegacyMigrationOptions,
    *,
    storage_home: Path | None = None,
) -> LegacyMigrationResult:
    if storage_home is None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            return build_legacy_migration_genesis(export, options, storage_home=Path(tmp_dir))

    genesis_time = normalize_genesis_time(options.genesis_time)
    _reject_imported_authority(export)
    contracts_dir = Path(options.contracts_dir)
    unknown = (set(options.source_overrides) | set(options.skip_contracts)) - set(export.contracts)
    if unknown:
        raise LegacyMigrationError(f"overrides/skips name unknown contracts: {sorted(unknown)}")

    driver = Driver(storage_home=storage_home)
    submission_time = parse_genesis_time(genesis_time)
    builder = _Builder(export, options, driver, submission_time)
    validators = builder.resolve_validators()
    founder_key = options.founder_private_key or DEFAULT_PRESET_GENESIS_PRIVATE_KEY

    deploy_bundle_contracts(
        driver,
        founder_private_key=founder_key,
        network=options.network,
        contracts_dir=contracts_dir,
        constructor_overrides=builder.constructor_overrides(validators),
        runtime_features=options.runtime_features,
        submission_time=submission_time,
    )
    bundle_contracts = set(driver.get_contract_files()) | {
        name for name in export.contracts if driver.has_contract(name)
    }

    builder.migrate_contracts(bundle_contracts)

    legacy_supply = _migrate_ledger(builder)

    initial_height = (
        options.initial_height if options.initial_height is not None else export.source_height + 1
    )
    if initial_height < 1:
        raise LegacyMigrationError("initial_height must be at least 1")
    abci_genesis = finalize_genesis_block(
        driver,
        founder_private_key=options.founder_private_key,
        number=initial_height - 1,
    )
    if options.founder_private_key is None:
        abci_genesis["origin"] = {"sender": "", "signature": ""}

    report = _migration_report(
        builder,
        validators,
        genesis_time,
        initial_height,
        abci_genesis["hash"],
        legacy_supply,
    )

    migration_meta = {
        "source_chain_app_hash": export.source_hash,
        "source_height": export.source_height,
        "export_sha256": export.sha256,
    }
    abci_genesis["migration"] = migration_meta
    genesis = {
        "chain_id": options.chain_id,
        "genesis_time": genesis_time,
        "initial_height": str(initial_height),
        "app_hash": abci_genesis["hash"],
        "abci_genesis": abci_genesis,
    }
    return LegacyMigrationResult(
        genesis=genesis, report=report, recovered_sources=builder.recovered_sources
    )


# --- Verification -----------------------------------------------------------


def _verify_report(genesis: dict, export: LegacyExport, report: dict) -> None:
    if report.get("schema") != REPORT_SCHEMA:
        raise LegacyMigrationError("expected a V2 migration report")
    if report.get("source", {}).get("export_sha256") != export.sha256:
        raise LegacyMigrationError("migration report does not match the legacy export")
    if report.get("target", {}).get("chain_id") != genesis["chain_id"]:
        raise LegacyMigrationError("migration report targets a different chain")
    users = report.get("contracts", {})
    systems = report.get("system_contracts", {})
    if users.keys() | systems.keys() != export.contracts.keys() or users.keys() & systems.keys():
        raise LegacyMigrationError("migration report must account for each legacy contract once")
    for name, entry in users.items():
        if entry.get("status") not in {"skipped", "migrated"}:
            raise LegacyMigrationError(f"migration report missing a valid status for {name}")


def _verify_storage_identity(export: LegacyExport, report: dict[str, Any]) -> None:
    for name, entry in report["contracts"].items():
        if entry.get("status") != "migrated":
            continue
        if entry.get("storage_renames"):
            raise LegacyMigrationError(
                f"{name}: storage identity changed; rebuild with a reviewed source override"
            )
        if entry.get("source") == "recovered":
            try:
                recover_legacy_source(name, export.contracts[name].code, resolve_collisions=True)
            except LegacySourceError as exc:
                raise LegacyMigrationError(str(exc)) from exc


def _matching_artifacts(driver: Driver, name: str, entry: dict) -> bool:
    source = driver.get_contract_source(name)
    if (
        not isinstance(source, str)
        or hashlib.sha256(source.encode()).hexdigest() != entry["source_sha256"]
    ):
        return False
    artifacts = build_contract_artifacts(
        module_name=name, source=source, vm_profile=XIAN_VM_V2_PROFILE
    )
    return driver.get_contract_ir(name) == artifacts["vm_ir_json"]


def _verify_contract_values(
    driver: Driver, export: LegacyExport, report: dict, problems: list[str]
) -> int:
    checked_values = 0
    for name, entry in report["contracts"].items():
        if entry.get("status") != "migrated":
            continue
        contract = export.contracts[name]
        if not _matching_artifacts(driver, name, entry):
            problems.append(f"contract {name} has no xian_vm_v2 artifacts")
            continue
        for variable, value in contract.state.items():
            actual = driver.get(f"{name}{INDEX_SEPARATOR}{variable}")
            if encode(actual) != encode(value):
                problems.append(f"value {name}.{variable}")
            checked_values += 1

    return checked_values


def _currency_hash_entries(driver: Driver, variable: str) -> dict[str, Any]:
    prefix = f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}{variable}{DELIMITER}"
    return {key[len(prefix) :]: value for key, value in driver.items(prefix).items()}


def _balance_or_zero(value: Any) -> Decimal:
    return _as_decimal(0 if value is None else value)


def _refunded_balances(balances: dict[str, Any], refunds: dict[str, str]) -> dict[str, Decimal]:
    expected = {account: _as_decimal(value) for account, value in balances.items()}
    for account, amount in refunds.items():
        expected[account] = _EXACT.add(expected.get(account, Decimal(0)), Decimal(amount))
    expected[LEGACY_VALIDATOR_CONTRACT] = _EXACT.subtract(
        expected.get(LEGACY_VALIDATOR_CONTRACT, Decimal(0)),
        _dsum(Decimal(amount) for amount in refunds.values()),
    )
    return expected


def _verify_currency_values(
    driver: Driver, export: LegacyExport, report: dict, problems: list[str]
) -> None:
    currency = export.contracts.get(CURRENCY_CONTRACT)
    if currency is None:
        return
    balances, allowances = _currency_balance_entries(currency.state)
    refunds = (
        report["system_contracts"]
        .get(LEGACY_VALIDATOR_CONTRACT, {})
        .get("holdings_refunded_to_depositors", {})
    )
    expected_balances = _refunded_balances(balances, refunds)
    actual_balances = _currency_hash_entries(driver, "balances")
    for account in sorted(expected_balances.keys() | actual_balances.keys()):
        if _balance_or_zero(actual_balances.get(account)) != expected_balances.get(account, 0):
            problems.append(f"balance {account}")

    actual_allowances = _currency_hash_entries(driver, "approvals")
    for pair in sorted(allowances.keys() | actual_allowances.keys()):
        if encode(actual_allowances.get(pair)) != encode(allowances.get(pair)):
            problems.append(f"allowance {pair}")

    supply = driver.get(f"{CURRENCY_CONTRACT}{INDEX_SEPARATOR}metadata{DELIMITER}total_supply")
    if _balance_or_zero(supply) != _legacy_currency_supply(export):
        problems.append("currency supply metadata")


def verify_migration_genesis(
    genesis: dict[str, Any],
    export: LegacyExport,
    report: dict[str, Any],
    *,
    storage_home: Path | None = None,
) -> dict[str, Any]:
    """Replay ``abci_genesis`` as InitChain does and check it against the export.

    The genesis is round-tripped through JSON first so the check covers the
    serialized application state in ``genesis.json``. It checks the state root, every
    nonce, every migrated user contract's artifacts and every one of its state
    values, and the currency ledger.
    """
    if storage_home is None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            return verify_migration_genesis(genesis, export, report, storage_home=Path(tmp_dir))

    _verify_report(genesis, export, report)
    _verify_storage_identity(export, report)
    abci_genesis = json.loads(encode_wire(genesis))["abci_genesis"]
    driver = Driver(storage_home=storage_home)
    stage_genesis_state(driver, abci_genesis)
    driver.commit()
    driver.flush_cache()
    root = StateRootCache.from_driver(driver).root_hash.hex()
    if root != abci_genesis["hash"]:
        raise LegacyMigrationError(
            f"replayed state root {root} != genesis hash {abci_genesis['hash']}"
        )
    if genesis.get("app_hash") != abci_genesis["hash"]:
        raise LegacyMigrationError("app_hash does not match abci_genesis.hash")

    problems: list[str] = []
    for sender, nonce in export.nonces.items():
        key = f"{Constants.NONCE_FILENAME}{INDEX_SEPARATOR}{sender}{DELIMITER}"
        if driver.get(key) != nonce:
            problems.append(f"nonce {sender}")

    checked_values = _verify_contract_values(driver, export, report, problems)

    _verify_currency_values(driver, export, report, problems)

    if problems:
        preview = ", ".join(problems[:20])
        raise LegacyMigrationError(f"{len(problems)} verification failures: {preview}")
    return {
        "app_hash": root,
        "keys": len(driver.items()),
        "nonces_verified": len(export.nonces),
        "contract_values_verified": checked_values,
    }

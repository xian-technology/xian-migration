"""Execute a recovered Decimal contract against the pinned migration runtime."""

import json

from contracting.storage.driver import Driver
from legacy_fixtures import run_migrated_call
from test_legacy_genesis import _legacy_export_data, _options
from xian_runtime_types.encoding import decode, encode

from xian_migration.genesis import (
    build_legacy_migration_genesis,
    decode_legacy_export,
    parse_legacy_export,
)

CONTRACT = "con_decimal_migration"
# Same transformed source shape as the legacy compiler: explicit storage identity,
# privatized storage binding, constructor alias and contract-bound export decorator.
LEGACY_DECIMAL_CONTRACT = """\
__state = Hash(default_value=0, contract='con_decimal_migration', name='state')


def ____():
    __state['calls'] = 999


@__export('con_decimal_migration')
def quote(amount: int, fail: bool = False):
    __state['calls'] += amount
    raw = round(decimal('2'), 0) ** round(decimal('0.3'), 1)
    rounded = raw.quantize(round(decimal('0.0001'), 4))
    parts = rounded.as_tuple()
    if fail:
        __state['invalid'] = round(decimal('0'), 0) ** -1
    return {
        'power': str(raw),
        'rounded': str(rounded),
        'tuple': [parts.sign, list(parts.digits), parts.exponent],
        'calls': __state['calls'],
    }
"""
# This separate fixed-point contract exercises the supported arithmetic and rollback.
FIXED_POINT_CONTRACT = """\
__state = Hash(default_value=0, contract='con_decimal_migration', name='state')


def ____():
    __state['calls'] = 999


@__export('con_decimal_migration')
def quote(amount: int, fail: bool = False):
    __state['calls'] += amount
    raw = decimal('1.231144413344916284499393069167') * amount
    if fail:
        __state['invalid'] = raw / 0
    return {'price': str(raw), 'calls': __state['calls']}
"""


def _migrated_decimal_driver(home, source):
    export = _legacy_export_data()
    export["genesis"].extend(
        [
            {"key": f"{CONTRACT}.__code__", "value": source},
            {"key": f"{CONTRACT}.__developer__", "value": "alice"},
            {"key": f"{CONTRACT}.__owner__", "value": None},
            {"key": f"{CONTRACT}.state:calls", "value": 7},
        ]
    )
    migrated = build_legacy_migration_genesis(
        parse_legacy_export(decode_legacy_export(json.dumps(export))), _options()
    )
    assert migrated.report["contracts"][CONTRACT]["source"] == "recovered"
    driver = Driver(storage_home=home)
    for item in decode(encode(migrated.genesis))["abci_genesis"]["genesis"]:
        driver.set(item["key"], item["value"])
    driver.commit()
    return driver


def _quote(driver, amount, *, fail=False):
    return run_migrated_call(
        driver=driver,
        contract_name=CONTRACT,
        function_name="quote",
        kwargs={"amount": amount, "fail": fail},
        meter=False,
    )


def _commit(driver, result):
    for key, value in result.writes.items():
        driver.set(key, value)
    driver.commit()


def test_legacy_fractional_power_cannot_be_executed_as_v2(tmp_path):
    with _migrated_decimal_driver(tmp_path, LEGACY_DECIMAL_CONTRACT) as driver:
        rejected = _quote(driver, 2)
        assert rejected.status_code == 1
        assert "requires integers" in str(rejected.result)
        assert rejected.writes == {}
        assert driver.get(f"{CONTRACT}.state:calls") == 7


def test_migrated_fixed_point_and_storage_rollback(tmp_path):
    with _migrated_decimal_driver(tmp_path, FIXED_POINT_CONTRACT) as driver:
        # Recompilation must not replace exported state with the constructor's 999.
        assert driver.get(f"{CONTRACT}.state:calls") == 7
        first = _quote(driver, 2)
        assert first.status_code == 0, first.result
        assert first.result == {
            "price": "2.462288826689832568998786138334",
            "calls": 9,
        }
        _commit(driver, first)

        rejected = _quote(driver, 100, fail=True)
        assert rejected.status_code == 1
        assert "zero" in str(rejected.result).lower()
        assert rejected.writes == {}
        driver.rollback()
        assert driver.get(f"{CONTRACT}.state:calls") == 9
        assert driver.get(f"{CONTRACT}.state:invalid") is None

        followup = _quote(driver, 1)
        assert followup.status_code == 0, followup.result
        assert followup.result == {"price": "1.231144413344916284499393069167", "calls": 10}
        _commit(driver, followup)
        assert driver.get(f"{CONTRACT}.state:calls") == 10

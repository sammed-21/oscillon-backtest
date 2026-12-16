"""Unit tests for src/v4_hook_flags.py (pure bit-decoding, no network)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.v4_hook_flags import (
    DYNAMIC_FEE_FLAG,
    decode_hook_permissions,
    is_dynamic_fee_pool,
    verify_dynamic_fee_hook,
)


def test_zero_address_has_no_permissions_and_is_flagged():
    perms = decode_hook_permissions("0x0000000000000000000000000000000000000000")
    assert perms.is_zero_address
    assert not perms.can_override_swap_fee
    assert all(v is False for v in perms.flags.values())


def test_before_swap_bit_decoded_from_known_position():
    # bit 7 set (0x80), everything else clear — only before_swap should read true.
    addr = "0x" + ("00" * 19) + "80"
    perms = decode_hook_permissions(addr)
    assert perms.flags["before_swap"] is True
    assert perms.can_override_swap_fee is True
    assert all(v is False for name, v in perms.flags.items() if name != "before_swap")


def test_all_fourteen_flags_set_decode_independently():
    addr = "0x" + ("00" * 18) + "3f" + "ff"  # low 14 bits = 0b11_1111_1111_1111
    perms = decode_hook_permissions(addr)
    assert all(perms.flags.values())


def test_dynamic_fee_flag_is_exact_match_only():
    assert is_dynamic_fee_pool(DYNAMIC_FEE_FLAG) is True
    assert is_dynamic_fee_pool(3000) is False       # a normal static 0.3% tier
    assert is_dynamic_fee_pool(0) is False


def test_verify_dynamic_fee_hook_requires_both_conditions():
    hook_before_swap = "0x" + ("00" * 19) + "80"
    hook_no_perms = "0x" + ("11" * 20)  # nonzero, but bit 7 clear

    # Hook can override, pool fee is the dynamic sentinel -> genuinely hook-controlled.
    r = verify_dynamic_fee_hook(hook_before_swap, DYNAMIC_FEE_FLAG)
    assert r["fee_can_actually_be_hook_controlled"] is True

    # Hook has beforeSwap, but pool fee is a fixed tier -> hook can't touch the fee.
    r = verify_dynamic_fee_hook(hook_before_swap, 3000)
    assert r["fee_can_actually_be_hook_controlled"] is False

    # Pool fee is dynamic, but this hook has no beforeSwap permission -> inert for fees.
    r = verify_dynamic_fee_hook(hook_no_perms, DYNAMIC_FEE_FLAG)
    assert r["fee_can_actually_be_hook_controlled"] is False

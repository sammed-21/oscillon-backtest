"""
Uniswap v4 hook permission decoding — verify what a hook can actually do from
its address alone, and whether a pool's fee is genuinely dynamic, without
trusting any label or docs page.

v4 encodes which lifecycle callbacks a hook contract implements in the low
14 bits of its own address (enforced at hook deployment by HookMiner/CREATE2
salt-mining, and checked by the PoolManager on every call). A pool's swap fee
is only dynamic — i.e. settable per-swap by a hook's beforeSwap — if the fee
stored at pool Initialize equals the reserved DYNAMIC_FEE_FLAG; any other
value is a fixed fee tier regardless of what the hook does in beforeSwap.

Reference: Uniswap v4-core `src/libraries/Hooks.sol` and
`src/libraries/LPFeeLibrary.sol`.
"""

from __future__ import annotations

from dataclasses import dataclass

DYNAMIC_FEE_FLAG = 0x800000  # LPFeeLibrary.DYNAMIC_FEE_FLAG

# bit index (from address LSB) -> permission name, per Hooks.sol
_FLAG_BITS = {
    13: "before_initialize",
    12: "after_initialize",
    11: "before_add_liquidity",
    10: "after_add_liquidity",
    9: "before_remove_liquidity",
    8: "after_remove_liquidity",
    7: "before_swap",
    6: "after_swap",
    5: "before_donate",
    4: "after_donate",
    3: "before_swap_returns_delta",
    2: "after_swap_returns_delta",
    1: "after_add_liquidity_returns_delta",
    0: "after_remove_liquidity_returns_delta",
}


@dataclass(frozen=True)
class HookPermissions:
    address: str
    flags: dict[str, bool]

    @property
    def is_zero_address(self) -> bool:
        return int(self.address, 16) == 0

    @property
    def can_override_swap_fee(self) -> bool:
        # Dynamic per-swap fee requires beforeSwap at minimum.
        return self.flags["before_swap"]


def decode_hook_permissions(hook_address: str) -> HookPermissions:
    addr_int = int(hook_address, 16)
    flags = {name: bool(addr_int & (1 << bit)) for bit, name in _FLAG_BITS.items()}
    return HookPermissions(address=hook_address.lower(), flags=flags)


def is_dynamic_fee_pool(initialize_fee: int) -> bool:
    """True only if the pool's stored fee is the reserved dynamic-fee sentinel —
    i.e. the hook is actually allowed to set a per-swap fee, not just attached."""
    return int(initialize_fee) == DYNAMIC_FEE_FLAG


def verify_dynamic_fee_hook(hook_address: str, initialize_fee: int) -> dict:
    """One-call honesty check: is this pool *actually* capable of a dynamic,
    hook-controlled fee, or does it just have a hook attached that does
    something else (liquidity callbacks, MEV protection, etc.)?"""
    perms = decode_hook_permissions(hook_address)
    dynamic = is_dynamic_fee_pool(initialize_fee)
    return {
        "hook_address": perms.address,
        "hook_is_zero": perms.is_zero_address,
        "hook_has_before_swap": perms.flags["before_swap"],
        "pool_fee_is_dynamic_flag": dynamic,
        "fee_can_actually_be_hook_controlled": dynamic and perms.flags["before_swap"] and not perms.is_zero_address,
        "all_flags": perms.flags,
    }

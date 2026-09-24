"""See the chain with a few storage words changed, and send nothing.

``eth_call`` and ``eth_estimateGas`` take an optional third parameter, a
*state override*: a map from address to replacement balance, code or
storage words, applied to a private copy of the state for that one call
and gone afterwards.  With it a rehearsal can give a throwaway address a
token balance and a router allowance, and then run the trader's own
``execute()`` -- the balance check, the approval, the simulation, the gas
estimate, the signing -- against the real pool at the real block, without
a key that holds anything and without a single transaction.

The review of 2026-09-24 found the three bugs that stopped every live cycle
(a JSON integer the first BSC endpoint refused, the V2 return decoded from
its offset word, an approval taking the only position slot) with exactly
this: ``eth_estimateGas`` with a state override on the public BSC nodes.
Both ``bsc-dataseed.binance.org`` and ``bsc-rpc.publicnode.com`` honour the
parameter (checked the same day: an overridden USDT balance read back as
set, and a transfer of it estimated at 51,936 gas).

Nothing here can reach the network's write side.  ``OverrideRpc`` refuses
``send_raw`` outright and marks itself ``fictional``, which an armed
``EvmTrader`` refuses to be built on: a trader that decided on balances a
rehearsal invented must never be one that can send.

Where a token keeps its balances is not declared anywhere a caller can
read.  Solidity lays out ``mapping(address => uint)`` at
``keccak(key . slot)``, Vyper at ``keccak(slot . key)``, and the slot is
whatever the contract's declaration order made it -- 0 for a plain
OpenZeppelin token, 1 for BSC's USDT (an owner comes first), a hashed
namespace for OpenZeppelin 5's upgradeable tokens.  So the slot is found by
asking: write a distinctive value at each candidate and read ``balanceOf``
back through the override.  A token whose balance is computed rather than
stored (rebasing, reflection) is not found, and is reported as such.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.keccak import keccak256, selector
from ..exchanges.evm_rpc import RpcError, decode_uint

SOLIDITY = "solidity"
VYPER = "vyper"
LAYOUTS = (SOLIDITY, VYPER)

_ERC7201_ERC20 = (
    int.from_bytes(keccak256(b"openzeppelin.storage.ERC20"), "big") - 1
).to_bytes(32, "big")
ERC7201_ERC20_BASE = int.from_bytes(keccak256(_ERC7201_ERC20), "big") & ~0xFF
"""OpenZeppelin 5's namespaced ERC20 storage: balances at this slot,
allowances at the next."""

CANDIDATE_SLOTS: tuple[int, ...] = tuple(range(0, 12)) + (51, 52, 101, 102, 151, 152) + (
    ERC7201_ERC20_BASE,
    ERC7201_ERC20_BASE + 1,
)
"""Where tokens have been seen to keep their mappings: the first dozen
declaration slots, the gaps older upgradeable contracts left (51, 101,
151), and OpenZeppelin 5's namespace."""

PROBE_VALUE = 0x5EED_0000_0000_0000_0000_0000_0000_0000_0000_1234
"""Written into a candidate slot and looked for in the answer: no real
balance or allowance is this number."""

BALANCE_OF = selector("balanceOf(address)")
ALLOWANCE = selector("allowance(address,address)")


class ReadOnlyRpc(RuntimeError):
    """Something tried to broadcast through a view of the chain that is not real."""


def _pad(value: str | int) -> str:
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"negative word {value}")
        return f"{value:064x}"
    body = value.lower().removeprefix("0x")
    if len(body) > 64:
        raise ValueError(f"not a word: {value!r}")
    return body.rjust(64, "0")


def word(value: int) -> str:
    """A 32-byte storage value, as a state override takes it."""
    return "0x" + _pad(value)


def mapping_slot(key: str, slot: int, layout: str = SOLIDITY) -> str:
    """The storage key of ``mapping[key]`` declared at ``slot``."""
    if layout == SOLIDITY:
        data = _pad(key) + _pad(slot)
    elif layout == VYPER:
        data = _pad(slot) + _pad(key)
    else:
        raise ValueError(f"unknown storage layout {layout!r}")
    return "0x" + keccak256(bytes.fromhex(data)).hex()


def nested_slot(outer: str, inner: str, slot: int, layout: str = SOLIDITY) -> str:
    """The storage key of ``mapping[outer][inner]`` declared at ``slot``:
    an allowance, with ``outer`` the owner and ``inner`` the spender."""
    first = mapping_slot(outer, slot, layout)
    if layout == SOLIDITY:
        data = _pad(inner) + _pad(first)
    else:
        data = _pad(first) + _pad(inner)
    return "0x" + keccak256(bytes.fromhex(data)).hex()


@dataclass(frozen=True)
class StorageSlot:
    """Where one token keeps one mapping, as found by probing."""

    slot: int
    layout: str


def merge(*overrides: dict) -> dict:
    """One override from several, storage words combined per address.

    A later ``balance`` for the same address replaces an earlier one; a
    later word at the same storage key replaces the earlier word.
    """
    merged: dict[str, dict] = {}
    for override in overrides:
        for address, change in (override or {}).items():
            key = address.lower()
            target = merged.setdefault(key, {})
            for field, value in change.items():
                if field in ("stateDiff", "state"):
                    target.setdefault(field, {}).update(value)
                else:
                    target[field] = value
    return merged


def balance_override(token: str, holder: str, amount: int, slot: StorageSlot) -> dict:
    return {token: {"stateDiff": {mapping_slot(holder, slot.slot, slot.layout): word(amount)}}}


def allowance_override(
    token: str, owner: str, spender: str, amount: int, slot: StorageSlot
) -> dict:
    return {
        token: {
            "stateDiff": {nested_slot(owner, spender, slot.slot, slot.layout): word(amount)}
        }
    }


def native_override(holder: str, wei: int) -> dict:
    return {holder: {"balance": hex(wei)}}


class OverrideRpc:
    """A live RPC client whose calls and estimates see ``overrides``.

    Everything that reads through ``eth_call`` or ``eth_estimateGas`` sees
    the overridden state; everything else (chain id, nonce, fees, identity,
    receipts) is the real chain's answer, delegated unchanged.  The native
    balance of an overridden address reads back as its override, so a gas
    preflight agrees with the estimate it is checking.  ``send_raw`` raises.
    """

    fictional = True

    def __init__(self, rpc: object, overrides: dict | None = None) -> None:
        self._rpc = rpc
        self.overrides = merge(overrides or {})

    def __getattr__(self, name: str) -> object:
        # Public reads only: the transport underneath (``_result``,
        # ``_post``) would reach eth_sendRawTransaction around ``send_raw``.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._rpc, name)

    def with_overrides(self, *more: dict) -> "OverrideRpc":
        """A second view: these overrides as well as the ones already held."""
        return OverrideRpc(self._rpc, merge(self.overrides, *more))

    async def _overridden(self, chain: str, method: str, params: list) -> object:
        return await self._rpc._result(chain, method, [*params, self.overrides])

    async def call(self, chain: str, to: str, data: str, block_tag: str = "latest") -> str:
        return str(await self._overridden(chain, "eth_call", [{"to": to, "data": data}, block_tag]))

    async def call_from(self, chain: str, transaction: dict) -> str:
        return str(await self._overridden(chain, "eth_call", [transaction, "latest"]))

    async def estimate_gas(self, chain: str, transaction: dict) -> int:
        return int(str(await self._overridden(chain, "eth_estimateGas", [transaction, "latest"])), 16)

    async def native_balance(self, chain: str, address: str, block_tag: str = "latest") -> int:
        change = self.overrides.get(address.lower(), {})
        if "balance" in change:
            return int(str(change["balance"]), 16)
        return await self._rpc.native_balance(chain, address, block_tag)

    async def send_raw(self, chain: str, raw_hex: str) -> str:
        raise ReadOnlyRpc(
            "refused: this RPC shows the chain with made-up balances and can never broadcast"
        )


async def _probe(rpc: object, chain: str, token: str, data: str, key: str) -> bool:
    view = OverrideRpc(rpc, {token: {"stateDiff": {key: word(PROBE_VALUE)}}})
    try:
        return decode_uint(await view.call(chain, token, data)) == PROBE_VALUE
    except (RpcError, ValueError):
        return False


async def find_balance_slot(
    rpc: object, chain: str, token: str, holder: str
) -> StorageSlot | None:
    """Where ``token`` stores ``balanceOf``, or ``None`` if no candidate is it."""
    data = BALANCE_OF + _pad(holder)
    for layout in LAYOUTS:
        for slot in CANDIDATE_SLOTS:
            if await _probe(rpc, chain, token, data, mapping_slot(holder, slot, layout)):
                return StorageSlot(slot, layout)
    return None


async def find_allowance_slot(
    rpc: object, chain: str, token: str, owner: str, spender: str
) -> StorageSlot | None:
    """Where ``token`` stores ``allowance``, or ``None`` if no candidate is it."""
    data = ALLOWANCE + _pad(owner) + _pad(spender)
    for layout in LAYOUTS:
        for slot in CANDIDATE_SLOTS:
            if await _probe(rpc, chain, token, data, nested_slot(owner, spender, slot, layout)):
                return StorageSlot(slot, layout)
    return None

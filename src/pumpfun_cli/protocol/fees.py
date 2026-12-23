"""Fees pump.fun charges on curve and PumpSwap trades, and quotes net of them.

The pump fees program keeps one FeeConfig per trading program. It holds a list
of market-cap tiers for SOL-quoted coins, another for USDC-quoted ones, and one
flat rate for coins priced in anything else. A coin launched with its own
creator fee pays that instead of the tier's.
"""

import struct
from dataclasses import dataclass, replace

from solders.pubkey import Pubkey

from pumpfun_cli.protocol.client import RpcClient
from pumpfun_cli.protocol.contracts import USDC_MINT
from pumpfun_cli.protocol.quote import is_sol

_BPS = 10_000
# `supply` sits at this offset in SPL Token and Token-2022 mints alike.
_MINT_SUPPLY_OFFSET = 36
# FeeConfig: discriminator, bump u8, admin, flat_fees (pools pump.fun didn't create).
_FEE_TIERS_OFFSET = 8 + 1 + 32 + 24
_FEES_FORMAT = "<QQQ"  # lp, protocol, creator
_TIER_SIZE = 16 + 24  # market cap threshold u128, fees


@dataclass(frozen=True)
class Fees:
    """What one trade pays, in basis points."""

    lp: int
    protocol: int
    creator: int

    @property
    def total(self) -> int:
        return self.lp + self.protocol + self.creator

    def on(self, amount: int) -> int:
        """Raw units charged on `amount`; the program rounds each fee up."""
        return sum(-(-amount * bps // _BPS) for bps in (self.lp, self.protocol, self.creator))

    def net_of_buy(self, spendable: int) -> int:
        """The part of `spendable` that reaches the reserves; the rest pays the fees."""
        net = spendable * _BPS // (_BPS + self.total)
        return max(0, net - max(0, net + self.on(net) - spendable))

    def net_of_sell(self, gross: int) -> int:
        """What a sell that takes `gross` out of the reserves pays the seller."""
        return max(0, gross - self.on(gross))


def parse_fee_config(data: bytes) -> dict:
    """Decode a FeeConfig: `sol` and `usdc` tiers as (threshold, Fees), and `other` Fees."""
    offset = _FEE_TIERS_OFFSET
    config: dict = {}
    for name in ("sol", "usdc"):
        count = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        config[name] = [
            (
                int.from_bytes(data[at : at + 16], "little"),
                Fees(*struct.unpack_from(_FEES_FORMAT, data, at + 16)),
            )
            for at in range(offset, offset + count * _TIER_SIZE, _TIER_SIZE)
        ]
        offset += count * _TIER_SIZE
    config["other"] = Fees(*struct.unpack_from(_FEES_FORMAT, data, offset))
    return config


def trade_fees(
    config: dict, quote_mint: Pubkey, market_cap: int, creator_fee_bps: int | None
) -> Fees:
    """The fees on a coin at `market_cap`, in raw units of its quote asset."""
    if is_sol(quote_mint) or quote_mint == USDC_MINT:
        tiers = config["sol" if is_sol(quote_mint) else "usdc"]
        reached = [fees for threshold, fees in tiers if market_cap >= threshold]
        fees = reached[-1] if reached else tiers[0][1]
    else:
        fees = config["other"]
    return replace(fees, creator=creator_fee_bps) if creator_fee_bps else fees


async def fetch_fee_config(client: RpcClient, address: Pubkey) -> dict:
    """Read and decode a FeeConfig.

    Raises:
        RuntimeError: If the account cannot be read
    """
    resp = await client.get_account_info(address)
    if not resp.value:
        raise RuntimeError(f"Fee config account not found: {address}")
    return parse_fee_config(bytes(resp.value.data))


async def fetch_mint_supply(client: RpcClient, mint: Pubkey) -> int:
    """A mint's supply in raw units.

    Raises:
        RuntimeError: If the mint does not exist
    """
    resp = await client.get_account_info(mint)
    if not resp.value:
        raise RuntimeError(f"Mint account not found: {mint}")
    return struct.unpack_from("<Q", bytes(resp.value.data), _MINT_SUPPLY_OFFSET)[0]

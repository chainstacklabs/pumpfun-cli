"""Launch: guards run before anything is sent, then create (and buy)."""

from unittest.mock import patch

import pytest
from solders.pubkey import Pubkey

from pumpfun_cli.core.launch import launch_token
from pumpfun_cli.protocol.address import find_ata, find_fee_config, find_holder_rewards
from pumpfun_cli.protocol.contracts import (
    BUY_EXACT_QUOTE_IN_V2_DISCRIMINATOR,
    CREATE_V2_DISCRIMINATOR,
    EXTEND_ACCOUNT_DISCRIMINATOR,
    PUMP_GLOBAL,
    PUMP_PROGRAM,
    TOKEN_2022_PROGRAM,
    TOKEN_PROGRAM,
    USDC_MINT,
)
from pumpfun_cli.protocol.fees import Fees
from tests.test_core.helpers import (
    T22_QUOTE,
    FakeClient,
    add_quote_control,
    build_fee_config_data,
    build_global_data,
)


def _chain(**global_overrides):
    client = FakeClient()
    client.add(PUMP_GLOBAL, build_global_data(**global_overrides))
    # A SOL coin opens at about 28 SOL of market cap, a USDC one at about 4,660 USDC.
    sol = [(0, (0, 95, 30)), (100 * 10**9, (0, 40, 20))]
    usdc = [(0, (0, 80, 10)), (1_000 * 10**6, (0, 60, 25))]
    client.add(find_fee_config(), build_fee_config_data(sol, usdc, (0, 50, 50)))
    add_quote_control(client, {T22_QUOTE: 7_000_000})
    client.add_mint(T22_QUOTE, 6, TOKEN_2022_PROGRAM)
    return client


URI = "https://example.com/m.json"


async def _launch(client, tmp_keystore, **kwargs):
    with patch("pumpfun_cli.core.launch.RpcClient", return_value=client):
        return await launch_token(
            "http://rpc", tmp_keystore, "testpass", "Name", "TKR", URI, **kwargs
        )


def _pump(client):
    return [i for i in client.sent[0]["instructions"] if i.program_id == PUMP_PROGRAM]


async def test_create_only(tmp_keystore):
    client = _chain()
    result = await _launch(client, tmp_keystore)
    assert result["action"] == "launch"
    assert result["quote_symbol"] == "SOL"
    assert result["metadata_uri"] == URI
    ixs = _pump(client)
    assert [bytes(i.data[:8]) for i in ixs] == [
        CREATE_V2_DISCRIMINATOR,
        EXTEND_ACCOUNT_DISCRIMINATOR,
    ]
    assert len(client.sent[0]["signers"]) == 2


async def test_create_and_buy_in_one_transaction(tmp_keystore):
    # Coins pay the fee tiers' creator fee, whatever Global's says.
    client = _chain(creator_fee_basis_points=5)
    result = await _launch(client, tmp_keystore, initial_buy=0.5, slippage=10)
    assert len(client.sent) == 1
    buy = _pump(client)[-1]
    assert bytes(buy.data[:8]) == BUY_EXACT_QUOTE_IN_V2_DISCRIMINATOR
    spend = int.from_bytes(bytes(buy.data[8:16]), "little")
    floor = int.from_bytes(bytes(buy.data[16:24]), "little")
    priced = Fees(lp=0, protocol=95, creator=30).net_of_buy(spend) - 1
    expected = priced * 1_073_000_000_000_000 // (30_000_000_000 + priced)
    assert spend == 500_000_000
    assert floor == expected * 90 // 100
    assert result["expected_tokens"] == expected / 1e6


async def test_holder_reward_buy_targets_the_holder_rewards_vault(tmp_keystore):
    from pumpfun_cli.protocol.address import derive_creator_vault

    client = _chain()
    await _launch(client, tmp_keystore, initial_buy=0.1, is_holder_reward=True)
    create, _, buy = _pump(client)
    mint = create.accounts[0].pubkey
    assert bytes(create.data)[-1] == 1
    assert buy.accounts[16].pubkey == derive_creator_vault(find_holder_rewards(mint))


async def test_usdc_opening_buy_uses_the_usdc_tier_it_opens_in(tmp_keystore: str) -> None:
    from pathlib import Path

    from pumpfun_cli.crypto import decrypt_keypair

    user = decrypt_keypair(Path(tmp_keystore), "testpass").pubkey()
    client = _chain(whitelisted_quote_mints=[USDC_MINT])
    client.token_balances[find_ata(user, USDC_MINT, TOKEN_PROGRAM)] = 10_000_000
    result = await _launch(client, tmp_keystore, initial_buy=2, quote_mint_str=str(USDC_MINT))
    priced = Fees(lp=0, protocol=60, creator=25).net_of_buy(2_000_000) - 1
    expected = priced * 1_073_000_000_000_000 // (5_000_000_000 + priced)
    assert result["expected_tokens_raw"] == expected
    assert result["creator_fee_bps"] == 0


@pytest.mark.parametrize("requested,stored", [(100, 100), (None, 30), (0, 30)])
async def test_custom_quote_uses_the_creator_fee_pump_fun_stores(
    tmp_keystore: str, requested: int | None, stored: int
) -> None:
    from pathlib import Path

    from pumpfun_cli.crypto import decrypt_keypair

    user = decrypt_keypair(Path(tmp_keystore), "testpass").pubkey()
    client = _chain()
    client.token_balances[find_ata(user, T22_QUOTE, TOKEN_2022_PROGRAM)] = 10_000_000
    result = await _launch(
        client,
        tmp_keystore,
        initial_buy=2,
        quote_mint_str=str(T22_QUOTE),
        creator_fee_bps=requested,
    )
    assert result["creator_fee_bps"] == stored
    # The coin's own creator fee replaces the 0.5% others pay.
    priced = Fees(lp=0, protocol=50, creator=stored).net_of_buy(2_000_000) - 1
    expected = priced * 1_073_000_000_000_000 // (7_000_000 + priced)
    assert result["expected_tokens_raw"] == expected
    create, _, buy = _pump(client)
    assert create.accounts[16].pubkey == T22_QUOTE
    assert int.from_bytes(bytes(buy.data[8:16]), "little") == 2_000_000


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"creator_fee_bps": 100}, "store 0"),
        ({"is_mayhem": True, "quote_mint_str": str(USDC_MINT)}, "Mayhem"),
        ({"quote_mint_str": str(Pubkey.new_unique())}, "admit"),
        ({"quote_mint_str": str(T22_QUOTE), "creator_fee_bps": 900}, "maximum"),
        ({"quote_mint_str": str(T22_QUOTE), "creator_fee_bps": 10}, "minimum"),
    ],
)
async def test_refused_before_sending(tmp_keystore, kwargs, message):
    client = _chain()
    client.add_mint(Pubkey.new_unique(), 6)
    with pytest.raises(ValueError, match=message):
        await _launch(client, tmp_keystore, **kwargs)
    assert client.sent == []


async def test_holder_reward_disabled(tmp_keystore):
    client = _chain(is_holder_reward_enabled=False)
    result = await _launch(client, tmp_keystore, is_holder_reward=True)
    assert result["error"] == "holder_reward_disabled"
    assert client.sent == []


async def test_custom_quote_buy_needs_the_asset(tmp_keystore):
    client = _chain()
    result = await _launch(client, tmp_keystore, initial_buy=2, quote_mint_str=str(T22_QUOTE))
    assert result["error"] == "insufficient_balance"
    assert client.sent == []


async def test_create_carries_the_uri(tmp_keystore):
    client = _chain()
    await _launch(client, tmp_keystore)
    create = _pump(client)[0]
    assert URI.encode() in bytes(create.data)

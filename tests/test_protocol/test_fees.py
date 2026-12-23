"""Fee tiers and the program's fee rounding."""

import pytest

from pumpfun_cli.protocol.contracts import USDC_MINT, WSOL_MINT
from pumpfun_cli.protocol.fees import Fees, parse_fee_config, trade_fees
from tests.test_core.helpers import (
    POOL_SOL_TIERS,
    POOL_USDC_TIERS,
    T22_QUOTE,
    build_fee_config_data,
)

CONFIG = parse_fee_config(build_fee_config_data(POOL_SOL_TIERS, POOL_USDC_TIERS, (20, 5, 5)))


@pytest.mark.parametrize(
    "quote,market_cap,own_fee,expected",
    [
        (WSOL_MINT, 0, 0, Fees(2, 93, 30)),
        (WSOL_MINT, 420 * 10**9 - 1, 0, Fees(2, 93, 30)),
        (WSOL_MINT, 420 * 10**9, 0, Fees(20, 5, 95)),
        (WSOL_MINT, 10**15, None, Fees(20, 5, 90)),
        (USDC_MINT, 60 * 10**9, 0, Fees(20, 5, 95)),
        (T22_QUOTE, 10**15, 0, Fees(20, 5, 5)),
        (T22_QUOTE, 10**15, 30, Fees(20, 5, 30)),
    ],
)
def test_trade_fees(quote, market_cap, own_fee, expected):
    assert trade_fees(CONFIG, quote, market_cap, own_fee) == expected


def test_each_fee_rounds_up_on_its_own():
    assert Fees(0, 95, 30).on(1) == 2
    assert Fees(0, 95, 30).net_of_sell(1) == 0


@pytest.mark.parametrize("spend", [1, 2, 81, 999, 1_000_000, 123_456_789])
def test_a_buy_never_costs_more_than_the_spend(spend):
    fees = Fees(0, 95, 30)
    net = fees.net_of_buy(spend)
    assert net >= 0
    assert net + fees.on(net) <= max(spend, 2)

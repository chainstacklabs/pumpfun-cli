"""Bonding-curve trades, payouts and migration.

Amounts are in the coin's quote asset: SOL for most coins, or whatever mint
the curve records (USDC and others). Every result names that asset in
`quote_mint` / `quote_symbol`.
"""

from dataclasses import replace
from pathlib import Path

from solders.pubkey import Pubkey
from spl.token.instructions import create_idempotent_associated_token_account

from pumpfun_cli.core.amounts import (
    amount_fields,
    close_if_emptied,
    confirmed_quote_received,
    confirmed_token_delta,
    received_fields,
    to_raw,
)
from pumpfun_cli.core.validate import invalid_pubkey_error, parse_pubkey
from pumpfun_cli.crypto import decrypt_keypair
from pumpfun_cli.protocol.address import (
    derive_amm_creator_vault,
    derive_bonding_curve,
    derive_creator_vault,
    find_ata,
    find_fee_config,
    find_user_volume_accumulator,
)
from pumpfun_cli.protocol.client import (
    RpcClient,
    TransactionExpiredError,
    TransactionFailedError,
    TransactionNotSentError,
)
from pumpfun_cli.protocol.contracts import (
    ATA_RENT_LAMPORTS,
    LAMPORTS_PER_SOL,
    PUMP_BUY_COMPUTE_UNITS,
    PUMP_NON_SOL_TRADE_COMPUTE_UNITS,
    PUMP_SELL_COMPUTE_UNITS,
    PUMP_SLIPPAGE_ERROR_CODES,
    SOL_RENT_EXEMPT_MIN,
    TOKEN_DECIMALS,
    WSOL_MINT,
)
from pumpfun_cli.protocol.creator_fees import (
    WaitingCurve,
    WaitingPool,
    find_waiting_creator_fees,
)
from pumpfun_cli.protocol.curve import (
    calculate_buy_tokens_out,
    calculate_sell_quote_out,
    curve_market_cap,
    get_token_price,
    max_sell_within_real_reserves,
    parse_bonding_curve,
)
from pumpfun_cli.protocol.fees import Fees, fetch_fee_config, trade_fees
from pumpfun_cli.protocol.instructions import (
    build_buy_exact_quote_in_v2_instruction,
    build_claim_cashback_v2_instruction,
    build_close_volume_accumulator_instruction,
    build_collect_coin_creator_fee_instruction,
    build_collect_creator_fee_v2_instruction,
    build_migrate_v2_instruction,
    build_pumpswap_sweep_creator_fee_instruction,
    build_sell_v2_instruction,
    build_sweep_creator_fee_instruction,
)
from pumpfun_cli.protocol.pumpswap import get_token_program_id
from pumpfun_cli.protocol.quote import (
    fetch_global,
    get_mint_info,
    is_sol,
    normalize_quote_mint,
    quote_symbol,
)

DEFAULT_PRIORITY_FEE = 200_000
# pump.fun NotEnoughTokensToBuy: the buy asks for more tokens than the curve has left.
_NOT_ENOUGH_TOKENS_TO_BUY = 6021


def _estimate_buy_required_lamports(
    sol_lamports: int,
    priority_fee: int,
    compute_units: int,
) -> int:
    """Estimate total lamports required for a buy transaction."""
    fee_lamports = priority_fee * compute_units // 1_000_000
    return sol_lamports + fee_lamports + ATA_RENT_LAMPORTS + SOL_RENT_EXEMPT_MIN


def _signature_note(exc: TransactionFailedError) -> str:
    """The failed transaction's signature, to append to an error message."""
    return f" Signature: {exc.signature}" if exc.signature else ""


def _handle_tx_error(exc: TransactionFailedError, slippage_codes: set[int]) -> dict:
    """Convert a TransactionFailedError into a structured error dict."""
    signature = _signature_note(exc)
    if exc.error_code in slippage_codes:
        return {
            "error": "slippage",
            "message": f"Transaction failed: slippage tolerance exceeded.{signature}",
            "error_code": exc.error_code,
        }
    return {
        "error": "tx_error",
        "message": f"Transaction failed on-chain: {exc.raw_error}{signature}",
        "error_code": exc.error_code,
    }


def _tx_result(action: str, sig: str, confirm: bool, **fields) -> dict:
    result = {
        "action": action,
        **fields,
        "signature": sig,
        "explorer": f"https://solscan.io/tx/{sig}",
    }
    result["confirmed"] = confirm
    return result


async def _read_curve(client: RpcClient, mint: Pubkey) -> dict | None:
    """The coin's decoded bonding curve and the `slot` it was read at, or None if it has none."""
    resp = await client.get_account_info(derive_bonding_curve(mint))
    if not resp.value:
        return None
    return {**parse_bonding_curve(bytes(resp.value.data)), "slot": resp.context.slot}


async def _curve_fees(client: RpcClient, state: dict, user: Pubkey) -> Fees:
    """The fees `user` pays to trade on this curve now.

    In the slot a coin is created, everyone but its creator also pays the
    block 0 tax, on top of the protocol fee.
    """
    config = await fetch_fee_config(client, find_fee_config())
    fees = trade_fees(
        config, state["quote_mint"], curve_market_cap(state), state["creator_fee_bps"]
    )
    if state["slot"] <= state["created_at_slot"] and user != state["tax_exempt_creator"]:
        tax = (await fetch_global(client)).get("block0_tax_bps", 0)
        fees = replace(fees, protocol=fees.protocol + tax)
    return fees


async def _resolve_quote_arg(
    client: RpcClient, quote_mint_str: str | None
) -> tuple[Pubkey, Pubkey]:
    """(quote mint, its token program) for an optional --quote-mint flag; SOL by default."""
    quote_mint = WSOL_MINT
    if quote_mint_str:
        parsed = parse_pubkey(quote_mint_str, "quote mint")
        if parsed is None:
            raise ValueError(f"Invalid quote mint: {quote_mint_str}")
        quote_mint = normalize_quote_mint(parsed)
    quote_program, _ = await get_mint_info(client, quote_mint)
    return quote_mint, quote_program


async def buy_token(
    rpc_url: str,
    keystore_path: str,
    password: str,
    mint_str: str,
    amount: float,
    slippage: int = 15,
    confirm: bool = False,
    priority_fee: int | None = None,
    compute_units: int | None = None,
    dry_run: bool = False,
) -> dict:
    """Spend exactly `amount` of the coin's quote asset on its bonding curve (buy_exact_quote_in_v2)."""
    keypair = decrypt_keypair(Path(keystore_path), password)
    mint = parse_pubkey(mint_str, "mint address")
    if mint is None:
        return invalid_pubkey_error(mint_str, "mint address")
    client = RpcClient(rpc_url)
    try:
        state = await _read_curve(client, mint)
        if state is None:
            return {"error": "not_found", "message": f"No bonding curve for {mint_str}"}
        if state["complete"]:
            return {"error": "graduated", "message": "Token has graduated to PumpSwap."}
        if state["creator"] is None:
            return {
                "error": "legacy_curve",
                "message": "This coin's bonding curve predates the creator field and cannot be traded.",
            }

        quote_mint = state["quote_mint"]
        symbol = quote_symbol(quote_mint)
        quote_program, quote_decimals = await get_mint_info(client, quote_mint)
        base_program = await get_token_program_id(client, mint)
        user = keypair.pubkey()

        amount_raw = to_raw(amount, quote_decimals)
        fees = await _curve_fees(client, state, user)
        tokens_out = calculate_buy_tokens_out(state, fees.net_of_buy(amount_raw))
        # The program rejects a zero floor (6020), so 100% slippage still asks for one unit.
        min_tokens_out = max(1, int(tokens_out * (100 - slippage) / 100))

        eff_priority_fee = priority_fee if priority_fee is not None else DEFAULT_PRIORITY_FEE
        default_units = (
            PUMP_BUY_COMPUTE_UNITS if is_sol(quote_mint) else PUMP_NON_SOL_TRADE_COMPUTE_UNITS
        )
        eff_compute_units = compute_units if compute_units is not None else default_units
        sol_spend = amount_raw if is_sol(quote_mint) else 0
        required_lamports = _estimate_buy_required_lamports(
            sol_spend, eff_priority_fee, eff_compute_units
        )
        wallet_balance = await client.get_balance(user)
        quote_balance = None
        if not is_sol(quote_mint):
            quote_balance = await client.get_token_account_balance(
                find_ata(user, quote_mint, quote_program)
            )

        shortfall = None
        if wallet_balance < required_lamports:
            shortfall = (
                f"Wallet has {wallet_balance / LAMPORTS_PER_SOL:.6f} SOL"
                f" but trade requires ~{required_lamports / LAMPORTS_PER_SOL:.6f} SOL"
            )
        elif quote_balance is not None and quote_balance < amount_raw:
            shortfall = (
                f"Wallet holds {quote_balance / 10**quote_decimals} {symbol}"
                f" but the buy spends {amount} {symbol}"
            )

        if dry_run:
            spot_price = get_token_price(state, quote_decimals)
            expected_tokens = tokens_out / 10**TOKEN_DECIMALS
            effective_price = amount / expected_tokens if expected_tokens > 0 else 0
            price_impact = (
                (effective_price - spot_price) / spot_price * 100 if spot_price > 0 else 0
            )
            result = {
                "dry_run": True,
                "action": "buy",
                "venue": "bonding_curve",
                "mint": mint_str,
                "quote_mint": str(quote_mint),
                "quote_symbol": symbol,
                **amount_fields("quote_in", amount_raw, quote_decimals),
                **amount_fields("expected_tokens", tokens_out, TOKEN_DECIMALS),
                "effective_price": effective_price,
                "spot_price": spot_price,
                "price_impact_pct": round(price_impact, 4),
                **amount_fields("min_tokens_out", min_tokens_out, TOKEN_DECIMALS),
                "slippage_pct": slippage,
            }
            if shortfall:
                result["balance_warning"] = shortfall
            return result

        if shortfall:
            return {
                "error": "insufficient_balance",
                "message": f"Insufficient balance. {shortfall}.",
                "available_sol": wallet_balance / LAMPORTS_PER_SOL,
                "required_sol": required_lamports / LAMPORTS_PER_SOL,
            }

        ixs = [create_idempotent_associated_token_account(user, user, mint, base_program)]
        ixs.append(
            build_buy_exact_quote_in_v2_instruction(
                mint=mint,
                creator=state["creator"],
                user=user,
                spendable_quote_in=amount_raw,
                min_tokens_out=min_tokens_out,
                quote_mint=quote_mint,
                base_token_program=base_program,
                quote_token_program=quote_program,
                is_mayhem_mode=state["is_mayhem_mode"],
            )
        )

        try:
            sig = await client.send_tx(
                ixs,
                [keypair],
                confirm=confirm,
                priority_fee=eff_priority_fee,
                compute_units=eff_compute_units,
            )
        except TransactionFailedError as exc:
            if exc.error_code == _NOT_ENOUGH_TOKENS_TO_BUY:
                left = state["real_token_reserves"] / 10**TOKEN_DECIMALS
                return {
                    "error": "exceeds_curve",
                    "message": (
                        f"The buy asks for more than the {left:.6f} tokens left on the"
                        f" bonding curve. Spend less {symbol}.{_signature_note(exc)}"
                    ),
                    "error_code": exc.error_code,
                    **amount_fields(
                        "curve_tokens_left", state["real_token_reserves"], TOKEN_DECIMALS
                    ),
                }
            return _handle_tx_error(exc, PUMP_SLIPPAGE_ERROR_CODES)
        received = await confirmed_token_delta(client, sig, user, mint) if confirm else None
        return _tx_result(
            "buy",
            sig,
            confirm,
            venue="bonding_curve",
            mint=mint_str,
            quote_mint=str(quote_mint),
            quote_symbol=symbol,
            **amount_fields("quote_spent", amount_raw, quote_decimals),
            **received_fields("tokens_received", received, tokens_out, TOKEN_DECIMALS),
        )
    finally:
        await client.close()


async def sell_token(
    rpc_url: str,
    keystore_path: str,
    password: str,
    mint_str: str,
    amount_str: str,
    slippage: int = 15,
    confirm: bool = False,
    priority_fee: int | None = None,
    compute_units: int | None = None,
    dry_run: bool = False,
) -> dict:
    """Sell tokens into the coin's bonding curve (sell_v2), paid in its quote asset."""
    keypair = decrypt_keypair(Path(keystore_path), password)
    mint = parse_pubkey(mint_str, "mint address")
    if mint is None:
        return invalid_pubkey_error(mint_str, "mint address")
    client = RpcClient(rpc_url)
    try:
        state = await _read_curve(client, mint)
        if state is None:
            return {"error": "not_found", "message": f"No bonding curve for {mint_str}"}
        if state["complete"]:
            return {"error": "graduated", "message": "Token has graduated to PumpSwap."}
        if state["creator"] is None:
            return {
                "error": "legacy_curve",
                "message": "This coin's bonding curve predates the creator field and cannot be traded.",
            }

        quote_mint = state["quote_mint"]
        symbol = quote_symbol(quote_mint)
        quote_program, quote_decimals = await get_mint_info(client, quote_mint)
        base_program = await get_token_program_id(client, mint)
        user = keypair.pubkey()
        user_ata = find_ata(user, mint, base_program)

        holding = await client.get_token_account(user_ata)
        actual_balance = holding.amount
        if amount_str.lower() == "all":
            token_amount = actual_balance
        else:
            token_amount = to_raw(amount_str, TOKEN_DECIMALS)
            if actual_balance < token_amount:
                return {
                    "error": "insufficient_balance",
                    "message": (
                        f"Insufficient token balance. Have"
                        f" {actual_balance / 10**TOKEN_DECIMALS:.6f} tokens,"
                        f" need {token_amount / 10**TOKEN_DECIMALS:.6f} tokens."
                    ),
                    "available_tokens": actual_balance / 10**TOKEN_DECIMALS,
                    "required_tokens": token_amount / 10**TOKEN_DECIMALS,
                }

        if token_amount <= 0:
            return {"error": "no_tokens", "message": "No tokens to sell."}

        # The curve pays a sell out of its real reserves; sell what they cover.
        sellable = max_sell_within_real_reserves(state, token_amount)
        if sellable == 0:
            return {
                "error": "curve_short",
                "message": (
                    "The bonding curve's real reserves can't pay anything for these"
                    " tokens now. Nothing was sent."
                ),
            }
        kept = token_amount - sellable
        token_amount = sellable
        partial = amount_fields("tokens_kept", kept, TOKEN_DECIMALS) if kept else {}

        fees = await _curve_fees(client, state, user)
        quote_out = fees.net_of_sell(calculate_sell_quote_out(state, token_amount))
        min_quote_out = max(1, int(quote_out * (1 - slippage / 100)))

        if dry_run:
            spot_price = get_token_price(state, quote_decimals)
            tokens_human = token_amount / 10**TOKEN_DECIMALS
            quote_out_human = quote_out / 10**quote_decimals
            effective_price = quote_out_human / tokens_human if tokens_human > 0 else 0
            price_impact = (
                (effective_price - spot_price) / spot_price * 100 if spot_price > 0 else 0
            )
            return {
                "dry_run": True,
                "action": "sell",
                "venue": "bonding_curve",
                "mint": mint_str,
                "quote_mint": str(quote_mint),
                "quote_symbol": symbol,
                **amount_fields("tokens_in", token_amount, TOKEN_DECIMALS),
                **amount_fields("expected_quote", quote_out, quote_decimals),
                "effective_price": effective_price,
                "spot_price": spot_price,
                "price_impact_pct": round(price_impact, 4),
                **amount_fields("min_quote_out", min_quote_out, quote_decimals),
                "slippage_pct": slippage,
                **partial,
            }

        ixs = []
        # A SOL coin pays out in native SOL; its quote account is only seed-checked.
        if not is_sol(quote_mint):
            ixs.append(
                create_idempotent_associated_token_account(user, user, quote_mint, quote_program)
            )
        ixs.append(
            build_sell_v2_instruction(
                mint=mint,
                creator=state["creator"],
                user=user,
                token_amount=token_amount,
                min_quote_out=min_quote_out,
                quote_mint=quote_mint,
                base_token_program=base_program,
                quote_token_program=quote_program,
                is_mayhem_mode=state["is_mayhem_mode"],
            )
        )
        empty_ixs, closed = close_if_emptied(
            user=user,
            mint=mint,
            account=user_ata,
            token_program=base_program,
            holding=holding,
            sold=token_amount,
        )
        ixs.extend(empty_ixs)

        try:
            sig = await client.send_tx(
                ixs,
                [keypair],
                confirm=confirm,
                priority_fee=priority_fee if priority_fee is not None else DEFAULT_PRIORITY_FEE,
                compute_units=compute_units
                if compute_units is not None
                else (
                    PUMP_SELL_COMPUTE_UNITS
                    if is_sol(quote_mint)
                    else PUMP_NON_SOL_TRADE_COMPUTE_UNITS
                ),
            )
        except TransactionFailedError as exc:
            return _handle_tx_error(exc, PUMP_SLIPPAGE_ERROR_CODES)
        received = (
            await confirmed_quote_received(
                client,
                sig,
                user,
                quote_mint,
                sol_quote=is_sol(quote_mint),
                rent_returned=closed.get("rent_recovered_sol_raw", 0),
            )
            if confirm
            else None
        )
        return _tx_result(
            "sell",
            sig,
            confirm,
            venue="bonding_curve",
            mint=mint_str,
            quote_mint=str(quote_mint),
            quote_symbol=symbol,
            **amount_fields("tokens_sold", token_amount, TOKEN_DECIMALS),
            **received_fields("quote_received", received, quote_out, quote_decimals),
            **partial,
            **closed,
        )
    finally:
        await client.close()


async def claim_cashback(
    rpc_url: str,
    keystore_path: str,
    password: str,
    quote_mint_str: str | None = None,
    confirm: bool = False,
    priority_fee: int | None = None,
    compute_units: int | None = None,
) -> dict:
    """Claim cashback accrued in one quote asset (SOL by default)."""
    keypair = decrypt_keypair(Path(keystore_path), password)
    user = keypair.pubkey()
    client = RpcClient(rpc_url)
    try:
        quote_mint, quote_program = await _resolve_quote_arg(client, quote_mint_str)
        accumulator = await client.get_account_info(find_user_volume_accumulator(user))
        if not accumulator.value:
            return {
                "error": "no_accumulator",
                "message": "This wallet has no volume accumulator, so there is no cashback.",
            }
        ixs = []
        if not is_sol(quote_mint):
            ixs.append(
                create_idempotent_associated_token_account(user, user, quote_mint, quote_program)
            )
        ixs.append(
            build_claim_cashback_v2_instruction(
                user=user, quote_mint=quote_mint, quote_token_program=quote_program
            )
        )
        try:
            sig = await client.send_tx(
                ixs,
                [keypair],
                confirm=confirm,
                priority_fee=priority_fee if priority_fee is not None else DEFAULT_PRIORITY_FEE,
                compute_units=compute_units if compute_units is not None else 100_000,
            )
        except TransactionFailedError as exc:
            return _handle_tx_error(exc, set())
        return _tx_result(
            "claim_cashback",
            sig,
            confirm,
            quote_mint=str(quote_mint),
            quote_symbol=quote_symbol(quote_mint),
        )
    finally:
        await client.close()


async def close_volume_accumulator(
    rpc_url: str,
    keystore_path: str,
    password: str,
    confirm: bool = False,
    priority_fee: int | None = None,
    compute_units: int | None = None,
) -> dict:
    """Close volume accumulator account, recovering rent."""
    keypair = decrypt_keypair(Path(keystore_path), password)
    client = RpcClient(rpc_url)
    try:
        ix = build_close_volume_accumulator_instruction(keypair.pubkey())
        try:
            sig = await client.send_tx(
                [ix],
                [keypair],
                confirm=confirm,
                priority_fee=priority_fee if priority_fee is not None else DEFAULT_PRIORITY_FEE,
                compute_units=compute_units if compute_units is not None else 100_000,
            )
        except TransactionFailedError as exc:
            return _handle_tx_error(exc, set())
        return _tx_result("close_volume_accumulator", sig, confirm)
    finally:
        await client.close()


async def migrate_token(
    rpc_url: str,
    keystore_path: str,
    password: str,
    mint_str: str,
    confirm: bool = False,
    priority_fee: int | None = None,
    compute_units: int | None = None,
) -> dict:
    """Move a complete bonding curve's liquidity into its PumpSwap pool (migrate_v2)."""
    keypair = decrypt_keypair(Path(keystore_path), password)
    mint = parse_pubkey(mint_str, "mint address")
    if mint is None:
        return invalid_pubkey_error(mint_str, "mint address")
    client = RpcClient(rpc_url)
    try:
        state = await _read_curve(client, mint)
        if state is None:
            return {"error": "not_found", "message": f"No bonding curve for {mint_str}"}
        if not state["complete"]:
            return {"error": "not_complete", "message": "Bonding curve is not complete yet."}

        global_state = await fetch_global(client)
        quote_mint = state["quote_mint"]
        quote_program, _ = await get_mint_info(client, quote_mint)
        base_program = await get_token_program_id(client, mint)

        ix = build_migrate_v2_instruction(
            mint=mint,
            user=keypair.pubkey(),
            withdraw_authority=global_state["withdraw_authority"],
            quote_mint=quote_mint,
            base_token_program=base_program,
            quote_token_program=quote_program,
        )
        try:
            sig = await client.send_tx(
                [ix],
                [keypair],
                compute_units=compute_units if compute_units is not None else 400_000,
                confirm=confirm,
                priority_fee=priority_fee if priority_fee is not None else DEFAULT_PRIORITY_FEE,
            )
        except TransactionFailedError as exc:
            return _handle_tx_error(exc, set())
        return _tx_result("migrate", sig, confirm, mint=mint_str)
    finally:
        await client.close()


# One run sweeps at most this many curves and pools, largest fee first, so the
# transaction stays within the size limit; a second run takes the rest.
MAX_SWEEPS = 8
_SEARCH_FAILED = (
    "Could not search for fees waiting on your coins (the RPC refused getProgramAccounts)"
)
COLLECT_COMPUTE_UNITS = 150_000
SWEEP_COMPUTE_UNITS = 40_000


def _sweep_instruction(w, creator: Pubkey, quote_mint: Pubkey, quote_program: Pubkey):
    """Move one coin's waiting creator fee into the creator's vault."""
    if isinstance(w, WaitingCurve):
        return build_sweep_creator_fee_instruction(
            payer=creator,
            mint=w.mint,
            creator=creator,
            quote_mint=quote_mint,
            quote_token_program=quote_program,
        )
    return build_pumpswap_sweep_creator_fee_instruction(
        payer=creator, pool_address=w.address, pool=w.pool, quote_token_program=quote_program
    )


async def _sweep_ahead(
    client: RpcClient,
    keypair,
    waiting: list,
    quote_mint: Pubkey,
    quote_program: Pubkey,
    priority_fee: int | None,
) -> tuple[list, str | None]:
    """Sweep `waiting` in transactions of `MAX_SWEEPS`, each confirmed so its fees
    are in the vaults before the collect. Returns what was swept, and why it
    stopped early if it did."""
    creator = keypair.pubkey()
    swept = []
    for i in range(0, len(waiting), MAX_SWEEPS):
        chunk = waiting[i : i + MAX_SWEEPS]
        try:
            await client.send_tx(
                [_sweep_instruction(w, creator, quote_mint, quote_program) for w in chunk],
                [keypair],
                confirm=True,
                priority_fee=priority_fee if priority_fee is not None else DEFAULT_PRIORITY_FEE,
                compute_units=SWEEP_COMPUTE_UNITS * len(chunk),
            )
        except (TransactionFailedError, TransactionNotSentError, TransactionExpiredError) as exc:
            left = len(waiting) - len(swept)
            return swept, f"{left} coin(s) not swept, their fees still wait on them: {exc}"
        except RuntimeError as exc:
            return (
                swept,
                f"A sweep's outcome is unknown ({exc}); collected what reached the vaults.",
            )
        swept += chunk
    return swept, None


async def _vault_balances(
    client: RpcClient, creator: Pubkey, quote_mint: Pubkey, quote_program: Pubkey
) -> tuple[int, int]:
    """Collectable fees in the creator's pump.fun and PumpSwap vaults, as of "confirmed".

    A SOL pump.fun vault holds lamports itself and keeps its rent-exempt
    minimum; any other quote sits in the vault's ATA.
    """
    vault = derive_creator_vault(creator)
    if is_sol(quote_mint):
        rent_floor = await client.get_minimum_balance_for_rent_exemption(0)
        pump = max(0, await client.get_balance(vault, commitment="confirmed") - rent_floor)
    else:
        pump = (await client.get_token_account(find_ata(vault, quote_mint, quote_program))).amount
    amm_ata = find_ata(derive_amm_creator_vault(creator), quote_mint, quote_program)
    return pump, (await client.get_token_account(amm_ata)).amount


async def collect_creator_fees(
    rpc_url: str,
    keystore_path: str,
    password: str,
    quote_mint_str: str | None = None,
    confirm: bool = False,
    priority_fee: int | None = None,
    compute_units: int | None = None,
) -> dict:
    """Collect creator fees in one quote asset (SOL by default) from pump.fun and PumpSwap.

    Vaults are per creator and per quote asset, so fees earned in USDC are
    collected with a separate run. Fees still waiting on the creator's curves
    and pools are swept into the vaults first: the largest `MAX_SWEEPS` in the
    collect transaction, any others in sweep-only transactions of `MAX_SWEEPS`
    sent and confirmed before it.
    """
    keypair = decrypt_keypair(Path(keystore_path), password)
    creator = keypair.pubkey()
    client = RpcClient(rpc_url)
    try:
        quote_mint, quote_program = await _resolve_quote_arg(client, quote_mint_str)
        _, quote_decimals = await get_mint_info(client, quote_mint)
        instructions = []

        pump_balance, pumpswap_balance = await _vault_balances(
            client, creator, quote_mint, quote_program
        )

        search_failed = False
        try:
            waiting_curves, waiting_pools = await find_waiting_creator_fees(
                client, creator, quote_mint
            )
        except Exception:  # noqa: BLE001 - an RPC that refuses getProgramAccounts
            waiting_curves, waiting_pools = [], []
            search_failed = True
        waiting = sorted([*waiting_curves, *waiting_pools], key=lambda w: w.amount, reverse=True)
        sweeps, extra = waiting[:MAX_SWEEPS], waiting[MAX_SWEEPS:]
        swept_first, sweep_failure = await _sweep_ahead(
            client, keypair, extra, quote_mint, quote_program, priority_fee
        )
        if extra:
            # Whatever the extra sweeps reported, what landed is in the vaults now.
            pump_balance, pumpswap_balance = await _vault_balances(
                client, creator, quote_mint, quote_program
            )
        pump_balance += sum(w.amount for w in sweeps if isinstance(w, WaitingCurve))
        pumpswap_balance += sum(w.amount for w in sweeps if isinstance(w, WaitingPool))
        swept = [*sweeps, *swept_first]

        if pump_balance <= 0 and pumpswap_balance <= 0:
            if search_failed:
                # Fees may still wait on the coins; "nothing to collect" would hide them.
                return {
                    "error": "no_fees",
                    "message": (
                        f"The vaults hold no creator fees. {_SEARCH_FAILED}, so fees"
                        " still waiting on your coins were not checked; use an RPC"
                        " that serves it."
                    ),
                    "sweep_warning": f"{_SEARCH_FAILED}.",
                }
            return {"error": "no_fees", "message": "No creator fees to collect."}
        sweep_warning = (
            f"{_SEARCH_FAILED}; collected what the vaults hold." if search_failed else None
        )
        if sweep_failure:
            sweep_warning = sweep_failure

        if pumpswap_balance > 0 or not is_sol(quote_mint):
            # Both payouts land in the creator's token account for the quote asset.
            instructions.append(
                create_idempotent_associated_token_account(
                    creator, creator, quote_mint, quote_program
                )
            )
        instructions += [_sweep_instruction(w, creator, quote_mint, quote_program) for w in sweeps]
        if pump_balance > 0:
            instructions.append(
                build_collect_creator_fee_v2_instruction(
                    creator=creator, quote_mint=quote_mint, quote_token_program=quote_program
                )
            )
        if pumpswap_balance > 0:
            instructions.append(
                build_collect_coin_creator_fee_instruction(
                    creator=creator, quote_mint=quote_mint, quote_token_program=quote_program
                )
            )

        try:
            sig = await client.send_tx(
                instructions,
                [keypair],
                confirm=confirm,
                priority_fee=priority_fee if priority_fee is not None else DEFAULT_PRIORITY_FEE,
                compute_units=(
                    compute_units
                    if compute_units is not None
                    else COLLECT_COMPUTE_UNITS + SWEEP_COMPUTE_UNITS * len(sweeps)
                ),
            )
        except TransactionFailedError as exc:
            return _handle_tx_error(exc, set())
        return _tx_result(
            "collect_creator_fee",
            sig,
            confirm,
            quote_mint=str(quote_mint),
            quote_symbol=quote_symbol(quote_mint),
            # Vault balances and waiting fees read before sending; fees landing in
            # between are collected too.
            pump_recovered=pump_balance / 10**quote_decimals,
            pumpswap_recovered=pumpswap_balance / 10**quote_decimals,
            coins_swept=len(swept),
            **({"sweep_warning": sweep_warning} if sweep_warning else {}),
        )
    finally:
        await client.close()

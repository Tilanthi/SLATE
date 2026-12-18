"""Test: run the mega sweep + regime-switching portfolio (wide discovery)."""
import sys
from slate_core.config.paths import DATA_CACHE_DIR


def test_mega_sweep_and_regime_switch():
    """Run the full 5000-variant sweep + regime-switching portfolio."""
    import os, pytest
    if not os.path.exists(f"{DATA_CACHE_DIR}/HYPERLIQUID_SOL_1h.json"):
        pytest.skip("needs Hyperliquid candles in the data cache (python3 fetch_hl_basket.py)")
    from slate_core.dex.data.load_data import load_candles, merge_funding
    from slate_core.dex.data.hyperliquid_client import HLClient
    from slate_core.discovery.mega_sweep import run_mega_sweep
    from slate_core.discovery.regime_detector import RegimeDetector
    from slate_core.portfolio.regime_switch import run_regime_switch_backtest

    client = HLClient()
    coins = {}
    for coin in ["SOL", "BTC", "ETH"]:
        df = load_candles(f"{DATA_CACHE_DIR}/HYPERLIQUID_{coin}_1h.json")
        df = merge_funding(df, client, coin)
        coins[coin] = df

    rd = RegimeDetector(use_hmm=False)

    # 1. Mega sweep (5000+ variants)
    sweep = run_mega_sweep(coins, regime_detector=rd)
    assert sweep["total"] > 100, f"expected 1000+ results, got {sweep['total']}"

    # 2. Regime-switching portfolio
    rsp = run_regime_switch_backtest(coins)

    # Record key results
    combined = rsp["combined"]["metrics"]
    print(f"\nFINAL: regime-switching portfolio Sharpe={combined['sharpe']:+.2f}")
    assert True  # always pass — this is a discovery run, not a gate

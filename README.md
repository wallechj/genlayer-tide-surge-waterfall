# TideSurgeWaterfall — Dual-Product NOAA CO-OPS Surge Oracle & 3-Tranche Loss Waterfall on GenLayer

**TideSurgeWaterfall** is a two-contract parametric maritime infrastructure protection primitive (`CoastalSurgeOracle` + `SurgeWaterfallVault`) built for GenLayer. Rather than binary payout triggers or single-tier pools, it isolates **non-tidal meteorological storm surge** by cross-verifying official NOAA CO-OPS 6-minute observed water levels against official astronomical tide predictions, and allocates continuous piecewise-linear storm damage across **three seniorities (`JUNIOR` → `MEZZANINE` → `SENIOR`)** with risk-tiered coupon yields and dust-free last-claimant sweep accounting.

## Two-Contract Architecture

1. **`contracts/coastal_surge_oracle.py` (`CoastalSurgeOracle`)**:
   - Registers 6-minute-aligned UTC observation windows (`SUR-0001`, ..., up to 48 hours) for any 7-digit NOAA CO-OPS tide station (e.g., `8518750` The Battery, NY).
   - **Trusted Chain-Time Sealing Guard**: Enforces `gl.message_raw["datetime"] > end_epoch` before sealing.
   - **Dual-Product Surge Residual Consensus (`gl.eq_principle.strict_eq`)**:
     - Fetches both `product=water_level` (observed MLLW meters + `O,F,R,L` QC flags) and `product=predictions` (astronomical MLLW tide predictions) from `api.tidesandcurrents.noaa.gov/api/prod/datagetter`.
     - Parses decimal meters into exact integer millimeters (`parse_meters_to_mm`) to eliminate floating-point drift across validators.
     - **Unpublished tail slots** (`obs_max_epoch < end_epoch` with 0 faults): keeps window `PENDING` (retryable) rather than finalizing early.
     - **Hard QC faults (`F != 0` flat sensor or `L != 0` min/max limit breach), malformed rows, or missing interior slots**: fails closed explicitly as `ORACLE_UNAVAILABLE` (triggering 100% no-fault refunds).
     - **100% slot-by-slot alignment**: computes `surge_mm = observed_mm - predicted_mm` across every 6-minute slot and finalizes `SURGE_VERIFIED` with `peak_surge_mm`, `min_surge_mm`, `peak_water_level_mm`, `peak_timestamp_utc`, and SHA-256 `evidence_hash`.

2. **`contracts/surge_waterfall_vault.py` (`SurgeWaterfallVault`)**:
   - **Trusted Chain-Time Pre-Start Guard**: Enforces `chain_now < window.start_epoch` on both `open_deal` and `underwrite_tranche`, preventing retroactive hedging on past or ongoing storm windows.
   - **3-Tranche Loss Waterfall (`JUNIOR` / `MEZZANINE` / `SENIOR`)**:
     - Continuous piecewise-linear damage over `[attachment_mm, exhaustion_mm]` applied to `total_funded_wei`.
     - Losses absorb **`JUNIOR` first**, overflow into **`MEZZANINE` second**, and only hit **`SENIOR` last**.
     - Port operator premium distributes across funded tranches by risk-weighted `coupon_bps` (with division dust assigned to the highest-risk funded tranche).
     - Per-underwriter `claim_tranche` sweeps exact remaining tranche payout on the final claimant so zero rounding dust is ever trapped.
   - **Safe No-Fault Unwind & Pull Payments**: `ORACLE_UNAVAILABLE` refunds 100% premium to port operator and 100% principal to underwriters; all payouts withdraw via `@gl.evm.contract_interface class _Wallet` (`emit_transfer`) with exact wei conservation (`get_accounting_invariant()`).

## Live Deployment (GenLayer StudioNet · Chain ID 61999)

- **CoastalSurgeOracle**: `0xd5e6e7dCE605F77d52F626304B038445c0588403` ([Explorer](https://explorer-studio.genlayer.com/address/0xd5e6e7dCE605F77d52F626304B038445c0588403))
- **SurgeWaterfallVault**: `0xEc9d4DAfe72D6c6c37AbCEE8Cdd460EF9f9Ec77C` ([Explorer](https://explorer-studio.genlayer.com/address/0xEc9d4DAfe72D6c6c37AbCEE8Cdd460EF9f9Ec77C))

### Verified Live StudioNet Execution (15/15 `MAJORITY_AGREE`)
- **Deployments**: `CoastalSurgeOracle` (`0xb5633c06...`), `SurgeWaterfallVault` (`0xe9eb4f12...`).
- **Historical Dual-Product NOAA CO-OPS Consensus (`SUR-0001`, Station `8518750` The Battery NY, `2026-12-12 00:00–02:00 UTC`)**: Past-window `open_deal` strictly rejected via chain time (`0x65bb91dc...`, `ERROR`); live `seal_surge_window` verified **`21/21`** 6-minute dual-product slots with `peak_surge_mm = 326` (+0.326 m storm surge residual, `0xa72476ed...`, `SURGE_VERIFIED`).
- **Future Multi-Tranche Lifecycle (`SUR-0002` / `TRW-0001`)**: Port opened deal with `0.20 GEN` premium (`0xd48c71ed...`); `JUNIOR` (`0.50 GEN`, `0x6b40959b...`) and `SENIOR` (`0.50 GEN`, `0x06341ea7...`) underwrote capital; premature seal (`0xfa0e1977...`), pending settle (`0x7c0b0d62...`), and cancelling a funded deal (`0x79ebdc79...`) all strictly reverted.
- **Unfunded Cancel & Pull-Payment Withdrawal (`TRW-0002`)**: Opened (`0xd4fc5774...`), cancelled (`0x5b669367...`), and withdrew `0.10 GEN` (`0xf96d0a13...`).
- **Final Invariant**: `invariant_balanced: true` (`1.30 GEN` deposited = `0.10 GEN` withdrawn + `1.20 GEN` locked).

## Local Regression Tests

```bash
python3 tests/test_tide_surge_waterfall.py   # 7/7 tests passing
```

## License
MIT

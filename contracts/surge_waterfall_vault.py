# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

from genlayer import *
from datetime import datetime, timezone
import json
import typing

TRANCHES = ("JUNIOR", "MEZZANINE", "SENIOR")


@gl.evm.contract_interface
class _Wallet:
    class View:
        pass

    class Write:
        pass


def canonical_json(data: typing.Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def parse_chain_datetime_epoch(raw_dt: str) -> int:
    s = str(raw_dt or "").strip()
    if not s:
        raise ValueError("Missing trusted chain timestamp in gl.message_raw['datetime']")
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return int(dt.timestamp())


def compute_waterfall_allocation(
    peak_surge_mm: int,
    attachment_mm: int,
    exhaustion_mm: int,
    funded_by_tranche: dict,
    coupon_bps_by_tranche: dict,
    premium_wei: int,
) -> dict:
    """
    Pure integer 3-tranche Senior/Mezzanine/Junior loss waterfall & coupon split:
      1. Linear damage over [attachment_mm, exhaustion_mm] applied to total_funded_wei.
      2. Losses absorb JUNIOR first, MEZZANINE second, SENIOR last.
      3. Premium distributes across funded tranches proportional to coupon_bps weights
         with any integer division dust added to the highest-risk funded tranche so
         zero wei is ever lost or trapped.
    """
    junior_f = int(funded_by_tranche["JUNIOR"])
    mezz_f = int(funded_by_tranche["MEZZANINE"])
    senior_f = int(funded_by_tranche["SENIOR"])
    total_funded = junior_f + mezz_f + senior_f

    if total_funded <= 0:
        return {
            "total_loss_wei": 0,
            "losses": {"JUNIOR": 0, "MEZZANINE": 0, "SENIOR": 0},
            "coupons": {"JUNIOR": 0, "MEZZANINE": 0, "SENIOR": 0},
            "payout_pools": {"JUNIOR": 0, "MEZZANINE": 0, "SENIOR": 0},
        }

    if peak_surge_mm <= attachment_mm:
        total_loss = 0
    elif peak_surge_mm >= exhaustion_mm:
        total_loss = total_funded
    else:
        span = exhaustion_mm - attachment_mm
        total_loss = (total_funded * (peak_surge_mm - attachment_mm)) // span

    junior_loss = min(total_loss, junior_f)
    rem1 = total_loss - junior_loss
    mezz_loss = min(rem1, mezz_f)
    rem2 = rem1 - mezz_loss
    senior_loss = min(rem2, senior_f)

    # Risk-weighted coupon distribution across tranches with non-zero principal
    active_tranches = [t for t in TRANCHES if int(funded_by_tranche[t]) > 0]
    bps_sum = sum(int(coupon_bps_by_tranche[t]) for t in active_tranches)
    coupons = {"JUNIOR": 0, "MEZZANINE": 0, "SENIOR": 0}
    distributed = 0
    for t in active_tranches:
        share = (premium_wei * int(coupon_bps_by_tranche[t])) // bps_sum
        coupons[t] = share
        distributed += share
    dust = premium_wei - distributed
    if dust > 0:
        coupons[active_tranches[0]] += dust  # highest-risk funded tranche receives dust

    losses = {"JUNIOR": junior_loss, "MEZZANINE": mezz_loss, "SENIOR": senior_loss}
    payout_pools = {
        t: int(funded_by_tranche[t]) - losses[t] + coupons[t]
        for t in TRANCHES
    }
    return {
        "total_loss_wei": total_loss,
        "losses": losses,
        "coupons": coupons,
        "payout_pools": payout_pools,
    }


class SurgeWaterfallVault(gl.Contract):
    """
    3-Tranche (Junior / Mezzanine / Senior) Parametric Coastal Storm Surge Waterfall Vault.

    - Port operators open structured surge protection deals strictly BEFORE the NOAA observation
      window begins (trusted chain-time guard), locking native GEN premium upfront.
    - Underwriters subscribe to JUNIOR (first-loss), MEZZANINE (second-loss), or SENIOR (top-loss)
      tranches strictly before window start.
    - Upon settlement against CoastalSurgeOracle:
        * SURGE_VERIFIED -> piecewise-linear damage hits JUNIOR -> MEZZANINE -> SENIOR in strict
          priority order; port operator receives total_loss_wei; risk-weighted coupons accrue to
          funded tranches; each underwriter claims exact pro-rata surviving principal + coupon
          (with last-claimant sweep preventing any trapped rounding dust).
        * ORACLE_UNAVAILABLE -> safe no-fault unwind returning 100% premium to port operator and
          100% principal to underwriters.
    - Pull-payment withdrawals via _Wallet.emit_transfer with strict wei conservation invariant.
    """

    owner: Address
    oracle: Address
    deal_counter: u256
    deals: TreeMap[str, str]
    deal_ids: DynArray[str]
    positions: TreeMap[str, u256]
    claimed: TreeMap[str, u256]
    withdrawable: TreeMap[Address, u256]
    total_deposited_wei: u256
    total_withdrawn_wei: u256
    total_withdrawable_wei: u256
    total_active_locked_wei: u256

    def __init__(self, oracle_address: str):
        self.owner = gl.message.sender_address
        self.oracle = Address(oracle_address)
        self.deal_counter = u256(0)
        self.total_deposited_wei = u256(0)
        self.total_withdrawn_wei = u256(0)
        self.total_withdrawable_wei = u256(0)
        self.total_active_locked_wei = u256(0)

    def _read_window(self, window_id: str) -> dict:
        raw = gl.get_contract_at(self.oracle).view().get_window_json(window_id)
        if not raw:
            raise ValueError(f"CoastalSurgeOracle window not found: {window_id}")
        return json.loads(raw)

    def _credit(self, recipient: Address, amount_wei: int) -> None:
        if amount_wei <= 0:
            return
        cur = int(self.withdrawable.get(recipient, u256(0)))
        self.withdrawable[recipient] = u256(cur + amount_wei)
        self.total_withdrawable_wei = u256(int(self.total_withdrawable_wei) + amount_wei)

    @gl.public.write.payable
    def open_deal(
        self,
        window_id: str,
        attachment_mm: int,
        exhaustion_mm: int,
        junior_cap_wei: int,
        mezzanine_cap_wei: int,
        senior_cap_wei: int,
        junior_coupon_bps: int,
        mezzanine_coupon_bps: int,
        senior_coupon_bps: int,
    ) -> str:
        premium_wei = int(gl.message.value)
        if premium_wei <= 0:
            raise ValueError("Must attach positive native GEN premium")
        if attachment_mm < 0 or exhaustion_mm <= attachment_mm:
            raise ValueError("Require 0 <= attachment_mm < exhaustion_mm")
        if junior_cap_wei <= 0 or mezzanine_cap_wei <= 0 or senior_cap_wei <= 0:
            raise ValueError("All three tranche caps must be positive")
        if junior_coupon_bps + mezzanine_coupon_bps + senior_coupon_bps != 10000:
            raise ValueError("Tranche coupon weights must sum to 10000 bps")
        if not (junior_coupon_bps >= mezzanine_coupon_bps >= senior_coupon_bps > 0):
            raise ValueError("Require junior_coupon_bps >= mezzanine_coupon_bps >= senior_coupon_bps > 0")

        win = self._read_window(window_id)
        if win["status"] != "PENDING":
            raise ValueError(f"Window must be PENDING to open deal (status={win['status']})")
        chain_now = parse_chain_datetime_epoch(gl.message_raw.get("datetime", ""))
        if chain_now >= int(win["start_epoch"]):
            raise ValueError(
                f"Cannot open deal once observation window has started (chain_now={chain_now} >= start={win['start_epoch']})"
            )

        self.deal_counter = u256(int(self.deal_counter) + 1)
        deal_id = f"TRW-{int(self.deal_counter):04d}"

        deal = {
            "deal_id": deal_id,
            "window_id": window_id,
            "station_id": win["station_id"],
            "start_epoch": int(win["start_epoch"]),
            "end_epoch": int(win["end_epoch"]),
            "port_operator": str(gl.message.sender_address),
            "premium_wei": str(premium_wei),
            "attachment_mm": int(attachment_mm),
            "exhaustion_mm": int(exhaustion_mm),
            "caps_wei": {
                "JUNIOR": str(junior_cap_wei),
                "MEZZANINE": str(mezzanine_cap_wei),
                "SENIOR": str(senior_cap_wei),
            },
            "funded_wei": {"JUNIOR": "0", "MEZZANINE": "0", "SENIOR": "0"},
            "coupon_bps": {
                "JUNIOR": int(junior_coupon_bps),
                "MEZZANINE": int(mezzanine_coupon_bps),
                "SENIOR": int(senior_coupon_bps),
            },
            "losses_wei": {"JUNIOR": "0", "MEZZANINE": "0", "SENIOR": "0"},
            "coupons_wei": {"JUNIOR": "0", "MEZZANINE": "0", "SENIOR": "0"},
            "payout_pools_wei": {"JUNIOR": "0", "MEZZANINE": "0", "SENIOR": "0"},
            "payout_remaining_wei": {"JUNIOR": "0", "MEZZANINE": "0", "SENIOR": "0"},
            "claimed_principal_wei": {"JUNIOR": "0", "MEZZANINE": "0", "SENIOR": "0"},
            "total_loss_wei": "0",
            "realized_peak_surge_mm": 0,
            "status": "OPEN",
        }
        self.deals[deal_id] = canonical_json(deal)
        self.deal_ids.append(deal_id)
        self.total_deposited_wei = u256(int(self.total_deposited_wei) + premium_wei)
        self.total_active_locked_wei = u256(int(self.total_active_locked_wei) + premium_wei)
        return deal_id

    @gl.public.write.payable
    def underwrite_tranche(self, deal_id: str, tranche: str) -> str:
        t = str(tranche or "").strip().upper()
        if t not in TRANCHES:
            raise ValueError(f"Invalid tranche '{tranche}'; must be JUNIOR, MEZZANINE, or SENIOR")
        raw = self.deals.get(deal_id)
        if not raw:
            raise ValueError(f"Deal not found: {deal_id}")
        deal = json.loads(raw)
        if deal["status"] != "OPEN":
            raise ValueError(f"Deal is not OPEN (status={deal['status']})")

        chain_now = parse_chain_datetime_epoch(gl.message_raw.get("datetime", ""))
        if chain_now >= int(deal["start_epoch"]):
            raise ValueError("Underwriting closed: observation window has already started")

        deposit = int(gl.message.value)
        if deposit <= 0:
            raise ValueError("Must attach positive native GEN collateral")

        cur_funded = int(deal["funded_wei"][t])
        cap = int(deal["caps_wei"][t])
        if cur_funded + deposit > cap:
            raise ValueError(f"{t} tranche capacity exceeded ({cur_funded + deposit} > {cap})")

        sender_str = str(gl.message.sender_address)
        pos_key = f"{deal_id}:{t}:{sender_str}"
        prev_pos = int(self.positions.get(pos_key, u256(0)))
        self.positions[pos_key] = u256(prev_pos + deposit)

        deal["funded_wei"][t] = str(cur_funded + deposit)
        self.deals[deal_id] = canonical_json(deal)
        self.total_deposited_wei = u256(int(self.total_deposited_wei) + deposit)
        self.total_active_locked_wei = u256(int(self.total_active_locked_wei) + deposit)
        return f"UNDERWRITTEN:{deal_id}:{t}:{prev_pos + deposit}"

    @gl.public.write
    def cancel_unfunded_deal(self, deal_id: str) -> str:
        raw = self.deals.get(deal_id)
        if not raw:
            raise ValueError(f"Deal not found: {deal_id}")
        deal = json.loads(raw)
        if deal["status"] != "OPEN":
            raise ValueError(f"Deal is not OPEN (status={deal['status']})")
        if str(gl.message.sender_address) != deal["port_operator"]:
            raise ValueError("Only port operator may cancel an unfunded deal")
        total_funded = sum(int(deal["funded_wei"][t]) for t in TRANCHES)
        if total_funded != 0:
            raise ValueError("Cannot cancel deal once underwriters have deposited capital")

        premium_wei = int(deal["premium_wei"])
        deal["status"] = "CANCELLED"
        self.deals[deal_id] = canonical_json(deal)
        self.total_active_locked_wei = u256(int(self.total_active_locked_wei) - premium_wei)
        self._credit(Address(deal["port_operator"]), premium_wei)
        return "CANCELLED"

    @gl.public.write
    def settle_deal(self, deal_id: str) -> str:
        raw = self.deals.get(deal_id)
        if not raw:
            raise ValueError(f"Deal not found: {deal_id}")
        deal = json.loads(raw)
        if deal["status"] != "OPEN":
            raise ValueError(f"Deal already settled (status={deal['status']})")

        win = self._read_window(deal["window_id"])
        w_status = win["status"]
        if w_status == "PENDING":
            raise ValueError("CoastalSurgeOracle window is still PENDING")

        premium_wei = int(deal["premium_wei"])
        funded = {t: int(deal["funded_wei"][t]) for t in TRANCHES}
        total_funded = sum(funded.values())

        if w_status == "ORACLE_UNAVAILABLE":
            deal["status"] = "REFUNDED_ORACLE_UNAVAILABLE"
            for t in TRANCHES:
                deal["payout_pools_wei"][t] = str(funded[t])
                deal["payout_remaining_wei"][t] = str(funded[t])
            self.deals[deal_id] = canonical_json(deal)
            self.total_active_locked_wei = u256(int(self.total_active_locked_wei) - premium_wei)
            self._credit(Address(deal["port_operator"]), premium_wei)
            return "REFUNDED_ORACLE_UNAVAILABLE"

        if w_status != "SURGE_VERIFIED":
            raise ValueError(f"Unexpected CoastalSurgeOracle status: {w_status}")

        if total_funded == 0:
            deal["status"] = "SETTLED_UNFUNDED"
            self.deals[deal_id] = canonical_json(deal)
            self.total_active_locked_wei = u256(int(self.total_active_locked_wei) - premium_wei)
            self._credit(Address(deal["port_operator"]), premium_wei)
            return "SETTLED_UNFUNDED"

        peak_surge_mm = int(win["peak_surge_mm"])
        alloc = compute_waterfall_allocation(
            peak_surge_mm=peak_surge_mm,
            attachment_mm=int(deal["attachment_mm"]),
            exhaustion_mm=int(deal["exhaustion_mm"]),
            funded_by_tranche=funded,
            coupon_bps_by_tranche=deal["coupon_bps"],
            premium_wei=premium_wei,
        )

        total_loss = int(alloc["total_loss_wei"])
        deal["realized_peak_surge_mm"] = peak_surge_mm
        deal["total_loss_wei"] = str(total_loss)
        for t in TRANCHES:
            deal["losses_wei"][t] = str(alloc["losses"][t])
            deal["coupons_wei"][t] = str(alloc["coupons"][t])
            deal["payout_pools_wei"][t] = str(alloc["payout_pools"][t])
            deal["payout_remaining_wei"][t] = str(alloc["payout_pools"][t])
        deal["status"] = "SETTLED"
        self.deals[deal_id] = canonical_json(deal)

        if total_loss > 0:
            self.total_active_locked_wei = u256(int(self.total_active_locked_wei) - total_loss)
            self._credit(Address(deal["port_operator"]), total_loss)
        return "SETTLED"

    @gl.public.write
    def claim_tranche(self, deal_id: str, tranche: str) -> str:
        t = str(tranche or "").strip().upper()
        if t not in TRANCHES:
            raise ValueError(f"Invalid tranche: {tranche}")
        raw = self.deals.get(deal_id)
        if not raw:
            raise ValueError(f"Deal not found: {deal_id}")
        deal = json.loads(raw)
        if deal["status"] not in ("SETTLED", "REFUNDED_ORACLE_UNAVAILABLE"):
            raise ValueError(f"Deal is not claimable (status={deal['status']})")

        sender_str = str(gl.message.sender_address)
        pos_key = f"{deal_id}:{t}:{sender_str}"
        principal = int(self.positions.get(pos_key, u256(0)))
        if principal <= 0:
            raise ValueError(f"No {t} tranche position for caller")
        if int(self.claimed.get(pos_key, u256(0))) != 0:
            raise ValueError("Position already claimed")

        tranche_funded = int(deal["funded_wei"][t])
        claimed_before = int(deal["claimed_principal_wei"][t])
        remaining_pool = int(deal["payout_remaining_wei"][t])
        full_pool = int(deal["payout_pools_wei"][t])

        if claimed_before + principal == tranche_funded:
            # Last claimant sweeps exact remaining pool so zero dust wei is ever trapped
            payout = remaining_pool
        else:
            payout = (full_pool * principal) // tranche_funded
            if payout > remaining_pool:
                payout = remaining_pool

        self.claimed[pos_key] = u256(1)
        deal["claimed_principal_wei"][t] = str(claimed_before + principal)
        deal["payout_remaining_wei"][t] = str(remaining_pool - payout)
        self.deals[deal_id] = canonical_json(deal)

        if payout > 0:
            self.total_active_locked_wei = u256(int(self.total_active_locked_wei) - payout)
            self._credit(gl.message.sender_address, payout)
        return f"CLAIMED:{payout}"

    @gl.public.write
    def withdraw(self) -> str:
        caller = gl.message.sender_address
        amount = int(self.withdrawable.get(caller, u256(0)))
        if amount <= 0:
            raise ValueError("Nothing withdrawable for caller")
        self.withdrawable[caller] = u256(0)
        self.total_withdrawable_wei = u256(int(self.total_withdrawable_wei) - amount)
        self.total_withdrawn_wei = u256(int(self.total_withdrawn_wei) + amount)
        _Wallet(caller).emit_transfer(value=u256(amount), on="finalized")
        return f"WITHDRAWN:{amount}"

    @gl.public.view
    def get_deal(self, deal_id: str) -> dict:
        raw = self.deals.get(deal_id)
        if not raw:
            raise ValueError(f"Deal not found: {deal_id}")
        return json.loads(raw)

    @gl.public.view
    def get_position(self, deal_id: str, tranche: str, underwriter: str) -> dict:
        t = str(tranche or "").strip().upper()
        pos_key = f"{deal_id}:{t}:{underwriter}"
        return {
            "deal_id": deal_id,
            "tranche": t,
            "underwriter": underwriter,
            "principal_wei": str(int(self.positions.get(pos_key, u256(0)))),
            "claimed": int(self.claimed.get(pos_key, u256(0))) != 0,
        }

    @gl.public.view
    def get_withdrawable_wei(self, account: str) -> str:
        return str(int(self.withdrawable.get(Address(account), u256(0))))

    @gl.public.view
    def get_accounting_invariant(self) -> dict:
        dep = int(self.total_deposited_wei)
        wdr = int(self.total_withdrawn_wei)
        wbl = int(self.total_withdrawable_wei)
        lck = int(self.total_active_locked_wei)
        return {
            "total_deposited_wei": str(dep),
            "total_withdrawn_wei": str(wdr),
            "total_withdrawable_wei": str(wbl),
            "total_active_locked_wei": str(lck),
            "invariant_balanced": dep == (wdr + wbl + lck),
        }

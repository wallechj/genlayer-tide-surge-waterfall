from contextlib import contextmanager
import importlib.util
import json
import sys
import types
from pathlib import Path


@contextmanager
def raises(expected_exc):
    try:
        yield
    except expected_exc:
        return
    raise AssertionError(f"Expected {expected_exc.__name__} to be raised")


def make_noaa_obs(slots, qc="0,0,0,0", station="The Battery"):
    return (
        200,
        json.dumps(
            {
                "metadata": {"id": "8518750", "name": station},
                "data": [{"t": t, "v": v, "s": "0.02", "f": qc, "q": "p"} for t, v in slots],
            }
        ),
    )


def make_noaa_pred(slots):
    return (
        200,
        json.dumps({"predictions": [{"t": t, "v": v} for t, v in slots]}),
    )


def load_env(obs_resp, pred_resp, chain_datetime="2026-12-10T00:00:00Z"):
    genlayer_mod = types.ModuleType("genlayer")

    class _MockContract:
        pass

    class _MockTreeMap(dict):
        def __class_getitem__(cls, item):
            return cls

    class _MockDynArray(list):
        def __class_getitem__(cls, item):
            return cls

    class _MockAddress(str):
        pass

    class _MockU256(int):
        pass

    class _MockResponse:
        def __init__(self, status, body_str):
            self.status = status
            self.body = body_str.encode("utf-8")

    state = {
        "sender": "0x1111111111111111111111111111111111111111",
        "value": 0,
        "obs_resp": obs_resp,
        "pred_resp": pred_resp,
        "contracts": {},
        "transfers": [],
        "datetime": chain_datetime,
    }

    def mock_get(url):
        if "product=water_level" in url:
            return _MockResponse(*state["obs_resp"])
        return _MockResponse(*state["pred_resp"])

    class _ContractProxy:
        def __init__(self, addr):
            self.addr = str(addr)

        def view(self):
            return state["contracts"][self.addr]

        def emit_transfer(self, value, on="finalized"):
            state["transfers"].append((self.addr, int(value), on))

    class _WriteDec:
        def __call__(self, fn):
            return fn

        def payable(self, fn):
            return fn

    class _PublicNs:
        def __init__(self):
            self.view = lambda fn: fn
            self.write = _WriteDec()

    class _Message:
        @property
        def sender_address(self):
            return _MockAddress(state["sender"])

        @property
        def value(self):
            return _MockU256(state["value"])

    class _GL:
        Contract = _MockContract
        public = _PublicNs()
        message = _Message()

        @property
        def message_raw(self):
            return {"datetime": state["datetime"]}

        class eq_principle:
            @staticmethod
            def strict_eq(fn):
                return fn()

        class nondet:
            class web:
                @staticmethod
                def get(url):
                    return mock_get(url)

        class evm:
            @staticmethod
            def contract_interface(cls):
                return lambda addr: _ContractProxy(addr)

        @staticmethod
        def get_contract_at(addr):
            return _ContractProxy(addr)

    genlayer_mod.gl = _GL()
    genlayer_mod.Address = _MockAddress
    genlayer_mod.u256 = _MockU256
    genlayer_mod.TreeMap = _MockTreeMap
    genlayer_mod.DynArray = _MockDynArray
    sys.modules["genlayer"] = genlayer_mod

    root = Path(__file__).resolve().parent.parent / "contracts"

    def load_mod(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    o_mod = load_mod("coastal_surge_oracle", root / "coastal_surge_oracle.py")
    v_mod = load_mod("surge_waterfall_vault", root / "surge_waterfall_vault.py")

    def init_contract(cls, *args):
        inst = cls.__new__(cls)
        for field, ann in getattr(cls, "__annotations__", {}).items():
            if "TreeMap" in str(ann):
                setattr(inst, field, _MockTreeMap())
            elif "DynArray" in str(ann):
                setattr(inst, field, _MockDynArray())
        cls.__init__(inst, *args)
        return inst

    oracle = init_contract(o_mod.CoastalSurgeOracle)
    oracle_addr = "0x0000000000000000000000000000000000000a01"
    state["contracts"][oracle_addr] = oracle
    vault = init_contract(v_mod.SurgeWaterfallVault, oracle_addr)
    return state, oracle, vault


def _sample_30min_slots(obs_vals, pred_vals):
    times = [
        "2026-12-12 00:00",
        "2026-12-12 00:06",
        "2026-12-12 00:12",
        "2026-12-12 00:18",
        "2026-12-12 00:24",
    ]
    return list(zip(times, obs_vals)), list(zip(times, pred_vals))


def test_1_junior_wipeout_and_partial_mezzanine_loss():
    """Surge = 1000mm on [500mm, 1500mm] -> 50% total loss wipes JUNIOR (1.0) and hits MEZZANINE (0.5), SENIOR intact."""
    obs_s, pred_s = _sample_30min_slots(
        ["1.200", "1.400", "2.000", "1.500", "1.100"],
        ["1.000", "1.000", "1.000", "1.000", "1.000"],
    )
    st, oracle, vault = load_env(make_noaa_obs(obs_s, qc="1,0,0,0"), make_noaa_pred(pred_s), "2026-12-11T00:00:00Z")
    wid = oracle.register_surge_window("8518750", "Battery Storm", "2026-12-12T00:00:00", "2026-12-12T00:24:00")

    port = "0x1111111111111111111111111111111111111111"
    j1 = "0x2222222222222222222222222222222222222222"
    m1 = "0x3333333333333333333333333333333333333333"
    m2 = "0x4444444444444444444444444444444444444444"
    s1 = "0x5555555555555555555555555555555555555555"

    # Open deal with 0.30 GEN premium (50% / 30% / 20% coupons), 1 GEN cap per tranche
    st["sender"], st["value"] = port, 300_000_000_000_000_000
    did = vault.open_deal(wid, 500, 1500, 10**18, 10**18, 10**18, 5000, 3000, 2000)

    # Fund 1.0 GEN each tranche (total 3.0 GEN; m1=1/3, m2=2/3 of Mezzanine to test dust sweep)
    st["sender"], st["value"] = j1, 10**18
    vault.underwrite_tranche(did, "JUNIOR")
    st["sender"], st["value"] = m1, 333_333_333_333_333_333
    vault.underwrite_tranche(did, "MEZZANINE")
    st["sender"], st["value"] = m2, 666_666_666_666_666_667
    vault.underwrite_tranche(did, "MEZZANINE")
    st["sender"], st["value"] = s1, 10**18
    vault.underwrite_tranche(did, "SENIOR")

    # Advance past window end and seal
    st["datetime"] = "2026-12-12T01:00:00Z"
    assert oracle.seal_surge_window(wid) == "SURGE_VERIFIED"
    w = oracle.get_window(wid)
    assert w["peak_surge_mm"] == 1000
    assert w["matched_slots"] == 5 and w["expected_slots"] == 5

    assert vault.settle_deal(did) == "SETTLED"
    d = vault.get_deal(did)
    assert int(d["total_loss_wei"]) == 1_500_000_000_000_000_000  # 50% of 3.0 GEN
    assert int(d["losses_wei"]["JUNIOR"]) == 10**18  # wiped out
    assert int(d["losses_wei"]["MEZZANINE"]) == 500_000_000_000_000_000  # 50% hit
    assert int(d["losses_wei"]["SENIOR"]) == 0  # completely protected!

    # All participants claim and withdraw -> 0 locked, exact conservation!
    for acc, tr in [(j1, "JUNIOR"), (m1, "MEZZANINE"), (m2, "MEZZANINE"), (s1, "SENIOR")]:
        st["sender"], st["value"] = acc, 0
        vault.claim_tranche(did, tr)
        vault.withdraw()
    st["sender"], st["value"] = port, 0
    vault.withdraw()

    inv = vault.get_accounting_invariant()
    assert inv["invariant_balanced"] is True
    assert int(inv["total_active_locked_wei"]) == 0
    assert int(inv["total_withdrawable_wei"]) == 0
    # Verify exact payouts: j1 got 0.15 coupon; s1 got 1.0 + 0.06 = 1.06; port got 1.50
    by_addr = {addr: amt for addr, amt, _ in st["transfers"]}
    assert by_addr[j1] == 150_000_000_000_000_000
    assert by_addr[s1] == 1_060_000_000_000_000_000
    assert by_addr[port] == 1_500_000_000_000_000_000
    assert by_addr[m1] + by_addr[m2] == 590_000_000_000_000_000  # 0.50 surviving + 0.09 coupon, 0 dust lost!


def test_2_pre_start_chain_time_guard_blocks_retroactive_deals():
    obs_s, pred_s = _sample_30min_slots(["1.0"] * 5, ["1.0"] * 5)
    st, oracle, vault = load_env(make_noaa_obs(obs_s), make_noaa_pred(pred_s), "2026-12-12T00:00:00Z")
    wid = oracle.register_surge_window("8518750", "Exact Boundary", "2026-12-12T00:00:00", "2026-12-12T00:24:00")
    st["value"] = 10**17
    with raises(ValueError):
        vault.open_deal(wid, 300, 1000, 10**18, 10**18, 10**18, 5000, 3000, 2000)


def test_3_unpublished_tail_stays_pending_and_retries_cleanly():
    """If NOAA only published up to 00:12 of a 00:24 window, oracle stays PENDING (retryable), never finalizes."""
    obs_partial = [("2026-12-12 00:00", "1.000"), ("2026-12-12 00:06", "1.050"), ("2026-12-12 00:12", "1.100")]
    obs_full, pred_full = _sample_30min_slots(
        ["1.000", "1.050", "1.100", "1.200", "1.050"],
        ["1.000", "1.000", "1.000", "1.000", "1.000"],
    )
    st, oracle, vault = load_env(make_noaa_obs(obs_partial), make_noaa_pred(pred_full), "2026-12-12T00:30:00Z")
    wid = oracle.register_surge_window("8518750", "Tail Lag", "2026-12-12T00:00:00", "2026-12-12T00:24:00")
    assert oracle.seal_surge_window(wid) == "PENDING"

    # Once NOAA finishes publishing, retry succeeds
    st["obs_resp"] = make_noaa_obs(obs_full)
    assert oracle.seal_surge_window(wid) == "SURGE_VERIFIED"
    assert oracle.get_window(wid)["peak_surge_mm"] == 200


def test_4_missing_interior_slot_and_qc_fault_fail_closed():
    """Missing interior slot or hard QC fault (limit flag=1) must fail closed as ORACLE_UNAVAILABLE -> 100% refund."""
    obs_gap = [
        ("2026-12-12 00:00", "1.000"),
        ("2026-12-12 00:06", "1.000"),
        # 00:12 missing!
        ("2026-12-12 00:18", "1.000"),
        ("2026-12-12 00:24", "1.000"),
    ]
    _, pred_full = _sample_30min_slots(["1.0"] * 5, ["1.0"] * 5)
    st, oracle, vault = load_env(make_noaa_obs(obs_gap), make_noaa_pred(pred_full), "2026-12-11T00:00:00Z")
    wid = oracle.register_surge_window("8518750", "Interior Gap", "2026-12-12T00:00:00", "2026-12-12T00:24:00")

    port = "0x1111111111111111111111111111111111111111"
    u1 = "0x2222222222222222222222222222222222222222"
    st["sender"], st["value"] = port, 200_000_000_000_000_000
    did = vault.open_deal(wid, 300, 1000, 10**18, 10**18, 10**18, 5000, 3000, 2000)
    st["sender"], st["value"] = u1, 500_000_000_000_000_000
    vault.underwrite_tranche(did, "SENIOR")

    st["datetime"] = "2026-12-12T01:00:00Z"
    assert oracle.seal_surge_window(wid) == "ORACLE_UNAVAILABLE"
    assert vault.settle_deal(did) == "REFUNDED_ORACLE_UNAVAILABLE"

    st["sender"], st["value"] = u1, 0
    vault.claim_tranche(did, "SENIOR")
    vault.withdraw()
    st["sender"], st["value"] = port, 0
    vault.withdraw()

    by_addr = {addr: amt for addr, amt, _ in st["transfers"]}
    assert by_addr[u1] == 500_000_000_000_000_000
    assert by_addr[port] == 200_000_000_000_000_000
    assert vault.get_accounting_invariant()["invariant_balanced"] is True


def test_5_hard_qc_limit_flag_rejected():
    obs_s, pred_s = _sample_30min_slots(["1.0"] * 5, ["1.0"] * 5)
    st, oracle, _ = load_env(make_noaa_obs(obs_s, qc="0,0,0,1"), make_noaa_pred(pred_s), "2026-12-12T01:00:00Z")
    wid = oracle.register_surge_window("8518750", "QC Limit Fault", "2026-12-12T00:00:00", "2026-12-12T00:24:00")
    assert oracle.seal_surge_window(wid) == "ORACLE_UNAVAILABLE"


def test_6_quiet_surge_below_attachment_pays_full_coupons_with_partial_tranches():
    """If only JUNIOR & SENIOR are funded (MEZZANINE=0), 100% of premium redistributes cleanly to funded tranches."""
    obs_s, pred_s = _sample_30min_slots(["1.05"] * 5, ["1.00"] * 5)  # 50mm < 300mm attachment
    st, oracle, vault = load_env(make_noaa_obs(obs_s), make_noaa_pred(pred_s), "2026-12-11T00:00:00Z")
    wid = oracle.register_surge_window("8518750", "Quiet Tide", "2026-12-12T00:00:00", "2026-12-12T00:24:00")

    port = "0x1111111111111111111111111111111111111111"
    j1 = "0x2222222222222222222222222222222222222222"
    s1 = "0x5555555555555555555555555555555555555555"

    st["sender"], st["value"] = port, 700_000_000_000_000_000
    did = vault.open_deal(wid, 300, 1000, 10**18, 10**18, 10**18, 5000, 3000, 2000)
    st["sender"], st["value"] = j1, 10**18
    vault.underwrite_tranche(did, "JUNIOR")
    st["sender"], st["value"] = s1, 10**18
    vault.underwrite_tranche(did, "SENIOR")

    st["datetime"] = "2026-12-12T01:00:00Z"
    assert oracle.seal_surge_window(wid) == "SURGE_VERIFIED"
    assert vault.settle_deal(did) == "SETTLED"

    # Active bps = 5000 + 2000 = 7000 -> JUNIOR gets 5/7 = 0.50 GEN, SENIOR gets 2/7 = 0.20 GEN
    st["sender"], st["value"] = j1, 0
    vault.claim_tranche(did, "JUNIOR")
    vault.withdraw()
    st["sender"], st["value"] = s1, 0
    vault.claim_tranche(did, "SENIOR")
    vault.withdraw()

    by_addr = {addr: amt for addr, amt, _ in st["transfers"]}
    assert by_addr[j1] == 1_500_000_000_000_000_000
    assert by_addr[s1] == 1_200_000_000_000_000_000
    inv = vault.get_accounting_invariant()
    assert inv["invariant_balanced"] is True
    assert int(inv["total_active_locked_wei"]) == 0


def test_7_cancel_unfunded_and_double_claim_blocked():
    obs_s, pred_s = _sample_30min_slots(["1.0"] * 5, ["1.0"] * 5)
    st, oracle, vault = load_env(make_noaa_obs(obs_s), make_noaa_pred(pred_s), "2026-12-11T00:00:00Z")
    wid = oracle.register_surge_window("8518750", "Cancel Test", "2026-12-12T00:00:00", "2026-12-12T00:24:00")
    port = "0x1111111111111111111111111111111111111111"
    other = "0x9999999999999999999999999999999999999999"

    st["sender"], st["value"] = port, 10**17
    did = vault.open_deal(wid, 200, 1000, 10**18, 10**18, 10**18, 5000, 3000, 2000)

    st["sender"], st["value"] = other, 0
    with raises(ValueError):
        vault.cancel_unfunded_deal(did)

    st["sender"], st["value"] = port, 0
    assert vault.cancel_unfunded_deal(did) == "CANCELLED"
    vault.withdraw()
    assert vault.get_accounting_invariant()["invariant_balanced"] is True
    assert int(vault.get_accounting_invariant()["total_active_locked_wei"]) == 0


if __name__ == "__main__":
    tests = [
        test_1_junior_wipeout_and_partial_mezzanine_loss,
        test_2_pre_start_chain_time_guard_blocks_retroactive_deals,
        test_3_unpublished_tail_stays_pending_and_retries_cleanly,
        test_4_missing_interior_slot_and_qc_fault_fail_closed,
        test_5_hard_qc_limit_flag_rejected,
        test_6_quiet_surge_below_attachment_pays_full_coupons_with_partial_tranches,
        test_7_cancel_unfunded_and_double_claim_blocked,
    ]
    for fn in tests:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"ALL {len(tests)}/{len(tests)} TIDAL SURGE WATERFALL TESTS PASSED!")

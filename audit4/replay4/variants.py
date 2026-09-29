"""The variants the audit4 replay runs. REAL is the reference: a websocket bot
deciding every second, run as the project's live code is designed (swap first,
then one IOC order on the exchange at the decided price +/- 25 bps), with the
engine's guards. Every other variant changes one thing, so its difference from
REAL is what that one rule or assumption is worth."""

from sim import LANDING_AUDIT3, LANDING_ENGINE, Variant

REAL = Variant("REAL")

ABLATIONS = [
    # guards of the engine (config.yaml) and of the live design
    REAL.but("margin_10", margin_bps=10.0),
    REAL.but("margin_0", margin_bps=0.0),
    REAL.but("minprofit_0", min_profit=0.0),
    REAL.but("max_1000", max_notional=1000.0),
    REAL.but("gasfrac_off", max_gas_frac=None),
    REAL.but("slip_off", max_slip=None),
    REAL.but("edgecap_off", max_edge_bps=None),
    REAL.but("repeat_off", repeat_bps=None),
    REAL.but("depthcap_off", depth_cap=False),
    REAL.but("hedge_50", hedge_margin_bps=50.0),
    REAL.but("hedge_100", hedge_margin_bps=100.0),
    REAL.but("rem_patient", remainder="patient"),
    REAL.but("dexslip_1pct", dex_slip_limit=0.01),
    # own footprint
    REAL.but("impact_none", impact="none"),
    REAL.but("impact_hl300", impact="halflife", impact_halflife=300.0),
    REAL.but("impact_hl2000", impact="halflife", impact_halflife=2000.0),
    REAL.but("impact_persist", impact="persist"),
    REAL.but("memory_price", memory="price"),
    REAL.but("memory_none", memory="none"),
    # inventory and transfers
    REAL.but("inv_none", bucket_usd=None),
    REAL.but("inv_500", bucket_usd=500.0),
    REAL.but("inv_2000", bucket_usd=2000.0),
    REAL.but("earn_off", earn_multiple=None),
    REAL.but("transfer_fast", wd_delay=300.0, dep_delay=120.0, patience_s=120.0),
    # costs and speed
    REAL.but("fee_half", fee_mult=0.5),
    REAL.but("cadence_6", cadence=6.0),
    REAL.but("lat_2", latency=dict(LANDING_AUDIT3)),
    REAL.but("lat_engine", latency=dict(LANDING_ENGINE)),
    REAL.but("fill_prev", fill_book="prev"),
    # a slower home connection: hedge 1 s after the swap lands; swaps land >= 3 s after the decision
    REAL.but("hedge_slow", hedge_delay=1.0),
    REAL.but("lat_3", latency={k: 3.0 for k in LANDING_AUDIT3}),
    # transfers impossible (suspended, unpublished): buckets are never refilled
    REAL.but("norot", patience_s=1e12),
    REAL.but("mev_worst", mev_worst=True),
    REAL.but("depth_inrange", depth="min_inrange"),
    REAL.but("lguard_off", l_guard=None),
    # a server next to the exchange: hedge 20 ms after the swap lands, exchange order 50 ms after
    # the decision; venues without book events fill on the row before (optimistic)
    REAL.but("colo", hedge_delay=0.02, cex_delay=0.05, fill_book="prev"),
    REAL.but("colo_cex_first", execution="cex_first", hedge_delay=0.02, cex_delay=0.05, fill_book="prev"),
    REAL.but("colo_fee_half", hedge_delay=0.02, cex_delay=0.05, fill_book="prev", fee_mult=0.5),
    # execution designs
    REAL.but("X_instant", execution="instant"),
    REAL.but("X_cex_first", execution="cex_first"),
    REAL.but("X_simul", execution="simul"),
    REAL.but("X_cex_first_m10", execution="cex_first", margin_bps=10.0),
    REAL.but("X_simul_m10", execution="simul", margin_bps=10.0),
    REAL.but("X_instant_inv_none", execution="instant", bucket_usd=None),
]

# the engine's own settings as closely as this replay can state them: 6 s
# polling, both legs at the decision, 30 bps margin -- the simulator's view
ENGINE_LIKE = REAL.but("ENGINE_LIKE", cadence=6.0, execution="instant", latency=dict(LANDING_ENGINE))

# everything relaxed that a real bot could plausibly relax at once
LOOSE = REAL.but("LOOSE", margin_bps=10.0, min_profit=0.05, max_notional=1000.0, max_gas_frac=None,
                 max_edge_bps=None, repeat_bps=None, hedge_margin_bps=50.0, remainder="patient",
                 earn_multiple=None, bucket_usd=2000.0)
LOOSE_CEX_FIRST = LOOSE.but("LOOSE_cex_first", execution="cex_first")
LOOSE_SIMUL = LOOSE.but("LOOSE_simul", execution="simul")

SETS = {
    "core": [REAL, ENGINE_LIKE, LOOSE, LOOSE_CEX_FIRST, LOOSE_SIMUL],
    "full": [REAL] + ABLATIONS + [ENGINE_LIKE, LOOSE, LOOSE_CEX_FIRST, LOOSE_SIMUL],
}

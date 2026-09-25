# What to do next: strategy options, 2026-09-25

Asked: will the system ever make money, is the market saturated, would more
capital ($1,000 to $100,000) or more testing change it, and what to do now.
Each option below was measured with public data; the funding-carry and
CEX-CEX results were rebuilt independently. Reports:
`docs/evidence-2026-09-24/reports/23-28`.

## Answer

The code is correct now; the lack of profit is the strategy's position in
the market, not a bug. KuCoin-versus-DEX arbitrage is taken by a few
builder-integrated firms that pay 1–4 bps (or earn rebates) and sit next to
the exchanges; this system pays 16–24 bps a leg from Istanbul and cannot be
first. What is left to a system like this is small and does not grow with
capital. None of the alternatives measured beats a Treasury bill at any
capital size. Recommendation: stop building, do not deploy capital into any
of these, keep the tools.

## Who takes the market (report 23)

- Ethereum, Aug 2023–Mar 2025 (Wu et al., AFT 2025): 19 searchers took
  $233.8M from CEX-DEX arbitrage; three (Wintermute, SCP, Kayle) took about
  three quarters, passing ~90% of revenue to their own builders.
- BSC, May–Nov 2025 (Wang et al., arXiv 2602.15395): 48Club and BlockRazor
  build 96% of blocks and, since May 2025, run their own arbitrage;
  opportunities vanish in 150–400 ms.
- Our own chain data agrees: 9–12 bots correct our pools at transaction
  index 1 of the next 0.45 s block, reacting to 15–20 bps KuCoin moves
  against our 24–64 bps break-even.
- The professional fee tier: KuCoin's market-maker programme needs over
  $30M of monthly volume; class-C maker/taker reaches 0%/0.126% only at
  VIP8+.

## What each option earns (all net of fees, periods stated)

| option | $1,000 | $10,000 | $100,000 | why it stops there |
|---|---|---|---|---|
| POP arbitrage (current system) | ~$20–30/day at $2k | ~$44–47/day at $4k; ~$60–66 at $8k | same as $8k | KuCoin's POP book; the replay already buys 56–77% of POP's turnover; ~$2,000 of unhedgeable POP |
| funding carry, BTC/ETH/SOL | ~$16/yr | ~$160–214/yr | ~$1,600–2,140/yr | majors paid 1.6–2.1% APR over 179 days, below T-bills (3.7%); a 36% ETH week in August |
| funding carry, top-N alts | negative | negative | negative | fees took 104–205% of funding; 13% of position-weeks squeezed 30%+ |
| CEX-CEX spot arbitrage | ~$0 | ~$0 | $150–470/day from one 2-hour window, mostly one pump | depth (~$14 average trade), events unpredictable, ~$50,000 of unhedged small caps |
| market making, thin books | ~$0 expected | $0–150/day best case | cannot deploy | VIP0 maker fee equals taker; adverse selection; flow is ~$15k/day on POP |
| LP on DEX pools | — | — | — | fees/LVR 0.03–0.68 on our alt pools (LPs pay the bots), ~1 on majors before protocol fees |
| benchmark: T-bills / stablecoin yield | ~$37/yr | ~$370–420/yr | ~$3,700–4,180/yr | not a business; the bar every strategy must clear |

## What would change the answer, and why it is not recommended

Only structural changes, each a different company: servers in AWS Tokyo
beside the exchanges, bundles to the BSC builders, and a fee tier 5–20×
lower (tens of millions of monthly volume), competing winner-take-all
against firms that already have all three. Longer tests will not help: two
recorded days agree within $1–5 a day, and the funding history is fully
observable. Inventory management would not help either: the constraint is
edge, not bookkeeping.

## Cheap, optional leads (no build)

- A daily monitor of BTC/ETH/SOL trailing 30-day funding: a majors-only
  carry beat T-bills only in 2024 (12.8% funding); consider it only above
  ~8–10% APR, with Portfolio Margin. A treasury overlay, not a business.
- MEXC ANTFUN (Solana): check whether MEXC's deposits are open.
- A Turkish lira premium (cross-border segmentation, the one kind of gap
  the literature finds persistent): unmeasured, regulated.
- The reverse funding trade (long perp, short borrowed spot) held most of
  this window's extreme carry, but borrow limits cap it near $20,000 and a
  crude liquidation charge leaves 0–12% APR; it needs a Binance read-only
  key to measure properly.

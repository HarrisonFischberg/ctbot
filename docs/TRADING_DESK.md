# Hourly crypto paper desk

Run from the repository root on macOS or Linux with Python 3.11+. The desk
has its own reports and simulated balance. Robinhood, Autopilot, dashboard
limits and the main paper account are independent. No exchange login is needed.

```sh
.venv/bin/python -m pip install -e '.[desk]'
.venv/bin/ctbot-desk hunt
.venv/bin/ctbot-desk engine
```

The hunt runs once. The engine stays in the foreground. Open Home or Autopilot in the
CTbot dashboard for the paper account status, positions, fills, strategy checks and latest brief. An empty approval list
means the engine will wait. Use another terminal in the same directory to halt.

```sh
.venv/bin/ctbot-desk kill
.venv/bin/ctbot-desk brief
```

The running engine liquidates simulated positions at last known marks with costs
and exits. Confirm zero positions in reports/paper.json and check engine.log.
If the engine was offline, run it with the flag in place to process the halt.
Only the operator should remove reports/kill.flag after checking the book.
Review reports/drawdown.flag separately. Clearing a flag cannot override
a breached equity threshold.

## Operating rules

* Both hunt and engine accept `--markets BTC/USDT ETH/USDT SOL/USDT`. Keep held
  markets in the list. The engine's `--capital 10000` applies only on first use.
  All commands accept `--reports PATH`. Use the same directory each time.
  The dashboard reads only the default reports directory.
* The scanner fetches 2,400 consecutive closed Binance.US hourly bars per pair and retains up to 8,760 as history grows. It also records
  top-of-book depth, Deribit funding and open interest, and CoinDesk headlines.
  Missing observations are labeled NOT VERIFIED. Price determines the regime.
  Other feeds provide context only. Check reports/research/map.md and dated notes.
* Each batch screens ten unseen rules on the first
  70% only. Ten signal families, 31 filter choices including no filter and
  237 lookbacks across the three default pairs give 220,410 combinations.
  The search uses a fixed order, never choosing parameters based on holdout results.
  It prioritizes training activity consistent with 100 holdout trades, then ranks
  by training net return minus drawdown. Each screen counts toward the multiple-
  testing penalty, including the five eliminated before the holdout. Preserve
  both screens.csv and trials.csv. A screened rule is never recycled, even on
  restart. When the catalog is exhausted the dashboard reports it explicitly.
* The five finalists use the same closed-bar decisions as the engine. An entry
  simulates the next open with a 2% protective stop, 10 basis points of fees
  and 10 basis points of slippage per side. False signals close the position.
  The final 30% must earn a positive net return over at least 100 trades with
  t-statistic above 3, deflated Sharpe probability above 0.95 and drawdown
  below 10%. Historical returns assume full investment per rule. Portfolio
  sizing is separate. The short sample can leave every rule ineligible.
  A fixed watchlist cannot establish survivorship-free results.
* The verifier replays the same calculation from a frozen CSV and checks
  prefixes for lookahead. The ledger counts unique trials, including the
  current batch for the multiple-testing adjustment. Later scans reuse prior
  verdicts even when data changes. Once the fixed library is exhausted,
  scans refresh context only. Preserve reports/trials.csv and snapshots.
  Local files are trusted operator state. Run under a dedicated account.
* Only verified passes with evidence and matching ledger entries reach the
  paper risk wall. It limits estimated loss at the stop to 0.5% of equity,
  caps positions at three and blocks entries after 2% daily loss (UTC) or
  1.5 times worst approved drawdown capped at 10%. Gaps can exceed the budget.
  The engine monitors forming bars for stops and skips late entries after
  the first minute. Reconnects replay missed exits. See risk.log, engine.log,
  trades.csv and paper.json under reports.

## Optional agent review

After a hunt, set ANTHROPIC_API_KEY in the shell and run
`.venv/bin/ctbot-desk consult --goal "Audit the latest five rules"`.
This uses CTbot's Claude integration. Three paid calls send the goal, role
instructions, desk policy, market map, jobs, verdicts and advisory text to
Anthropic. The desk checks its own estimated daily spend before each call
and stops initiating calls at $0.25. The last call may exceed the threshold.
Review reports/advisory.md. Model replies never grant approvals or set sizes.
The scheduled tasks run without models.

## Server setup

On a UTC Linux server with cron and systemd, check the user and paths in
deploy/ctbot-desk.service and deploy/ctbot-desk.cron. Install the extra
in the service user's virtual environment first. Ensure that user owns reports.

```sh
sudo install -m 644 deploy/ctbot-desk.service /etc/systemd/system/
sudo install -m 644 deploy/ctbot-desk.cron /etc/cron.d/ctbot-desk
sudo systemctl daemon-reload
sudo systemctl enable --now ctbot-desk.service
```

Cron supervises parallel research every minute, review at 02:00 and the brief at 07:30.
A nonblocking lock prevents overlapping pools. The parallel coordinator collects
public market data once per session. Workers reuse frozen, digest-checked inputs.
Each group of ten advances five finalists as in a manual hunt. Groups run back
to back, with one writer recording results in deterministic order. The deflated
Sharpe adjustment counts all prior screens and the entire remaining planned
catalog before the first new verdict. Exhaustion stops testing and leaves the
hourly market refresh in place. No tested combination gets another holdout.

On Linux the workers request idle CPU and I/O scheduling and single-threaded
numeric libraries. Available CPUs and memory set concurrency. The coordinator
checks between groups and releases workers on pressure, low disk or inodes,
a kill flag, missing or stale paper snapshots, and from minute 59 through 01
UTC for hourly execution. Cron retries automatically. Inspect reports/parallel.json
for worker count, progress and pause reasons. This command needs the running
paper engine. The manual hunt command remains a single batch.
Systemd restarts the engine after failures. A kill exits cleanly and requires
an operator restart. These files are opt-in and separate from setup-server.sh.

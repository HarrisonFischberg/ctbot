"""`ctbot-dashboard`: local dashboard at http://127.0.0.1:8787. Paper trading only.

Binds to loopback and rejects requests whose Host header is not loopback (blocks DNS
rebinding), or one of the Tailscale names in CTBOT_DASHBOARD_HOSTS (docs/CLOUD_HOSTING.md). Endpoints:
  GET  /            the page (with a per-run random token embedded)
  GET  /api/state   JSON snapshot of the bot's files
  POST /api/trading-modes  QQQ market gauge and aggressive day trading (paper only; changes logged)
  POST /api/paper/order   queue a PAPER buy/sell click for the paper loop to execute
  GET  /api/settings      which keys are set and where from (never the values)
  POST /api/settings      save or remove one key in ~/.ctbot/settings.json (secret_store)
  POST /api/settings/test run the read-only preflight checks
  POST /api/robinhood/connect  start the Robinhood sign-in (opens your browser)
  POST /api/robinhood/disconnect  delete the saved Robinhood sign-in
  GET  /api/bars?symbol=SPY&span=1d  candles for the stock chart (Robinhood, Webull, saved bars)
  POST /api/webull/connect     check the Webull keys; ask for a 2FA token if the Webull app wants one
  POST /api/webull/check       has the 2FA token been approved in the Webull app yet?
  POST /api/webull/disconnect  delete the saved Webull token
  POST /api/assistant/chat     ask the assistant ({conversation_id, message, focus}); history stays here
  POST /api/assistant/apply    apply one proposal by its server-issued id (your Apply click)
  POST /api/assistant/dismiss  drop one proposal by id
  POST /api/assistant/revert   restore the before-value of one applied change, by audit id
  GET  /api/assistant/audit    recent assistant changes, usage and whether a key is set (token required)

The assistant (ctbot.assistant) only proposes; a change needs your click and is re-validated then,
and every proposal and outcome is appended to data/assistant_audit.jsonl. The order POST only appends to the paper queue; it never touches the ledger, Robinhood, or live
code. Every POST requires the page's token header and a same-origin request, so other websites
open in your browser cannot submit clicks or change keys. Stop the server with Ctrl+C.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import asdict, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from ctbot import allocations, auto_invest, manual_queue, secret_store, tuning
from ctbot.config import Settings
from ctbot.dashboard.last_quotes import SessionQuotes
from ctbot.dashboard.state import _read_history, build_state

INDEX = Path(__file__).with_name("index.html")
PAGES = {"/": INDEX.with_name("observatory.html"), "/observatory": INDEX.with_name("observatory.html"), "/classic": INDEX}  # styled page, old link, classic
log = logging.getLogger(__name__)


def _robinhood_md(settings: Settings):
    if settings.market_data != "robinhood":
        return None
    from ctbot.market_data.robinhood_mcp_client import ReadOnlyRobinhoodClient
    from ctbot.market_data.robinhood_readonly import RobinhoodReadOnlyMarketData

    return RobinhoodReadOnlyMarketData(
        ReadOnlyRobinhoodClient(interactive=False).call_many, quote_ttl_s=30.0
    )


TAILNET_NAME = re.compile(r"[a-z0-9-]{1,63}(\.[a-z0-9-]{1,63})*\.ts\.net")


def tailnet_hosts(env: dict[str, str] | None = None) -> list[str]:
    """Extra Host names from CTBOT_DASHBOARD_HOSTS, for reaching the dashboard over Tailscale.

    Only Tailscale MagicDNS names (*.ts.net) are accepted: they resolve only inside your tailnet,
    so the dashboard still never answers a public name. The server keeps listening on loopback.
    """
    raw = (os.environ if env is None else env).get("CTBOT_DASHBOARD_HOSTS", "")
    names = [n.strip().lower() for n in raw.split(",") if n.strip()]
    bad = [n for n in names if not TAILNET_NAME.fullmatch(n)]
    if bad:
        raise SystemExit(f"CTBOT_DASHBOARD_HOSTS accepts only Tailscale *.ts.net names, not {', '.join(bad)}")
    return names


def make_handler(settings: Settings, port: int, assistant_client=None):
    from ctbot.dashboard.candles import CandleSource
    from ctbot.market_data.webull_client import WebullClient

    md = _robinhood_md(settings)
    quotes = SessionQuotes(md.quotes, settings.last_quotes_path) if md is not None else None
    webull = WebullClient()
    candles = CandleSource(md, webull)
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    allowed_origins = {f"http://{h}" for h in allowed_hosts}
    for name in tailnet_hosts():  # `tailscale serve` proxies https://<name> to this loopback port
        allowed_hosts.add(name)
        allowed_origins.add(f"https://{name}")
    token = secrets.token_urlsafe(24)

    def current_settings() -> Settings:
        """Settings as of now: the account saved on the Settings tab and the assistant's tuning."""
        live = replace(settings,
                       robinhood_account_number=os.environ.get("ROBINHOOD_ACCOUNT_NUMBER", "").strip(),
                       robinhood_account_nickname=os.environ.get("ROBINHOOD_ACCOUNT_NICKNAME", "").strip())
        tuning.reload_if_changed()
        try:
            return tuning.overlay(live)
        except ValueError:  # a bad value in .env: show what the bot started with
            return live

    def queue_order(body: dict) -> tuple[int, dict]:
        side = body.get("side")
        symbol = str(body.get("symbol", "")).upper()
        if side not in ("buy", "sell") or not re.fullmatch(r"[A-Z][A-Z.]{0,9}", symbol):
            return 400, {"error": "side must be buy or sell, with a valid symbol"}
        notional = body.get("notional")
        if side == "buy":
            try:
                notional = float(notional) if notional is not None else None
            except (TypeError, ValueError):
                return 400, {"error": "notional must be a number"}
            if notional is not None and not (1.0 <= notional <= settings.risk.max_trading_capital):
                return 400, {"error": f"notional must be $1-${settings.risk.max_trading_capital:.0f}"}
        idea = None
        if body.get("idea_id"):  # trust the bot's own idea record, not the browser
            idea = next((i for i in _read_history(settings.ideas_path)
                         if i.get("id") == body["idea_id"]), None)
            if idea is None or idea.get("symbol") != symbol:
                return 400, {"error": "unknown idea"}
        d = (idea or {}).get("decision") or {}
        order = manual_queue.enqueue(
            settings.manual_orders_path, side=side, symbol=symbol, notional=notional,
            idea_id=(idea or {}).get("id"), strategies=(idea or {}).get("strategies"),
            stop_loss_pct=d.get("stop_loss_pct"), take_profit_pct=d.get("take_profit_pct"),
            signals=(idea or {}).get("signals"),
        )
        log.info("queued paper %s %s (%s)", side, symbol, order["id"])
        return 202, {"queued": order["id"]}

    login: dict = {"proc": None, "started": 0.0}

    def settings_status() -> dict:
        from ctbot.market_data.robinhood_mcp_client import TOKEN_PATH

        p = login["proc"]
        if p is not None and p.poll() is None and time.time() - login["started"] > 300:
            p.terminate()  # sign-in abandoned: free the callback port
            p.wait(5)
        running = p is not None and p.poll() is None
        tok = webull.saved_token() or {}
        return {
            "keys": secret_store.status(),
            "robinhood": {"signed_in": TOKEN_PATH.exists(), "connecting": running,
                          "last_exit": None if p is None or running else p.returncode},
            # never the token itself: only whether one is saved and its status
            "webull": {"configured": webull.configured, "token": tok.get("status"), **wb},
        }

    wb: dict = {"needs_token": None, "checked": None, "error": None}  # last Connect result

    def webull_connect(_body: dict) -> tuple[int, dict]:
        from ctbot.net import SourceUnavailable

        wb.update(error=None, checked=None)
        if not webull.configured:
            return 400, {"error": "save the Webull App Key and App Secret first"}
        try:
            wb["needs_token"] = webull.token_required()
            if wb["needs_token"] and (webull.saved_token() or {}).get("status") != "NORMAL":
                webull.create_token()  # Webull texts a code; the user enters it in the Webull app
            if not wb["needs_token"] or webull.check_token() == "NORMAL":
                bars = webull.bars(["SPY"], "day", 5).get("SPY") or []
                wb["checked"] = f"SPY closed at {bars[-1].close:.2f} on {bars[-1].ts.date()}" if bars else "connected"
        except SourceUnavailable as e:
            wb["error"] = str(e)
        log.info("Webull connect: token %s, %s", "needed" if wb["needs_token"] else "not needed",
                 "ok" if wb["checked"] else "not yet")
        return 200, settings_status()

    def webull_check(_body: dict) -> tuple[int, dict]:
        from ctbot.net import SourceUnavailable

        try:
            if webull.check_token() == "NORMAL" and not wb["checked"]:
                return webull_connect({})
        except SourceUnavailable as e:
            wb["error"] = str(e)
        return 200, settings_status()

    def webull_disconnect(_body: dict) -> tuple[int, dict]:
        webull.forget_token()
        wb.update(needs_token=None, checked=None, error=None)
        log.info("Webull token deleted from this machine")
        return 200, settings_status()

    def save_setting(body: dict) -> tuple[int, dict]:
        key, value = body.get("key"), body.get("value", "")
        if not isinstance(key, str) or not isinstance(value, str):
            return 400, {"error": "key and value must be text"}
        try:
            secret_store.save(key, value)
        except ValueError as e:
            return 400, {"error": str(e)}
        value = value.strip()
        if value:
            os.environ[key] = value
        else:  # removed from Settings: fall back to .env, if it has one
            from dotenv import dotenv_values, find_dotenv

            fallback = dotenv_values(find_dotenv(usecwd=True)).get(key)
            if fallback:
                os.environ[key] = fallback
            else:
                os.environ.pop(key, None)
        log.info("setting %s %s", key, "saved" if value else "removed")  # never the value
        return 200, settings_status()

    def test_connections(_body: dict) -> tuple[int, dict]:
        from ctbot.preflight import run_checks

        return 200, {"checks": run_checks(Settings.from_env(dict(os.environ)))}

    def connect_robinhood(_body: dict) -> tuple[int, dict]:
        p = login["proc"]
        if p is not None and p.poll() is None:
            return 409, {"error": "a Robinhood sign-in is already open in your browser"}
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        with open(settings.log_dir / "robinhood-login.log", "ab") as out:
            login["proc"] = subprocess.Popen(
                [sys.executable, "-m", "ctbot.market_data.robinhood_mcp_client"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            )
        login["started"] = time.time()
        log.info("started Robinhood sign-in (pid %s)", login["proc"].pid)
        return 202, settings_status()

    def launchable() -> set[str]:
        from ctbot.strategies.registry import load_strategy_config

        cfg = load_strategy_config(settings.strategies_file)
        return {name for name, t in cfg.items() if t.get("enabled")}

    def launch(body: dict) -> tuple[int, dict]:
        name = body.get("strategy")
        if name not in launchable():
            return 400, {"error": "unknown or disabled strategy"}
        def pct(key):  # optional percentage, sent as a fraction (0.1 = 10%)
            v = body.get(key)
            return None if v in (None, "", 0) else float(v)

        try:
            capital = float(body.get("capital"))
            free = auto_invest.free_for(settings, name)
            if capital > free + 0.01:
                raise ValueError(f"only ${max(0.0, free):,.0f} of buying power is free; the rest is kept for "
                                 "strategies you already invested in")
            run = allocations.start(settings.allocations_path, name, capital, settings.risk.max_trading_capital,
                                    pct("max_loss_pct"), pct("take_profit_pct"))
        except (TypeError, ValueError) as e:
            msg = str(e)
            return 400, {"error": msg if isinstance(e, ValueError) and ("$" in msg or "%" in msg) else "amounts must be numbers"}
        log.info("launcher: start %s with $%.2f (paper)", name, run["capital"])
        return 200, {"run": run}

    def launch_auto(body: dict) -> tuple[int, dict]:
        """Invest for me: save the amount and max loss; the bot keeps picking and funding from it."""
        try:
            amount = min(float(body.get("amount")), settings.risk.max_trading_capital)
            loss = float(body["max_loss_pct"]) if body.get("max_loss_pct") else None
        except (TypeError, ValueError):
            return 400, {"error": "amount must be a number"}
        if amount < 10 or (loss is not None and not 0.01 <= loss <= 0.9):
            return 400, {"error": "amount must be at least $10 and max loss 1%-90%"}
        auto_invest.save(settings, amount, loss)
        started = auto_invest.run(settings, datetime.now(timezone.utc), force=True)
        picks = json.loads(auto_invest.path(settings).read_text())["picks"]
        if not picks:
            return 400, {"error": "no strategy has a winning simulated year to invest in yet (run ctbot-perf)"}
        return 200, {"picks": picks, "started": started, "amount": amount}

    def launch_auto_off(_body: dict) -> tuple[int, dict]:  # strategies keep running; no more re-picks
        auto_invest.path(settings).unlink(missing_ok=True)
        return 200, {"auto": None}

    def paper_topup(_body: dict) -> tuple[int, dict]:
        """Ask the paper bot to add cash up to MAX_TRADING_CAPITAL (it owns the ledger)."""
        req = settings.paper_ledger_path.with_name("paper_topup.json")
        req.parent.mkdir(parents=True, exist_ok=True)
        req.write_text(json.dumps({"to": settings.risk.max_trading_capital}))
        log.info("top up requested: paper equity to $%.0f", settings.risk.max_trading_capital)
        return 202, {"to": settings.risk.max_trading_capital}

    def paper_kill_reset(_body: dict) -> tuple[int, dict]:
        """Ask the paper bot to clear its emergency stop (it holds the latch in memory)."""
        risk = settings.paper_risk_state_path
        if not (risk.exists() and json.loads(risk.read_text()).get("kill_switch")):
            return 409, {"error": "the emergency stop is not on"}
        req = settings.paper_ledger_path.with_name("paper_kill_reset.json")
        req.parent.mkdir(parents=True, exist_ok=True)
        req.write_text("{}")
        log.info("clear emergency stop requested (paper)")
        return 202, {}

    def pause_all(body: dict) -> tuple[int, dict]:
        """Pause all strategies: the HALT file stops new buys; stops, targets and sells keep running."""
        halt = settings.halt_path
        if body.get("paused") is True:
            halt.parent.mkdir(parents=True, exist_ok=True)
            halt.write_text("paused from the dashboard\n")
        elif body.get("paused") is False:
            halt.unlink(missing_ok=True)
        else:
            return 400, {"error": "paused must be true or false"}
        log.info("all strategies %s (paper)", "paused: no new buys" if halt.exists() else "resumed")
        return 200, {"paused": halt.exists()}

    def launch_stop(body: dict) -> tuple[int, dict]:
        try:
            allocations.stop(settings.allocations_path, str(body.get("strategy")))
        except ValueError as e:
            return 400, {"error": str(e)}
        log.info("launcher: stop %s (paper)", body.get("strategy"))
        return 200, {"stopping": body.get("strategy")}

    def disconnect_robinhood(_body: dict) -> tuple[int, dict]:
        """Delete the Robinhood sign-in saved on this machine (data deletion, safeguard 20)."""
        from ctbot.market_data.robinhood_mcp_client import TOKEN_PATH

        p = login["proc"]
        if p is not None and p.poll() is None:
            p.terminate()
        TOKEN_PATH.unlink(missing_ok=True)
        log.info("Robinhood sign-in deleted from this machine")
        return 200, settings_status()

    from ctbot.assistant import audit as assistant_audit
    from ctbot.assistant.actions import Backend, Proposals
    from ctbot.assistant.chat import Assistant

    proposals = Proposals(Backend(settings=current_settings, launch=launch, launch_stop=launch_stop,
                                  queue_order=queue_order,
                                  audit_path=settings.paper_ledger_path.with_name("assistant_audit.jsonl")))
    assistant = Assistant(current_settings,
                          lambda: build_state(current_settings(), quotes, datetime.now(timezone.utc)),
                          proposals, settings.paper_ledger_path.with_name("assistant_usage.json"),
                          client=assistant_client)

    def assistant_chat(body: dict) -> tuple[int, dict]:
        return 200, assistant.chat(body.get("conversation_id"), body.get("message"), body.get("focus"))

    def assistant_apply(body: dict) -> tuple[int, dict]:
        try:
            out = proposals.apply(body.get("proposal_id"))
        except KeyError as e:
            return 410, {"error": e.args[0]}
        log.info("assistant: %s %s", "applied" if out["ok"] else "apply failed", out.get("summary") or out.get("error"))
        return (200 if out["ok"] else 400), out

    def assistant_dismiss(body: dict) -> tuple[int, dict]:
        try:
            return 200, proposals.dismiss(body.get("proposal_id"))
        except KeyError as e:
            return 410, {"error": e.args[0]}

    def assistant_revert(body: dict) -> tuple[int, dict]:
        try:
            out = proposals.revert(body.get("audit_id"))
        except KeyError as e:
            return 404, {"error": e.args[0]}
        except ValueError as e:
            return 400, {"error": str(e)}
        log.info("assistant: revert %s", "applied" if out["ok"] else "failed")
        return (200 if out["ok"] else 400), out

    def assistant_log() -> dict:
        return {"entries": assistant_audit.recent(proposals.backend.audit_path), **assistant.status()}

    def save_autopilot(body: dict) -> tuple[int, dict]:
        from ctbot import autopilot

        if current_settings().mode.value != "paper":
            return 400, {"error": "the autopilot is paper only"}
        try:
            path = current_settings().autopilot_path  # keep fields the page doesn't send (min_confidence)
            cfg = autopilot.validate({**asdict(autopilot.load(path)), **body})
        except (TypeError, ValueError) as e:
            return 400, {"error": str(e)}
        autopilot.save(path, cfg)
        log.info("autopilot: %s, max loss %.0f%%, give-back %.0f%%, Claude floor %.0f%%", "on" if cfg.enabled else "off",
                 cfg.max_loss_pct * 100, cfg.giveback_pct * 100, cfg.min_confidence * 100)
        return 200, {"ok": True, "enabled": cfg.enabled, "max_loss_pct": cfg.max_loss_pct, "giveback_pct": cfg.giveback_pct,
                     "min_confidence": cfg.min_confidence, "max_drawdown_pct": cfg.max_drawdown_pct}

    def decide_promotion(body: dict) -> tuple[int, dict]:
        from ctbot import promote

        if current_settings().mode.value != "paper":
            return 400, {"error": "promotions are paper only"}
        if body.get("undo") is not True and not isinstance(body.get("approve"), bool):
            return 400, {"error": "approve must be true or false"}
        try:
            now, pid = datetime.now(timezone.utc), str(body.get("id", ""))
            item = (promote.undo(current_settings(), pid, now) if body.get("undo") is True
                    else promote.decide(current_settings(), pid, body["approve"], now))
        except ValueError as e:
            return 400, {"error": str(e)}
        log.info("promotion %s: %s (%s)", item["id"], item["status"], item["title"])
        return 200, {"ok": True, "status": item["status"]}

    def save_trading_modes(body: dict) -> tuple[int, dict]:
        from ctbot import trading_modes

        if current_settings().mode.value != "paper":
            return 400, {"error": "trading modes are paper only"}
        path = current_settings().trading_modes_path
        try:
            cfg = trading_modes.validate({**asdict(trading_modes.load(path)), **body})
        except (TypeError, ValueError) as e:
            return 400, {"error": str(e)}
        for ch in trading_modes.save(path, cfg):
            log.info("trading modes: %s %s -> %s", ch["field"], ch["from"], ch["to"])
        return 200, {"ok": True, **asdict(cfg), "log": trading_modes.changes(path)}

    routes = {
        "/api/autopilot": save_autopilot,
        "/api/trading-modes": save_trading_modes,
        "/api/promotions/decide": decide_promotion,
        "/api/assistant/chat": assistant_chat,
        "/api/assistant/apply": assistant_apply,
        "/api/assistant/dismiss": assistant_dismiss,
        "/api/assistant/revert": assistant_revert,
        "/api/robinhood/disconnect": disconnect_robinhood,
        "/api/launch": launch,
        "/api/launch/stop": launch_stop,
        "/api/pause": pause_all,
        "/api/launch/auto": launch_auto,
        "/api/launch/auto/off": launch_auto_off,
        "/api/paper/topup": paper_topup,
        "/api/paper/kill_reset": paper_kill_reset,
        "/api/paper/order": queue_order,
        "/api/settings": save_setting,
        "/api/settings/test": test_connections,
        "/api/robinhood/connect": connect_robinhood,
        "/api/webull/connect": webull_connect,
        "/api/webull/check": webull_check,
        "/api/webull/disconnect": webull_disconnect,
    }

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Vary", "Accept-Encoding")
            if len(body) > 1024 and ctype.startswith(("text/", "application/json")) \
                    and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                body = gzip.compress(body, 6)  # the page and /api/state shrink ~5-10x over Tailscale
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 (http.server API)
            if self.headers.get("Host") not in allowed_hosts:
                return self._send(403, b"forbidden", "text/plain")
            path = self.path.split("?", 1)[0]
            if path in PAGES:
                panel = INDEX.with_name("desk.html").read_text()
                page = PAGES[path].read_text().replace("<!--PAPER_DESK-->", panel)
                page = page.replace("__CTBOT_TOKEN__", token)
                return self._send(200, page.encode(), "text/html; charset=utf-8")
            m = re.fullmatch(r"/fonts/([a-z0-9-]+\.woff2)", path)
            if m:  # the dashboard's bundled fonts (SIL OFL), so the page needs no font CDN
                f = INDEX.with_name("fonts") / m.group(1)
                if f.is_file():
                    return self._send(200, f.read_bytes(), "font/woff2")
                return self._send(404, b"not found", "text/plain")
            m = re.fullmatch(r"/reports/([A-Za-z0-9_.-]+\.html)", path)
            if m:  # quantstats tearsheets, served only from data/reports
                f = Path("data/reports") / m.group(1)
                if f.is_file():
                    return self._send(200, f.read_bytes(), "text/html; charset=utf-8")
                return self._send(404, b"not found", "text/plain")
            if path == "/api/settings":
                return self._send(200, json.dumps(settings_status()).encode(), "application/json")
            if path == "/api/bars":
                q = parse_qs(self.path.partition("?")[2])
                sym = (q.get("symbol") or [""])[0].upper()
                if not re.fullmatch(r"[A-Z][A-Z.]{0,9}", sym):
                    return self._send(400, b'{"error": "bad symbol"}', "application/json")
                out = candles.get(sym, (q.get("span") or ["1d"])[0])
                return self._send(200, json.dumps(out).encode(), "application/json")
            if path == "/api/assistant/audit":  # holds your chat messages: page token required
                if not secrets.compare_digest(self.headers.get("X-Ctbot-Token", ""), token):
                    return self._send(403, b"bad token", "text/plain")
                return self._send(200, json.dumps(assistant_log(), default=str).encode(), "application/json")
            if path == "/api/state":
                # account saved on the Settings tab and the assistant's tuning show at once
                state = build_state(current_settings(), quotes, datetime.now(timezone.utc))
                return self._send(200, json.dumps(state, default=str).encode(), "application/json")
            return self._send(404, b"not found", "text/plain")

        def do_POST(self):  # noqa: N802 (http.server API)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0

            def reject(code: int, msg: bytes):
                self.rfile.read(min(max(length, 0), 1 << 20))  # unread bytes would reset the connection
                return self._send(code, msg, "text/plain")

            if self.headers.get("Host") not in allowed_hosts:
                return reject(403, b"forbidden")
            origin = self.headers.get("Origin")
            if origin is not None and origin not in allowed_origins:
                return reject(403, b"forbidden origin")
            if not secrets.compare_digest(self.headers.get("X-Ctbot-Token", ""), token):
                return reject(403, b"bad token")
            path = self.path.split("?", 1)[0]
            route = routes.get(path)
            if route is None:
                return reject(404, b"not found")
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return reject(415, b"json only")
            if not 0 < length <= (8192 if path == "/api/assistant/chat" else 4096):  # chat: room for UTF-8
                return reject(413, b"bad length")
            try:
                body = json.loads(self.rfile.read(length))
            except json.JSONDecodeError:
                return self._send(400, b"bad json", "text/plain")
            try:
                status, payload = route(body if isinstance(body, dict) else {})
            except Exception as e:  # noqa: BLE001 - answer with JSON, never drop the connection
                log.exception("%s failed", path)
                status, payload = 500, {"error": f"the dashboard hit an error ({type(e).__name__}); see its terminal"}
            return self._send(status, json.dumps(payload).encode(), "application/json")

        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="ctbot dashboard (paper clicks only)")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "httpx2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    settings = Settings.from_env()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(settings, args.port))
    print(f"ctbot dashboard (paper only): http://127.0.0.1:{args.port}  — Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

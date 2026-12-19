from __future__ import annotations

import argparse
import asyncio
import hashlib
import math
import os
import random
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.dom import NoMatches
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Button, Input, ListItem, ListView, Static

from src.learning.bandit_brain import BanditBrain

from ui.data_adapter import BotSnapshot, ReadOnlyBotAdapter, TradeItem
from ui.render.glyphs import AGENT_NAMES, get_glyph_frame
from ui.render.surface import PnLSurfaceRenderer

SLASH_COMMANDS = [
    "/buy",
    "/sell",
    "/risk",
    "/risk set kelly",
    "/agent",
    "/mode paper",
    "/mode live",
    "/replay",
    "/theme",
    "/engine start|stop|status",
    "/arena",
    "/help",
]


class TradeListItem(ListItem):
    def __init__(self, label: str, trade: TradeItem) -> None:
        super().__init__(Static(label))
        self.trade = trade


class TradeDetailModal(ModalScreen[None]):
    BINDINGS = [Binding("escape", "dismiss_modal", "Close")]

    def __init__(self, trade: TradeItem) -> None:
        super().__init__()
        self.trade = trade

    def compose(self) -> ComposeResult:
        sign = "+" if self.trade.pnl > 0 else ("-" if self.trade.pnl < 0 else "")
        pnl_color = "#22c55e" if self.trade.pnl > 0 else ("#ef4444" if self.trade.pnl < 0 else "#9ca3af")
        with Vertical(id="modal-box"):
            yield Static(
                f"[bold]TRADE #{self.trade.trade_id} DETAIL[/]   [{pnl_color} bold]{sign}${abs(self.trade.pnl):.2f}[/]"
            )
            yield Static(f"\n[bold]{self.trade.market}[/] · {self.trade.side} · {self.trade.size}\n")
            yield Static(f"[#22d3ee bold]AGENT DECISION TRAIL[/]\n[#9ca3af]{self.trade.trail}[/]\n")
            yield Button("CLOSE [ESC]", id="modal-close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "modal-close":
            self.dismiss(None)

    def action_dismiss_modal(self) -> None:
        self.dismiss(None)


class ConfirmActionModal(ModalScreen[bool]):
    BINDINGS = [
        Binding("y", "confirm_yes", "Confirm"),
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static("[#ef4444 bold]CONFIRM CRITICAL ACTION[/]\n")
            yield Static(f"{self.message}\n")
            with Horizontal():
                yield Button("CONFIRM [Y]", id="confirm-yes", variant="error")
                yield Button("CANCEL [ESC]", id="confirm-no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-yes")

    def action_confirm_yes(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class PolymarketCommandCenter(App[None]):
    CSS_PATH = [str(Path(__file__).parent / "themes" / "default.tcss")]

    BINDINGS = [
        Binding("/", "focus_command", "Command", show=False),
        Binding("1", "focus_agent(0)", "Agent 1", show=False),
        Binding("2", "focus_agent(1)", "Agent 2", show=False),
        Binding("3", "focus_agent(2)", "Agent 3", show=False),
        Binding("4", "focus_agent(3)", "Agent 4", show=False),
        Binding("5", "focus_agent(4)", "Agent 5", show=False),
        Binding("t", "toggle_contrast", "Contrast", show=False),
        Binding("r", "toggle_motion", "Reduce Motion", show=False),
        Binding("space", "toggle_replay", "Play/Pause", show=False),
        Binding("p", "toggle_engine", "Engine", show=False),
        Binding("v", "toggle_view", "Split View", show=False),
        Binding("left", "scrub_replay(-1)", "Scrub Back", show=False),
        Binding("right", "scrub_replay(1)", "Scrub Forward", show=False),
        Binding("q", "quit_clean", "Quit", show=False),
    ]

    def __init__(
        self,
        *,
        demo: bool = False,
        no_anim: bool = False,
        replay_session: str | None = None,
        spawn_engine: bool = False,
        bankroll: float = 20.0,
        interval: float = 5.0,
        market_limit: int = 150,
    ) -> None:
        super().__init__()
        self.demo = demo
        self.reduce_motion = no_anim
        self.high_contrast = False
        self.replay_mode = replay_session is not None
        self.replay_playing = self.replay_mode
        self.replay_cursor = 0
        self.spawn_engine = spawn_engine
        self.bankroll = bankroll
        self.interval = interval
        self.market_limit = market_limit
        self.engine_proc: subprocess.Popen[str] | None = None
        self.engine_log_file: "TextIO | None" = None
        self.engine_running = False
        self.engine_error: str | None = None
        self._repo_root = Path(__file__).resolve().parents[1]
        self.engine_log_path = self._repo_root / "data" / "shadow" / "engine_runtime.log"

        self.adapter = ReadOnlyBotAdapter(demo=demo)
        self.snapshot: BotSnapshot = self.adapter.load_snapshot()
        self.surface_renderer = PnLSurfaceRenderer(cols=62, rows=20)
        if self.replay_mode and self.snapshot.pnl_curve:
            self.replay_cursor = len(self.snapshot.pnl_curve)

        self.tick = 0
        self.orbit_angle = 0.65
        self.drop_anim = 0.0
        self.surface_flash = 0
        self.scanline_ticks = 0
        self.active_agent = 0
        self.view_mode = "SHARED"  # "SHARED" or "TOURNAMENT"
        self.cmd_history: list[str] = ["/risk", "/agent 2"]
        self.history_idx = -1

    def compose(self) -> ComposeResult:
        yield Static("", id="scanline-banner")
        with Vertical(id="terminal-shell"):
            with Horizontal(id="top-header"):
                with Horizontal(id="header-left"):
                    yield Static("POLYMARKET // BOT-CORE", classes="brand-title")
                    yield Static("v1.0", classes="brand-ver")
                    yield Button("PAPER", id="mode-badge")
                    yield Button("● WS: LIVE · 14ms", id="ws-status")
                with Horizontal(id="header-right"):
                    yield Static("", id="header-pnl")
                    yield Static("REPLAY", id="replay-pill")
                    yield Static("00:00:00 UTC", id="session-clock")

            with Horizontal(id="main-grid"):
                with Vertical(id="agent-rail"):
                    with Horizontal(classes="rail-header"):
                        yield Static("AGENTS // HIERARCHY", classes="rail-title")
                        yield Button("PULSE", id="btn-pulse")
                    for idx, (name, _) in enumerate(AGENT_NAMES):
                        with Horizontal(
                            id=f"agent-card-{idx}",
                            classes="agent-card active" if idx == 0 else "agent-card",
                        ):
                            yield Static("", id=f"glyph-{idx}", classes="agent-glyph")
                            yield Static(f"{name}\n[#9ca3af]...[/]", id=f"agent-info-{idx}", classes="agent-info")
                        if idx < 4:
                            yield Static("│", id=f"rail-{idx}", classes="handoff-rail")
                    yield Static("ACTIVE: 30 FPS · IDLE: 10 FPS", id="agent-fps-footer")

                with Vertical(id="center-stage"):
                    with Horizontal(id="surface-topbar"):
                        yield Static("3D P&L SURFACE // TERRAIN  [#22d3ee]ORBIT: AUTO[/]", id="surface-title")
                        yield Button("DROP TRADE", id="btn-drop-trade")
                        yield Button("▶ REPLAY", id="btn-replay")
                    yield Static("", id="ascii-surface-view")
                    yield Static("", id="surface-axis-bar")

                with Vertical(id="risk-rail"):
                    with Horizontal(classes="rail-header"):
                        yield Static("RISK // TELEMETRY", classes="rail-title")
                        yield Button("TEST LIMIT", id="btn-risk-sim")
                    yield Static("", id="card-kelly", classes="risk-card")
                    yield Static("", id="card-drawdown", classes="risk-card")
                    yield Static("", id="card-streak", classes="risk-card")
                    yield Static("", id="card-budget", classes="risk-card")

            with Horizontal(id="bottom-deck"):
                with Vertical(id="command-deck"):
                    yield Static("[bold #9ca3af]COMMAND DECK[/]   [#7d8594]/buy  /risk  /mode live  /replay[/]")
                    yield Input(
                        placeholder="/buy US-FED-HOLD 250  ·  Tab to autocomplete",
                        id="cmd-input",
                    )
                    yield Static("Ready. Type /help for commands or press / to focus.", id="cmd-output")
                with Vertical(id="trade-tape-panel"):
                    yield Static("[bold #9ca3af]TRADE TAPE // LIVE STREAM[/]   [#7d8594]ENTER TO INSPECT TRAIL[/]")
                    yield ListView(id="trade-tape-list")

            yield Static(
                "[#22d3ee bold]/[/] Command   [#22d3ee bold]1-5[/] Agent   "
                "[#22d3ee bold]T[/] Contrast   [#22d3ee bold]R[/] Reduce Motion   "
                "[#22d3ee bold]Space[/] Play/Pause   [#22d3ee bold]P[/] Engine   "
                "[#22d3ee bold]Q[/] Quit   "
                "│  SQLITE READ-ONLY · 100ms POLL   │   "
                "[#22d3ee]/engine start|stop|status[/]",
                id="app-footer",
            )

    def on_mount(self) -> None:
        if self.spawn_engine and not self.demo:
            self._start_engine_subprocess()

        if self.replay_mode:
            self.query_one("#replay-pill", Static).add_class("visible")
            self.query_one("#btn-replay", Button).label = "⏸ PLAYING"

        self._update_engine_status_ui()

        interval = 0.066 if not self.reduce_motion else 0.25
        self.set_interval(interval, self._on_animation_tick)
        self.set_interval(0.5, self._on_data_poll)
        self._render_tape()
        self._render_all()

    def _start_engine_subprocess(self) -> None:
        if self.engine_proc is not None and self.engine_proc.poll() is None:
            return  # already running
        script = self._repo_root / "scripts" / "tools" / "run_shadow_live.py"
        if not script.exists():
            self.engine_error = "scripts/tools/run_shadow_live.py not found"
            self.engine_running = False
            self._update_engine_status_ui()
            return
        # Ensure repo root is on PYTHONPATH and set as cwd so run_shadow_live.py
        # (which imports `src.*`) never fails on module imports, regardless of
        # the working directory the TUI was launched from.
        shadow_dir = self._repo_root / "data" / "shadow"
        shadow_dir.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        env["PYTHONPATH"] = str(self._repo_root) + os.pathsep + env.get("PYTHONPATH", "")
        self.engine_log_file = open(self.engine_log_path, "a", encoding="utf-8", buffering=1)
        self.engine_proc = subprocess.Popen(
            [
                sys.executable,
                str(script),
                "--bankroll",
                str(self.bankroll),
                "--interval",
                str(self.interval),
                "--market-limit",
                str(self.market_limit),
                "--cycles",
                "0",
            ],
            stdout=self.engine_log_file,
            stderr=subprocess.STDOUT,
            cwd=str(self._repo_root),
            env=env,
            text=True,
        )
        self.engine_running = True
        self.engine_error = None
        self._update_engine_status_ui()

    def _stop_engine_subprocess(self) -> None:
        self.engine_running = False
        if self.engine_proc is not None and self.engine_proc.poll() is None:
            self.engine_proc.terminate()
            try:
                self.engine_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.engine_proc.kill()
        self.engine_proc = None
        if self.engine_log_file is not None:
            try:
                self.engine_log_file.close()
            except Exception:
                pass
            self.engine_log_file = None
        self._update_engine_status_ui()

    def _update_engine_status_ui(self) -> None:
        try:
            ws_btn = self.query_one("#ws-status", Button)
        except NoMatches:
            # Widget not composed yet (app still mounting); skip UI update.
            return
        if self.engine_error:
            ws_btn.label = f"○ ENGINE: ERROR — {self.engine_error}"
            self.engine_running = False
        elif self.engine_running and self.engine_proc is not None:
            pid = self.engine_proc.pid
            ws_suffix = " · WS: LIVE" if self.snapshot.ws_connected else " · WS: IDLE"
            ws_btn.label = f"● ENGINE: RUNNING (PID {pid}){ws_suffix}"
        else:
            ws_suffix = " · WS: LIVE" if self.snapshot.ws_connected else " · WS: IDLE"
            ws_btn.label = f"○ ENGINE: STOPPED{ws_suffix}"

    def _toggle_ws(self) -> None:
        self.snapshot.ws_connected = not self.snapshot.ws_connected
        self._update_engine_status_ui()
        if not self.reduce_motion:
            banner = self.query_one("#scanline-banner", Static)
            banner.update(
                "══════════════ WS RECONNECTED · STREAM SYNCED ══════════════"
                if self.snapshot.ws_connected
                else "══════════════ WS CONNECTION LOST · SCANLINE ══════════════"
            )
            banner.add_class("active")
            self.scanline_ticks = 12

    def _on_data_poll(self) -> None:
        if self.demo:
            self._update_engine_status_ui()
            return
        # Monitor the background shadow engine subprocess lifecycle. If it was
        # running but exited unexpectedly, capture the fact and surface it so the
        # user is not left looking at a stale "RUNNING" indicator.
        if self.engine_proc is not None:
            rc = self.engine_proc.poll()
            if rc is not None and self.engine_running:
                self.engine_running = False
                self.engine_error = f"shadow engine exited with code {rc}"
                out = self.query_one("#cmd-output", Static)
                out.update(
                    f"[#ef4444]Shadow engine stopped (exit code {rc}). "
                    f"See data/shadow/engine_runtime.log[/]"
                )
        prev_count = len(self.snapshot.trades)
        new_snap = self.adapter.load_snapshot()
        new_snap.mode = self.snapshot.mode
        new_snap.ws_connected = self.snapshot.ws_connected
        self.snapshot = new_snap
        if len(self.snapshot.trades) > prev_count and not self.reduce_motion:
            self.drop_anim = 1.0
            self.surface_flash = 8
        self._render_tape()
        self._update_engine_status_ui()

    def _on_animation_tick(self) -> None:
        self.tick += 1
        if self.replay_mode and self.replay_playing and self.snapshot.pnl_curve:
            if self.tick % 4 == 0:
                self.replay_cursor = (self.replay_cursor % len(self.snapshot.pnl_curve)) + 1
        if not self.reduce_motion:
            self.orbit_angle += 0.018
            if self.drop_anim > 0.0:
                self.drop_anim = max(0.0, self.drop_anim - 0.05)
            if self.surface_flash > 0:
                self.surface_flash -= 1
            if self.scanline_ticks > 0:
                self.scanline_ticks -= 1
                if self.scanline_ticks == 0:
                    self.query_one("#scanline-banner", Static).remove_class("active")
        self._render_all()

    def _active_curve(self) -> list[float]:
        curve = self.snapshot.pnl_curve
        if self.replay_mode and curve:
            end = max(1, min(len(curve), self.replay_cursor))
            return curve[:end]
        return curve

    def _render_all(self) -> None:
        # Guard: skip render until widgets are composed (animation timer may
        # fire during mount before the DOM is ready).
        try:
            self.query_one("#header-pnl", Static)
        except NoMatches:
            return

        s = self.snapshot
        curve = self._active_curve()
        now_utc = datetime.now(tz=timezone.utc).strftime("%H:%M:%S UTC")

        sign = "+" if s.session_pnl >= 0 else "-"
        pnl_col = "#22c55e" if s.session_pnl >= 0 else "#ef4444"
        self.query_one("#header-pnl", Static).update(
            f"[#7d8594]SESSION P&L[/] [{pnl_col} bold]{sign}${abs(s.session_pnl):,.2f}[/]"
        )
        self.query_one("#session-clock", Static).update(now_utc)

        for idx, (name, color) in enumerate(AGENT_NAMES):
            glyph = get_glyph_frame(
                idx,
                self.tick,
                is_active=(idx == self.active_agent),
                drawdown_pct=s.drawdown_pct,
                reduce_motion=self.reduce_motion,
            )
            self.query_one(f"#glyph-{idx}", Static).update(f"[{color}]{glyph}[/]")
            task = s.agent_tasks[idx] if idx < len(s.agent_tasks) else "Idle"
            led_col = (
                "#ef4444"
                if (idx == 2 and s.drawdown_pct >= 80)
                else ("#f59e0b" if (idx == 2 and s.drawdown_pct >= 50) else "#22c55e")
            )
            self.query_one(f"#agent-info-{idx}", Static).update(
                f"[bold]{name}[/]   [{led_col}]●[/]\n[#9ca3af]{task[:22]}[/]"
            )

        w, h = self.size.width, self.size.height
        surface_widget = self.query_one("#ascii-surface-view", Static)
        if w < 80 or h < 30:
            surface_widget.update(self.surface_renderer.render_2d_fallback(curve))
        else:
            surface_widget.update(
                self.surface_renderer.render_3d(
                    curve,
                    self.orbit_angle,
                    self.tick,
                    drop_anim=self.drop_anim,
                    flash=self.surface_flash > 0,
                    high_contrast=self.high_contrast,
                )
            )

        locked_amt = s.open_positions * 3.00
        locked_str = f" | LOCKED ${locked_amt:.2f}" if s.open_positions > 0 else ""
        cash_val = max(0.0, s.starting_bankroll + s.session_pnl - locked_amt) if s.open_positions > 0 else max(0.0, s.starting_bankroll + s.session_pnl)

        if self.view_mode == "SHARED":
            self.query_one("#surface-axis-bar", Static).update(
                f"[#22d3ee bold]SHARED PORTFOLIO (BANKROLL ${s.starting_bankroll:.2f})[/]   "
                f"[#22c55e bold]EQUITY[/] ${s.total_equity:,.2f}   "
                f"[#7d8594]RESERVE[/] $30.00 (IMMUTABLE)   "
                f"[#7d8594]CASH[/] ${cash_val:.2f}{locked_str}   "
                f"[#7d8594]MAX OPEN[/] 1   "
                f"[#22c55e]PNL: ${s.session_pnl:+.2f}[/]   [#7d8594](Press V for Tournament)[/]"
            )
        else:
            strat_summary = " | ".join([f"{st['strategy_id']}: {st['roi_pct']:+.1f}%" for st in s.tournament_strategies_view])
            self.query_one("#surface-axis-bar", Static).update(
                f"[#f59e0b bold]TOURNAMENT VIEW [COUNTERFACTUAL — DO NOT SUM][/]   "
                f"{strat_summary}   [#7d8594](Press V for Shared View)[/]"
            )

        kelly_ratio = min(1.0, s.kelly_fraction / max(s.kelly_max, 0.01))
        kelly_bar = "█" * int(kelly_ratio * 24) + "░" * (24 - int(kelly_ratio * 24))
        self.query_one("#card-kelly", Static).update(
            f"[#9ca3af]KELLY FRACTION[/]  [#22d3ee]{kelly_ratio*100:.1f}% CAP[/]\n"
            f"[bold]{s.kelly_fraction:.3f}[/]        [#7d8594]MAX {s.kelly_max:.3f}[/]\n"
            f"[#22d3ee]{kelly_bar}[/]"
        )

        dd = s.drawdown_pct
        dd_cls = "alert" if dd >= 80 else ("warn" if dd >= 50 else "")
        dd_col = "#ef4444" if dd >= 80 else ("#f59e0b" if dd >= 50 else "#22c55e")
        dd_tag = "ALERT >=80%" if dd >= 80 else ("WARN >=50%" if dd >= 50 else "NOMINAL")
        dd_bar = "█" * int(min(1.0, dd / 100.0) * 24) + "░" * (24 - int(min(1.0, dd / 100.0) * 24))
        dd_card = self.query_one("#card-drawdown", Static)
        risk_rail = self.query_one("#risk-rail", Vertical)
        header = self.query_one("#top-header", Horizontal)
        dd_card.set_classes(f"risk-card {dd_cls}".strip())
        risk_rail.set_classes(dd_cls)
        header.set_classes("risk-alert" if dd >= 80 else "")
        dd_card.update(
            f"[#9ca3af]DRAWDOWN[/]        [{dd_col}]{dd_tag}[/]\n"
            f"[bold]{dd:.1f}%[/]         [#7d8594]-${s.max_drawdown_usd:,.0f} / -${s.daily_loss_limit:,.0f}[/]\n"
            f"[{dd_col}]{dd_bar}[/]"
        )

        blocks = ("[#22c55e]■ [/]" * min(s.wins, 8)) + ("[#ef4444]■ [/]" * min(s.losses, 4))
        self.query_one("#card-streak", Static).update(
            f"[#9ca3af]STREAK[/]          [#22c55e]{s.wins}W / {s.losses}L[/]\n{blocks or '[#7d8594]NO TRADES YET[/]'}"
        )

        rem_pct = (s.daily_loss_remaining / max(s.daily_loss_limit, 1.0)) * 100.0
        rem_bar = "█" * int(min(1.0, rem_pct / 100.0) * 24) + "░" * (24 - int(min(1.0, rem_pct / 100.0) * 24))
        self.query_one("#card-budget", Static).update(
            f"[#9ca3af]DAILY BUDGET[/]    [#22c55e]{rem_pct:.1f}% LEFT[/]\n"
            f"[bold]${s.daily_loss_remaining:,.2f}[/]    [#7d8594]LIM ${s.daily_loss_limit:,.0f}[/]\n"
            f"[#22c55e]{rem_bar}[/]"
        )

    def _render_tape(self) -> None:
        lv = self.query_one("#trade-tape-list", ListView)
        lv.clear()
        for tr in self.snapshot.trades[:14]:
            m_upper = tr.market.upper()
            s_upper = tr.side.upper()
            if tr.trade_type == "scanner":
                col = "#f59e0b"
            elif tr.trade_type == "loss" or tr.pnl < -1e-6 or "BELOW" in s_upper or "LOSS" in m_upper:
                col = "#ef4444"
            elif tr.trade_type == "win" or tr.pnl > 1e-6 or "ABOVE" in s_upper or "WIN" in m_upper:
                col = "#22c55e"
            elif tr.trade_type == "open":
                col = "#22d3ee"
            else:
                col = "#9ca3af"
            if tr.pnl > 1e-6:
                sign = "+"
            elif tr.pnl < -1e-6:
                sign = "-"
            else:
                sign = ""
            line = f"[#7d8594]{tr.time_str}[/]  [{col}]{tr.market[:26]:<26}[/]  [{col}]{tr.side:<22}[/]  [{col} bold]{sign}${abs(tr.pnl):.2f}[/]"
            lv.append(TradeListItem(line, tr))

    def on_resize(self) -> None:
        w, h = self.size.width, self.size.height
        self.query_one("#risk-rail", Vertical).set_class(w < 100, "hidden-rail")
        self.query_one("#bottom-deck", Horizontal).set_class(h < 40, "compact")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "mode-badge":
            self._request_mode_switch("LIVE" if self.snapshot.mode == "PAPER" else "PAPER")
        elif bid == "ws-status":
            self._toggle_ws()
        elif bid == "btn-pulse":
            self.run_worker(self._trigger_handoff_pulse())
        elif bid == "btn-drop-trade":
            self._simulate_trade_drop()
        elif bid == "btn-replay":
            self.action_toggle_replay()
        elif bid == "btn-risk-sim":
            self._cycle_risk_sim()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, TradeListItem):
            self.push_screen(TradeDetailModal(event.item.trade))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "cmd-input":
            return
        cmd = event.value.strip()
        event.input.value = ""
        if not cmd:
            return
        self.cmd_history.insert(0, cmd)
        self.history_idx = -1
        out = self.query_one("#cmd-output", Static)

        if cmd.startswith("/mode live"):
            self._request_mode_switch("LIVE")
            out.update("Mode switch requested: LIVE (requires confirmation).")
        elif cmd.startswith("/mode paper"):
            self._set_mode("PAPER")
            out.update("Mode switched to PAPER (simulated).")
        elif cmd.startswith("/risk"):
            s = self.snapshot
            out.update(f"Risk: Kelly {s.kelly_fraction:.3f} | DD {s.drawdown_pct:.1f}% | Budget ${s.daily_loss_remaining:,.2f}")
        elif cmd.startswith("/agent"):
            parts = cmd.split()
            if len(parts) > 1 and parts[1].isdigit():
                self.action_focus_agent(max(0, min(4, int(parts[1]) - 1)))
                out.update(f"Focused agent #{parts[1]}.")
            else:
                out.update("Usage: /agent <1-5>")
        elif cmd.startswith("/replay"):
            self.action_toggle_replay()
            out.update(f"Replay mode {'started' if self.replay_mode else 'paused'}.")
        elif cmd.startswith("/theme"):
            self.action_toggle_contrast()
            out.update(f"Theme: {'high_contrast' if self.high_contrast else 'default'}.")
        elif cmd.startswith("/engine"):
            parts = cmd.split()
            if len(parts) > 1:
                sub = parts[1].lower()
                if sub == "start":
                    self._start_engine_subprocess()
                    out.update("Shadow engine start requested.")
                elif sub == "stop":
                    self._stop_engine_subprocess()
                    out.update("Shadow engine stopped.")
                elif sub == "status":
                    state = "RUNNING" if self.engine_running else "STOPPED"
                    err = f" — {self.engine_error}" if self.engine_error else ""
                    out.update(f"Engine: {state}{err}")
                else:
                    out.update("Usage: /engine start|stop|status")
            else:
                out.update("Usage: /engine start|stop|status")
        elif cmd.startswith("/arena"):
            report = self._run_arena_benchmark()
            out.update(report)
        elif cmd.startswith("/buy") or cmd.startswith("/sell"):
            if self.snapshot.mode == "LIVE":
                self.push_screen(
                    ConfirmActionModal(f"Execute LIVE order: {cmd}\nNote: readiness_gate.py remains fail-closed."),
                    callback=lambda ok: out.update(
                        "Order blocked by readiness_gate (fail-closed)." if ok else "Order cancelled."
                    ),
                )
            else:
                self._simulate_trade_drop(custom_market=cmd)
                out.update(f"Shadow order simulated: {cmd}")
        elif cmd.startswith("/help"):
            out.update("Commands: /buy <mkt> <sz> · /sell · /risk · /agent <1-5> · /mode paper|live · /replay · /theme · /engine · /arena")
        else:
            out.update(f"Unknown command: {cmd} (try /help)")

    def on_key(self, event: Key) -> None:
        inp = self.query_one("#cmd-input", Input)
        if self.focused is not inp:
            return
        if event.key == "escape":
            self.set_focus(None)
            event.prevent_default()
        elif event.key == "tab":
            event.prevent_default()
            val = inp.value.strip()
            matches = [c for c in SLASH_COMMANDS if c.startswith(val)]
            if matches:
                inp.value = matches[0] + " "
                inp.cursor_position = len(inp.value)
        elif event.key == "up" and self.history_idx + 1 < len(self.cmd_history):
            event.prevent_default()
            self.history_idx += 1
            inp.value = self.cmd_history[self.history_idx]
            inp.cursor_position = len(inp.value)
        elif event.key == "down":
            event.prevent_default()
            if self.history_idx > 0:
                self.history_idx -= 1
                inp.value = self.cmd_history[self.history_idx]
                inp.cursor_position = len(inp.value)
            else:
                self.history_idx = -1
                inp.value = ""

    def _request_mode_switch(self, target: str) -> None:
        if target == "LIVE":
            self.push_screen(
                ConfirmActionModal("Switch to LIVE mode? Real orders remain gated by readiness_gate.py."),
                callback=lambda ok: self._set_mode("LIVE") if ok else None,
            )
        else:
            self._set_mode("PAPER")

    def _set_mode(self, mode: str) -> None:
        self.snapshot.mode = mode
        badge = self.query_one("#mode-badge", Button)
        shell = self.query_one("#terminal-shell", Vertical)
        badge.label = mode
        if mode == "LIVE":
            badge.add_class("live")
            shell.add_class("mode-live")
        else:
            badge.remove_class("live")
            shell.remove_class("mode-live")

    def _toggle_ws(self) -> None:
        self.snapshot.ws_connected = not self.snapshot.ws_connected
        ws_btn = self.query_one("#ws-status", Button)
        ws_btn.label = (
            f"● WS: LIVE · {self.snapshot.ws_latency_ms}ms"
            if self.snapshot.ws_connected
            else "○ WS: DISCONNECTED"
        )
        if not self.reduce_motion:
            banner = self.query_one("#scanline-banner", Static)
            banner.update(
                "══════════════ WS RECONNECTED · STREAM SYNCED ══════════════"
                if self.snapshot.ws_connected
                else "══════════════ WS CONNECTION LOST · SCANLINE ══════════════"
            )
            banner.add_class("active")
            self.scanline_ticks = 12

    async def _trigger_handoff_pulse(self) -> None:
        for idx in range(4):
            rail = self.query_one(f"#rail-{idx}", Static)
            rail.add_class("pulse")
            self.action_focus_agent(idx + 1)
            await asyncio.sleep(0.14 if not self.reduce_motion else 0.0)
            rail.remove_class("pulse")

    def _simulate_trade_drop(self, custom_market: str | None = None) -> None:
        delta = round(random.uniform(-35.0, 185.0), 2)
        self.snapshot.session_pnl += delta
        self.snapshot.pnl_curve.append(self.snapshot.session_pnl)
        self.snapshot.trades.insert(
            0,
            TradeItem(
                trade_id=str(4093 + len(self.snapshot.trades)),
                time_str=datetime.now(tz=timezone.utc).strftime("%H:%M:%S"),
                market=custom_market or ("US-ELECTION-MARGIN" if delta >= 0 else "SOL-250-WEEKLY"),
                side="YES @ 0.58" if delta >= 0 else "NO @ 0.34",
                size="350 USDC",
                pnl=delta,
                trade_type="win" if delta >= 0 else "loss",
                trail="LEAD -> RESEARCH -> RISK (OK) -> TRADER (Executed)",
            ),
        )
        if not self.reduce_motion:
            self.drop_anim = 1.0
            self.surface_flash = 10
        self._render_tape()

    def _cycle_risk_sim(self) -> None:
        dd = self.snapshot.drawdown_pct
        self.snapshot.drawdown_pct = 58.0 if dd < 50 else (84.0 if dd < 80 else 32.0)

    # ---------------------------------------------------------------------------
    # $20 Strategy Arena benchmark (/arena command)
    # ---------------------------------------------------------------------------

    _ARENA_REGIMES = ["range_bound", "news_spike", "toxic_dump", "mean_revert", "negrisk_bundle"]
    _ARENA_REGIME_WEIGHTS = {"range_bound": 3, "news_spike": 2, "toxic_dump": 2,
                             "mean_revert": 2, "negrisk_bundle": 1}
    _ARENA_STRATEGY_EDGE = {
        "arbitrage":      {"range_bound": 0.00, "news_spike": 0.00, "toxic_dump": 0.00,
                           "mean_revert": 0.00, "negrisk_bundle": 0.05},
        "momentum":       {"range_bound": 0.00, "news_spike": 0.06, "toxic_dump": -0.04,
                           "mean_revert": -0.05, "negrisk_bundle": 0.00},
        "mean_reversion": {"range_bound": 0.04, "news_spike": -0.06, "toxic_dump": 0.03,
                           "mean_revert": 0.08, "negrisk_bundle": 0.00},
        "order_flow":     {"range_bound": 0.03, "news_spike": 0.02, "toxic_dump": -0.02,
                           "mean_revert": 0.01, "negrisk_bundle": 0.00},
    }

    def _regime_mid_price(self, regime: str, rng: random.Random, cycle: int,
                          prev_price: float) -> float:
        spread = rng.uniform(0.03, 0.08)
        if regime == "range_bound":
            mid = 0.35 + 0.15 * math.sin(cycle * 0.4) + rng.uniform(-0.03, 0.03)
        elif regime == "news_spike":
            mid = 0.45 + rng.uniform(-0.04, 0.04) if cycle >= 12 else 0.25 + cycle * 0.02
        elif regime == "toxic_dump":
            mid = 0.45 - cycle * 0.006 + rng.uniform(-0.02, 0.02)
        elif regime == "mean_revert":
            mid = 0.35 - 0.15 * math.exp(-cycle / 9.0) + rng.uniform(-0.02, 0.02)
        else:  # negrisk_bundle
            mid = 0.35
        return max(0.15, min(0.50, mid))

    def _run_arena_benchmark(self) -> str:
        """Head-to-head $20.00 simulation comparing the four strategies.

        Runs each strategy across synthetic market regimes and reports
        Win Rate, ROI %, Profit Factor, and Max Drawdown per strategy.
        """
        bankroll = 20.0
        strategies = ["arbitrage", "momentum", "order_flow", "mean_reversion"]
        runs_per_strategy = 3
        cycles_per_run = 12

        results: list[dict] = []
        for strat in strategies:
            edge_map = self._ARENA_STRATEGY_EDGE[strat]
            run_metrics: list[dict] = []

            for run in range(runs_per_strategy):
                seed = int(hashlib.sha256(
                    f"{strat}|{run}|arena-v3".encode()).hexdigest()[:8], 16)
                rng = random.Random(seed)

                balance = bankroll
                equity_curve = [bankroll]
                peak_equity = bankroll
                max_dd = 0.0
                closed_trades: list[tuple[str, float]] = []  # (status, realized_pnl)

                regime_seq = rng.choices(
                    list(self._ARENA_REGIME_WEIGHTS.keys()),
                    weights=list(self._ARENA_REGIME_WEIGHTS.values()),
                    k=cycles_per_run,
                )

                price = 0.35
                for cycle in range(cycles_per_run):
                    regime = regime_seq[cycle]
                    edge = edge_map[regime]
                    mid = self._regime_mid_price(regime, rng, cycle, price)
                    price = mid
                    volume = rng.uniform(50000.0, 150000.0)
                    liquidity = rng.uniform(5000.0, 25000.0)

                    model_prob = max(0.05, min(0.95, mid + edge))
                    # Only trade when there's a meaningful edge.
                    if abs(edge) > 0.01 and balance >= 2.25:
                        entry = mid
                        shares = max(5.0, round(2.50 / entry, 2))
                        entry_cost = entry * shares
                        if entry_cost > balance:
                            continue
                        if edge > 0.01:
                            exit_px = min(entry + 0.02, 0.99)
                            won = True
                        else:
                            exit_px = max(entry - 0.02, 0.01)
                            won = False
                        friction = exit_px * shares * 0.0025
                        gross_pnl = (exit_px - entry) * shares
                        realized_pnl = gross_pnl - friction
                        balance += realized_pnl
                        closed_trades.append(("WIN" if won else "LOSS", realized_pnl))

                    equity_curve.append(balance)
                    peak_equity = max(peak_equity, balance)
                    if peak_equity > 0:
                        max_dd = max(max_dd, (peak_equity - balance) / peak_equity * 100.0)

                total_pnl = balance - bankroll
                roi = total_pnl / bankroll * 100.0
                wins = sum(1 for _, p in closed_trades if p > 0)
                losses = sum(1 for _, p in closed_trades if p < 0)
                total = len(closed_trades)
                win_rate = (wins / total * 100.0) if total else 0.0
                gross_wins = sum(p for _, p in closed_trades if p > 0)
                gross_losses = abs(sum(p for _, p in closed_trades if p < 0))
                profit_factor = (gross_wins / gross_losses) if gross_losses > 0 else \
                    (float("inf") if gross_wins > 0 else 0.0)

                run_metrics.append({
                    "run": run,
                    "final_equity": round(balance, 4),
                    "roi": round(roi, 4),
                    "win_rate": round(win_rate, 4),
                    "max_dd": round(max_dd, 4),
                    "profit_factor": round(profit_factor, 4),
                    "trades": total,
                    "wins": wins,
                    "losses": losses,
                })

            agg = {
                "strategy": strat,
                "runs": len(run_metrics),
                "avg_roi": round(sum(r["roi"] for r in run_metrics) / len(run_metrics), 2),
                "avg_win_rate": round(sum(r["win_rate"] for r in run_metrics) / len(run_metrics), 2),
                "avg_max_dd": round(sum(r["max_dd"] for r in run_metrics) / len(run_metrics), 2),
                "avg_profit_factor": round(
                    sum(r["profit_factor"] if r["profit_factor"] != float("inf") else 5.0
                        for r in run_metrics) / len(run_metrics), 2),
                "total_trades": sum(r["trades"] for r in run_metrics),
                "total_wins": sum(r["wins"] for r in run_metrics),
                "total_losses": sum(r["losses"] for r in run_metrics),
            }
            results.append(agg)

        # Rank by avg ROI desc, then win rate desc.
        ranked = sorted(results, key=lambda r: (-r["avg_roi"], -r["avg_win_rate"]))

        lines = [
            "[#22d3ee bold]$20.00 STRATEGY ARENA BENCHMARK[/]  "
            f"({runs_per_strategy} runs x {cycles_per_run} cycles per strategy)",
            "-" * 52,
            f"{'Strategy':<16} {'ROI%':>7} {'Win%':>7} {'PF':>6} {'MaxDD%':>8} {'Trades':>7}",
            "-" * 52,
        ]
        for r in ranked:
            pf = r["avg_profit_factor"]
            pf_str = "∞" if pf >= 999 else f"{pf:.2f}"
            lines.append(
                f"{r['strategy']:<16} {r['avg_roi']:>+7.2f} {r['avg_win_rate']:>6.2f}% "
                f"{pf_str:>6} {r['avg_max_dd']:>7.2f}% {r['total_trades']:>7}"
            )
        lines.append("-" * 52)
        top = ranked[0]
        lines.append(
            f"[#22c55e]Top strategy:[/] {top['strategy']}  "
            f"ROI={top['avg_roi']:+.2f}%  WinRate={top['avg_win_rate']:.2f}%  "
            f"PF={top['avg_profit_factor']:.2f}"
        )

        # BanditBrain top arms (right rail context).
        try:
            brain = BanditBrain()
            top_arms = brain.get_top_arms(3)
        except Exception:
            top_arms = []
        if top_arms:
            lines.append("")
            lines.append("[#22d3ee bold]BANDITBRAIN TOP ARMS[/]")
            for name, score in top_arms:
                lines.append(f"  {name}: {score:.2f}")

        return "\n".join(lines)

    def action_focus_command(self) -> None:
        self.query_one("#cmd-input", Input).focus()

    def action_focus_agent(self, idx: int) -> None:
        self.active_agent = idx
        for i in range(5):
            card = self.query_one(f"#agent-card-{i}", Horizontal)
            card.set_class(i == idx, "active")

    def action_toggle_contrast(self) -> None:
        self.high_contrast = not self.high_contrast
        self.screen.set_class(self.high_contrast, "high-contrast")

    def action_toggle_motion(self) -> None:
        self.reduce_motion = not self.reduce_motion

    def action_toggle_engine(self) -> None:
        """P hotkey: pause/resume the background shadow paper engine."""
        if self.engine_running and self.engine_proc is not None and self.engine_proc.poll() is None:
            self._stop_engine_subprocess()
            out = self.query_one("#cmd-output", Static)
            out.update("Shadow engine paused (stopped). Press P or /engine start to resume.")
        else:
            self._start_engine_subprocess()
            out = self.query_one("#cmd-output", Static)
            out.update("Shadow engine resumed (started).")

    def action_toggle_replay(self) -> None:
        if not self.replay_mode:
            self.replay_mode = True
            self.replay_playing = True
            if self.snapshot.pnl_curve and self.replay_cursor == 0:
                self.replay_cursor = 1
        else:
            self.replay_playing = not self.replay_playing
        self.query_one("#replay-pill", Static).set_class(self.replay_mode, "visible")
        self.query_one("#btn-replay", Button).label = "⏸ PLAYING" if self.replay_playing else "▶ REPLAY"

    def action_scrub_replay(self, step: int) -> None:
        if self.replay_mode and self.snapshot.pnl_curve:
            self.replay_cursor = max(1, min(len(self.snapshot.pnl_curve), self.replay_cursor + step))

    def action_toggle_view(self) -> None:
        """V hotkey: toggle between Shared Portfolio View and Strategy Tournament View."""
        self.view_mode = "TOURNAMENT" if self.view_mode == "SHARED" else "SHARED"
        out = self.query_one("#cmd-output", Static)
        out.update(f"Switched view mode to: {self.view_mode}")

    def action_quit_clean(self) -> None:
        self._stop_engine_subprocess()
        self.exit()


def main() -> None:
    parser = argparse.ArgumentParser(description="Polymarket Command Center TUI")
    parser.add_argument("--demo", action="store_true", help="Launch with HTML reference demo data (no engine)")
    parser.add_argument("--no-engine", action="store_true", help="UI only; do not spawn the shadow engine")
    parser.add_argument("--engine", action="store_true", help="Spawn run_shadow_live.py in background (default)")
    parser.add_argument("--no-anim", action="store_true", help="Disable 3D/motion animations")
    parser.add_argument("--replay", type=str, default=None, help="Replay SQLite/JSONL session ID")
    parser.add_argument("--bankroll", "--starting-bankroll", dest="bankroll", type=float, default=20.0, help="Starting virtual bankroll ($)")
    parser.add_argument("--interval", type=float, default=5.0, help="Seconds between shadow cycles")
    parser.add_argument("--market-limit", type=int, default=150, help="Markets fetched per shadow cycle")
    args = parser.parse_args()

    # --engine is enabled by default unless --demo or --no-engine is passed.
    spawn_engine = args.engine or (not args.demo and not args.no_engine)

    app = PolymarketCommandCenter(
        demo=args.demo,
        no_anim=args.no_anim,
        replay_session=args.replay,
        spawn_engine=spawn_engine,
        bankroll=args.bankroll,
        interval=args.interval,
        market_limit=args.market_limit,
    )
    try:
        app.run()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        app._stop_engine_subprocess()


if __name__ == "__main__":
    main()

"""Step-driven drill controller.

The controller owns the simulated clock, the plan and the operator actions.
It never mutates simulated hosts directly: every breaker close, probe, settle
and test request is a real HTTP call to the separate PDU simulator service.
That keeps the "配电端拒绝超限合闸" boundary honest -- the drill cannot cheat
by lowering its own load model.

Clock model: drill seconds 0, 1, 2, ...  A host scheduled for second T is
switched on when the clock *reaches* T (immediately for T=0).  The clock moves
only through explicit ``tick`` calls, so a run is fully reproducible.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import requests

from . import engine
from .engine import FAILED, PENDING, PROBING, READY, SERVING, STARTING, HostSpec, Placed
from .persistence import STATE_VERSION, StateStore

# Interruption points for the "前进 5 秒" crash demo.
INTERRUPT_NONE = "none"
INTERRUPT_BEFORE_CLOSE = "before_close"  # exit before the next breaker request
INTERRUPT_AFTER_CLOSE = "after_close"    # exit after the PDU accepted, before local booking
INTERRUPT_MODES = (INTERRUPT_NONE, INTERRUPT_BEFORE_CLOSE, INTERRUPT_AFTER_CLOSE)

# Round reconciliation status.
ROUND_LIVE = "live"        # simulator still serves the same round
ROUND_DETACHED = "detached"  # PDU was reset/restarted: old round is view-only
ROUND_UNKNOWN = "unknown"  # simulator unreachable at controller boot


class InterruptExit(Exception):
    """Test seam: raised instead of hard-exiting when ``exit_on_crash=False``."""


class SimulatorClient:
    """Real HTTP client for the PDU simulator service."""

    def __init__(self, base_url: str, timeout: float = 2.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        url = f"{self.base_url}{path}"
        try:
            resp = requests.request(method, url, json=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            raise SimulatorError(f"{method} {path}: {exc}") from exc
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code >= 400:
            # Business rejections (cap breach, not ready, ...) come back as
            # JSON with ok=false and must be surfaced to the operator, not
            # treated as a transport failure.
            if isinstance(body, dict):
                return {"ok": False, "status": resp.status_code,
                        "reason": body.get("reason") or resp.text, **body}
            raise SimulatorError(f"{method} {path}: HTTP {resp.status_code}: {resp.text}")
        if body is None:
            raise SimulatorError(f"{method} {path}: invalid JSON")
        body.setdefault("status", resp.status_code)
        return body

    def reset(self, cap_w: Optional[float] = None,
              hosts: Optional[List[dict]] = None) -> dict:
        return self._request("POST", "/api/reset", {"cap_w": cap_w, "hosts": hosts})

    def close_breaker(self, name: str, start_w: float, steady_w: float,
                      start_s: int, t: int) -> dict:
        return self._request(
            "POST", "/api/breaker/close",
            {"host": name, "start_w": start_w, "steady_w": steady_w,
             "start_s": start_s, "t": t},
        )

    def extend_start(self, name: str, extra_s: int, t: int) -> dict:
        return self._request(
            "POST", f"/api/hosts/{name}/delay", {"extra_s": extra_s, "t": t}
        )

    def probe(self, name: str, t: int) -> dict:
        return self._request("GET", f"/api/hosts/{name}/probe?t={int(t)}")

    def settle(self, name: str, t: int) -> dict:
        return self._request("POST", f"/api/hosts/{name}/settle", {"t": t})

    def serve(self, name: str, t: int, op: str = "health") -> dict:
        return self._request("POST", f"/api/hosts/{name}/request", {"op": op, "t": t})

    def state(self) -> dict:
        return self._request("GET", "/api/state")


class SimulatorError(RuntimeError):
    pass


@dataclass
class HostRuntime:
    spec: HostSpec
    phase: str = PENDING
    delay_s: int = 0
    on_at: Optional[int] = None          # absolute drill second breaker closed
    planned_on_at: Optional[int] = None  # absolute, for pending hosts
    ready_at: Optional[int] = None       # absolute, predicted or actual
    ready_actual: Optional[int] = None   # set when probe passes
    probe_tries: int = 0
    serving: bool = False
    accepted: int = 0
    note: str = ""

    @property
    def effective_start_s(self) -> int:
        return self.spec.start_s + self.delay_s

    def to_dict(self) -> dict:
        return {
            "name": self.spec.name,
            "start_w": self.spec.start_w,
            "start_s": self.spec.start_s,
            "steady_w": self.spec.steady_w,
            "delay_s": self.delay_s,
            "effective_start_s": self.effective_start_s,
            "phase": self.phase,
            "planned_on_at": self.planned_on_at,
            "on_at": self.on_at,
            "ready_at": self.ready_at,
            "ready_actual": self.ready_actual,
            "probe_passed": self.ready_actual is not None,
            "serving": self.serving,
            "accepted": self.accepted,
            "note": self.note,
            "probe_tries": self.probe_tries,
        }

    def to_state(self) -> dict:
        """Persistence form (spec fields + every mutable field)."""
        return {
            "spec": {
                "name": self.spec.name,
                "start_w": self.spec.start_w,
                "start_s": self.spec.start_s,
                "steady_w": self.spec.steady_w,
            },
            "phase": self.phase,
            "delay_s": self.delay_s,
            "on_at": self.on_at,
            "planned_on_at": self.planned_on_at,
            "ready_at": self.ready_at,
            "ready_actual": self.ready_actual,
            "probe_tries": self.probe_tries,
            "serving": self.serving,
            "accepted": self.accepted,
            "note": self.note,
        }

    @classmethod
    def from_state(cls, d: dict) -> "HostRuntime":
        spec = HostSpec(
            name=d["spec"]["name"],
            start_w=float(d["spec"]["start_w"]),
            start_s=int(d["spec"]["start_s"]),
            steady_w=float(d["spec"]["steady_w"]),
        )
        h = cls(spec=spec)
        h.phase = d["phase"]
        h.delay_s = int(d.get("delay_s", 0))
        h.on_at = d.get("on_at")
        h.planned_on_at = d.get("planned_on_at")
        h.ready_at = d.get("ready_at")
        h.ready_actual = d.get("ready_actual")
        h.probe_tries = int(d.get("probe_tries", 0))
        h.serving = bool(d.get("serving", False))
        h.accepted = int(d.get("accepted", 0))
        h.note = d.get("note", "")
        return h


class Drill:
    def __init__(self, sim: SimulatorClient, store: Optional[StateStore] = None,
                 exit_on_crash: bool = True) -> None:
        self.sim = sim
        self.store = store
        # When False, an interruption demo raises InterruptExit instead of
        # killing the process (used by the test-suite to simulate a restart).
        self.exit_on_crash = exit_on_crash
        self.lock = threading.RLock()
        self.cap_w: Optional[float] = None
        self.deadline: Optional[int] = None
        self.now = 0
        self.closed = False        # 合闸 performed
        self.stopped = False       # latest re-plan failed -> no new closes
        self.hosts: Dict[str, HostRuntime] = {}
        self.plan: Optional[engine.PlanResult] = None
        self.plan_now = 0
        self.events: List[dict] = []
        self.requests: List[dict] = []
        self.history: List[dict] = []
        self.peak_w = 0.0
        self.peak_at = 0
        self.sim_error: Optional[str] = None
        self.sim_state: Optional[dict] = None
        # Identity of the PDU-side round this drill is bound to, and whether
        # that round is still drivable.
        self.sim_round_id: Optional[str] = None
        self.round_status: str = ROUND_LIVE
        # A multi-second tick interrupted by a crash.  Once set, reloading the
        # page shows the interrupted round and a "继续到目标秒" control.
        self.pending_tick: Optional[dict] = None
        self._last_reconcile_ts = 0.0
        self._log("系统", "演练控制器已启动，等待配置")
        self._restore_if_persisted()

    # ------------------------------------------------------------- hard exit
    def _crash_exit(self, where: str, code: int = 77) -> None:
        """Simulate the duty-desk process being killed.

        Production behaviour is an immediate process termination (gunicorn /
        the container restarts the worker).  Tests flip ``exit_on_crash`` so
        the same code path raises instead of killing the pytest process.
        """
        if not self.exit_on_crash:
            raise InterruptExit(where)
        # os._exit skips buffers/finally blocks on purpose: the whole point of
        # the second interruption point is "PDU already closed, local not yet
        # booked", so nothing in this process may run afterwards.
        os._exit(code)

    # ------------------------------------------------------------- guard
    def _require_live_round(self) -> None:
        if self.round_status == ROUND_DETACHED:
            raise ValueError(
                "配电端已重置或重启，旧轮次只供查看，不能再拨钟；请应用配置开新一轮"
            )
        if self.round_status == ROUND_UNKNOWN:
            raise ValueError("配电端暂不可用，无法核对轮次，操作已暂停")

    @property
    def view_only(self) -> bool:
        return self.round_status != ROUND_LIVE

    # ------------------------------------------------------------------ util
    def _log(self, kind: str, text: str) -> None:
        self.events.append({"t": self.now, "kind": kind, "text": text})
        del self.events[:-500]

    def _sim_fail(self, exc: Exception) -> str:
        self.sim_error = f"{type(exc).__name__}: {exc}"
        self._log("错误", f"配电模拟服务不可用：{self.sim_error}")
        return self.sim_error

    def _window(self) -> int:
        assert self.deadline is not None
        return max(0, self.deadline - self.now)

    def _pending(self) -> List[HostRuntime]:
        return [h for h in self.hosts.values() if h.on_at is None]

    def _live(self) -> List[HostRuntime]:
        return [h for h in self.hosts.values() if h.on_at is not None]

    def _draw(self, h: HostRuntime) -> float:
        if h.on_at is None:
            return 0.0
        if h.phase in (STARTING, PROBING):
            return h.spec.start_w
        if h.phase in (READY, SERVING):
            return h.spec.steady_w
        return 0.0

    def current_load(self) -> float:
        return sum(self._draw(h) for h in self.hosts.values())

    # ----------------------------------------------------------- configure
    def configure(self, hosts: List[HostSpec], cap_w: float, deadline: int) -> dict:
        with self.lock:
            if cap_w <= 0:
                raise ValueError("机柜功率上限必须为正数")
            if deadline <= 0:
                raise ValueError("复电时限必须为正整数秒")
            if not (2 <= len(hosts) <= 6):
                raise ValueError("主机数量必须为 2～6 台")
            cleaned: List[HostSpec] = []
            warnings: List[str] = []
            for h in hosts:
                name = h.name.strip()
                if not name:
                    raise ValueError("主机名称不能为空")
                if h.start_w <= 0 or h.steady_w <= 0:
                    raise ValueError(f"主机 {name} 的瓦数必须为正数")
                if h.start_s <= 0:
                    raise ValueError(f"主机 {name} 的启动秒数必须为正整数")
                if h.steady_w > cap_w:
                    raise ValueError(f"主机 {name} 稳态瓦数超过机柜上限")
                if h.start_w > cap_w:
                    # Not fatal at configure time -- the start plan will refuse
                    # it -- but it can never be switched on safely.
                    warnings.append(f"{name} 启动瓦数超过机柜上限，排程将无解")
                cleaned.append(HostSpec(name, h.start_w, h.start_s, h.steady_w))
            hosts = cleaned
            if len({h.name for h in hosts}) != len(hosts):
                raise ValueError("主机名称不能重复")

            self.cap_w = float(cap_w)
            self.deadline = int(deadline)
            self.now = 0
            self.closed = False
            self.stopped = False
            self.plan = None
            self.plan_now = 0
            self.hosts = {h.name: HostRuntime(spec=h) for h in hosts}
            self.events.clear()
            self.requests.clear()
            self.history.clear()
            self.peak_w = 0.0
            self.peak_at = 0
            self.sim_error = None
            self._log(
                "配置",
                f"{len(hosts)} 台主机，上限 {cap_w:.0f}W，复电时限 {deadline}s",
            )
            for w in warnings:
                self._log("提示", w)
            # Sync the independent simulator; its cap is the authoritative one.
            try:
                reset_body = self.sim.reset(
                    cap_w=self.cap_w,
                    hosts=[
                        {"name": h.spec.name, "start_w": h.spec.start_w,
                         "start_s": h.spec.start_s, "steady_w": h.spec.steady_w}
                        for h in self.hosts.values()
                    ],
                )
                self.sim_state = reset_body.get("state") or self.sim.state()
                self.sim_round_id = (self.sim_state or {}).get("round_id")
                self.round_status = ROUND_LIVE
                self.pending_tick = None
                self.sim_error = None
                self._log("配电", "配电模拟服务已同步配置")
            except Exception as exc:
                self._sim_fail(exc)
                # Could not bind to a PDU round: stay view-only until the
                # next successful contact reconciles the round id.
                self.sim_round_id = None
                self.round_status = ROUND_UNKNOWN
            self._record_load()
            self._save()
            return self.snapshot()

    def reset(self) -> dict:
        with self.lock:
            self.cap_w = None
            self.deadline = None
            self.now = 0
            self.closed = False
            self.stopped = False
            self.hosts.clear()
            self.plan = None
            self.plan_now = 0
            self.events.clear()
            self.requests.clear()
            self.history.clear()
            self.peak_w = 0.0
            self.peak_at = 0
            self.sim_error = None
            self.sim_state = None
            self.pending_tick = None
            try:
                body = self.sim.reset()
                self.sim_state = body.get("state") or self.sim.state()
                self.sim_round_id = (self.sim_state or {}).get("round_id")
                self.round_status = ROUND_LIVE
            except Exception as exc:
                self._sim_fail(exc)
                self.round_status = ROUND_UNKNOWN
            self._log("系统", "演练已重置")
            self._save()
            return self.snapshot()

    # -------------------------------------------------------------- plan
    def _build_plan(self) -> engine.PlanResult:
        assert self.cap_w is not None and self.deadline is not None
        committed: Dict[str, Placed] = {}
        for h in self._live():
            if h.phase == FAILED:
                continue
            # ``on_at`` is relative to "now" (negative for a host closed
            # earlier).  The startup segment is the host's full startup window,
            # so its tail lands exactly on its remaining time: a host with 3s
            # left still blocks the cap for 3 more seconds.  Once its window
            # is over the surge segment lies entirely in the past and only the
            # steady tail remains.  A host in PROBING has not passed the probe,
            # so it keeps charging start_w for the whole planning horizon.
            duration = h.effective_start_s
            if h.phase == PROBING:
                elapsed = self.now - (h.on_at if h.on_at is not None else self.now)
                duration = elapsed + self._window() + 1
            committed[h.spec.name] = Placed(
                name=h.spec.name,
                on_at=(h.on_at if h.on_at is not None else 0) - self.now,
                duration=duration,
                start_w=h.spec.start_w,
                steady_w=h.spec.steady_w,
                reason="已合闸",
            )
        pending_specs = [
            HostSpec(h.spec.name, h.spec.start_w, h.effective_start_s, h.spec.steady_w)
            for h in self._pending()
        ]
        return engine.plan(pending_specs, self.cap_w, self._window(), committed=committed)

    def preview(self) -> dict:
        with self.lock:
            self._require_config()
            result = self._build_plan()
            return {**self.snapshot(), "plan": self._plan_view(result, self.now)}

    def start(self) -> dict:
        """合闸.  Only closes if a complete plan within the deadline exists."""
        with self.lock:
            self._require_config()
            self._require_live_round()
            if self.closed:
                raise ValueError("已经合闸")
            result = self._build_plan()
            self.plan, self.plan_now = result, self.now
            if not result.ok:
                self._log("拒绝", f"排程无解，不合闸：{result.reason}")
                self._save()
                return {**self.snapshot(), "ok": False,
                        "plan": self._plan_view(result, self.now),
                        "message": result.reason}
            self._apply_plan(result)
            self.closed = True
            self.stopped = False
            self._log(
                "合闸",
                f"全部主机可按时就绪，执行排程；预计峰值 "
                f"{result.peak_w:.0f}W（{result.peak_at}s）",
            )
            self._close_due()  # hosts scheduled for second 0
            self._sync_sim()
            self._record_load()
            self._save()
            return {**self.snapshot(), "ok": True,
                    "plan": self._plan_view(result, self.now),
                    "message": "排程可行，已合闸"}

    def _apply_plan(self, result: engine.PlanResult) -> None:
        assert result.ok
        for p in result.placements:
            h = self.hosts.get(p.name)
            if h is None or h.on_at is not None:
                continue
            h.planned_on_at = self.now + p.on_at
            h.ready_at = self.now + p.ready_at
            h.note = f"计划 {h.planned_on_at}s 合闸，{h.ready_at}s 就绪"

    def _replan(self) -> engine.PlanResult:
        result = self._build_plan()
        self.plan, self.plan_now = result, self.now
        if result.ok:
            self.stopped = False
            self._apply_plan(result)
            ready = [h.spec.name for h in self.hosts.values()
                     if h.phase in (READY, SERVING)]
            self._log(
                "重排",
                f"重排可行；新峰值预计 {result.peak_w:.0f}W"
                + (f"；已就绪 {', '.join(ready)} 继续接单" if ready else ""),
            )
        else:
            self.stopped = True
            for h in self._pending():
                h.planned_on_at = None
                h.ready_at = None
                h.note = "重排无解，暂停合闸"
            self._log("重排失败", f"停止新合闸：{result.reason}")
        return result

    # ------------------------------------------------------------- actions
    def delay(self, name: str, extra_s: int) -> dict:
        with self.lock:
            self._require_config()
            self._require_live_round()
            h = self.hosts.get(name)
            if h is None:
                raise ValueError(f"未知主机 {name}")
            if not isinstance(extra_s, int) or extra_s < 1:
                raise ValueError("延迟秒数必须为正整数")
            if h.phase not in (PENDING, STARTING):
                raise ValueError(f"{name} 处于 {h.phase}，只能延迟待上电或启动中的主机")
            if h.phase == STARTING:
                # The simulator owns the real startup window; extend it there.
                try:
                    res = self.sim.extend_start(h.spec.name, extra_s, self.now)
                except Exception as exc:
                    self._sim_fail(exc)
                    raise ValueError(f"配电模拟服务不可用，无法延迟：{exc}") from exc
                if not res.get("ok"):
                    raise ValueError(f"配电端拒绝延迟：{res.get('reason', '')}")
                h.delay_s += extra_s
                h.ready_at = (h.on_at or 0) + h.effective_start_s
                h.note = (
                    f"延迟 {h.delay_s}s：实际启动 {h.effective_start_s}s，"
                    f"{h.ready_at}s 就绪，期间仍按 {h.spec.start_w:.0f}W 计"
                )
                self._log(
                    "延迟",
                    f"{name} 启动延长 {h.delay_s}s（仍按启动瓦数 "
                    f"{h.spec.start_w:.0f}W 计），预计 {h.ready_at}s 就绪",
                )
            else:
                h.delay_s += extra_s
                h.note = f"待上电，启动时长调整为 {h.effective_start_s}s"
                self._log("延迟", f"{name} 启动时长调整为 {h.effective_start_s}s")
            self._replan()
            self._sync_sim()
            self._save()
            return self.snapshot()

    def tick(self, seconds: int = 1, interrupt: str = INTERRUPT_NONE) -> dict:
        with self.lock:
            self._require_config()
            self._require_live_round()
            if not self.closed:
                raise ValueError("尚未合闸，不能推进时钟")
            if interrupt not in INTERRUPT_MODES:
                raise ValueError(f"未知中断模式 {interrupt!r}")
            seconds = max(1, int(seconds))
            target = self.now + seconds
            # A chosen interruption point belongs to this tick only.
            if interrupt != INTERRUPT_NONE:
                self.pending_tick = {
                    "target_now": target,
                    "from_now": self.now,
                    "interrupt": interrupt,
                }
                self._save()
            return self._run_to_target(target, interrupt)

    def resume_tick(self) -> dict:
        """Continue an interrupted multi-second tick up to its original target."""
        with self.lock:
            self._require_config()
            self._require_live_round()
            if not self.pending_tick:
                raise ValueError("没有中断的推进可接续")
            target = int(self.pending_tick["target_now"])
            if target <= self.now:
                # Interrupted after the last completed second: nothing left.
                self.pending_tick = None
                self._save()
                return self.snapshot()
            return self._run_to_target(target, INTERRUPT_NONE, resume=True)

    def _run_to_target(self, target: int, interrupt: str, *, resume: bool = False) -> dict:
        # On resume, a breaker due *at the second already reached* may still be
        # outstanding (the process died right before its close request).
        if resume and not self.stopped:
            self._close_due(interrupt=INTERRUPT_NONE)
            self._record_load()
            self._save()
        while self.now < target:
            self.now += 1
            # Finish the previous second's startup windows *before* closing
            # new breakers: at the boundary second an earlier host has
            # already dropped to steady, which is exactly the model the plan
            # (and the PDU's projection) assumed.
            self._advance_phases()
            self._probe_ready_hosts()
            if not self.stopped:
                self._close_due(interrupt=interrupt)
            self._record_load()
            # Persist after every simulated second, so the seconds already
            # walked are never walked again after a restart.
            self._save()
        self._sync_sim()
        # Reaching the target means the tick (fresh or resumed) finished:
        # clear the interruption bookkeeping.  If a crash happened above,
        # this line is never reached and pending_tick stays on disk.
        self.pending_tick = None
        self._save()
        return self.snapshot()

    def _close_due(self, interrupt: str = INTERRUPT_NONE) -> None:
        for h in self._pending():
            if self.stopped:
                # A refusal (or a failed close) halts all further closes; hosts
                # already on the wire stay on and keep serving.
                break
            if h.planned_on_at is not None and self.now >= h.planned_on_at:
                # Interruption point A: die before the breaker request leaves
                # the controller, so the PDU never sees it.
                if interrupt == INTERRUPT_BEFORE_CLOSE:
                    self._log(
                        "中断",
                        f"演示中断：{h.spec.name} 的合闸请求尚未发出，值班台退出",
                    )
                    self._save()
                    self._crash_exit("before_close")
                self._close(h, interrupt=interrupt)

    def _close(self, h: HostRuntime, interrupt: str = INTERRUPT_NONE) -> None:
        assert self.cap_w is not None
        try:
            res = self.sim.close_breaker(
                h.spec.name, h.spec.start_w, h.spec.steady_w,
                h.effective_start_s, self.now,
            )
        except Exception as exc:
            self.stopped = True
            h.note = f"合闸失败：{exc}"
            self._sim_fail(exc)
            self._save()
            return
        if not res.get("ok"):
            self.stopped = True
            h.note = f"配电端拒绝：{res.get('reason', '')}"
            self._log("拒绝", f"{h.spec.name} 合闸被配电端拒绝：{res.get('reason', '')}")
            self._save()
            return
        # Interruption point B: the PDU has already accepted the breaker and
        # the host is physically on, but the controller dies before writing a
        # single byte of local bookkeeping.  On restart the close must be
        # back-filled from the PDU's state -- never re-requested.
        if interrupt == INTERRUPT_AFTER_CLOSE:
            self._log(
                "中断",
                f"演示中断：{h.spec.name} 已在配电端合闸（{self.now}s），本地尚未记账，值班台退出",
            )
            self._save()
            self._crash_exit("after_close")
        h.phase = STARTING
        h.on_at = self.now
        h.ready_at = self.now + h.effective_start_s
        h.note = f"已合闸，启动 {h.spec.start_w:.0f}W × {h.effective_start_s}s"
        self._log(
            "合闸",
            f"{h.spec.name} 合闸（{h.spec.start_w:.0f}W × {h.effective_start_s}s，"
            f"{h.ready_at}s 就绪）",
        )

    def _advance_phases(self) -> None:
        for h in self.hosts.values():
            if h.phase == STARTING and h.ready_at is not None and self.now >= h.ready_at:
                h.phase = PROBING
                h.note = "启动窗口结束，等待探活"
                self._log("探活", f"{h.spec.name} 开始探活（通过前仍按启动瓦数计）")

    def _probe_ready_hosts(self) -> None:
        for h in self.hosts.values():
            if h.phase != PROBING:
                continue
            h.probe_tries += 1
            try:
                res = self.sim.probe(h.spec.name, self.now)
            except Exception as exc:
                self._sim_fail(exc)
                return
            if not res.get("alive"):
                h.note = f"探活未通过（第 {h.probe_tries} 次），下秒重试"
                continue
            h.phase = READY
            h.ready_actual = self.now
            h.ready_at = self.now
            h.note = f"探活通过，转入稳态 {h.spec.steady_w:.0f}W"
            self._log("就绪", f"{h.spec.name} 探活通过，{self.now}s 就绪")
            try:
                self.sim.settle(h.spec.name, self.now)
            except Exception as exc:
                self._sim_fail(exc)

    def test_request(self, name: Optional[str] = None) -> dict:
        with self.lock:
            self._require_config()
            self._require_live_round()
            if name is not None and name not in self.hosts:
                raise ValueError(f"未知主机 {name}")
            targets = [self.hosts[name]] if name else list(self.hosts.values())
            results = []
            for h in targets:
                if h.ready_actual is None:
                    entry = {
                        "t": self.now, "host": h.spec.name, "sent": False,
                        "ok": False, "detail": "未探活通过，控制器未转发",
                    }
                    self.requests.append(entry)
                    results.append(entry)
                    self._log("试请求", f"{h.spec.name} 未就绪，未转发")
                    continue
                try:
                    res = self.sim.serve(h.spec.name, self.now)
                except Exception as exc:
                    self._sim_fail(exc)
                    entry = {"t": self.now, "host": h.spec.name, "sent": True,
                             "ok": False, "detail": str(exc)}
                    self.requests.append(entry)
                    results.append(entry)
                    continue
                ok = bool(res.get("ok"))
                if ok:
                    h.serving = True
                    h.accepted += 1
                    h.phase = SERVING
                entry = {
                    "t": self.now, "host": h.spec.name, "sent": True,
                    "ok": ok, "detail": res.get("detail", ""),
                    "draw_w": res.get("draw_w"),
                }
                self.requests.append(entry)
                results.append(entry)
                self._log(
                    "试请求",
                    f"{h.spec.name} HTTP {'成功' if ok else '被拒'}：{res.get('detail', '')}",
                )
            del self.requests[:-200]
            self._sync_sim()
            self._save()
            return {"results": results, **self.snapshot()}

    # ----------------------------------------------------------- snapshots
    def _require_config(self) -> None:
        if self.cap_w is None or self.deadline is None:
            raise ValueError("请先配置主机")

    def _sync_sim(self) -> None:
        try:
            state = self.sim.state()
            self.sim_state = state
            self.sim_error = None
            self._reconcile_round(state)
            self._last_reconcile_ts = time.monotonic()
        except Exception as exc:
            self._sim_fail(exc)
            if self.round_status == ROUND_LIVE:
                self.round_status = ROUND_UNKNOWN

    def _maybe_reconcile_on_read(self) -> None:
        """Poll-time reconciliation, throttled to at most once per second.

        Lets a detached round appear on the next page refresh without an
        operator action, without turning every 2s poll into a burst of calls.
        """
        if self.cap_w is None:
            return
        if time.monotonic() - self._last_reconcile_ts < 1.0:
            return
        try:
            state = self.sim.state()
            self.sim_state = state
            self.sim_error = None
            before = self.round_status
            self._reconcile_round(state)
            self._last_reconcile_ts = time.monotonic()
            if before != self.round_status:
                self._save()
        except Exception as exc:
            self._sim_fail(exc)
            if self.round_status == ROUND_LIVE:
                self.round_status = ROUND_UNKNOWN
                self._save()

    def _reconcile_round(self, state: dict) -> None:
        """Compare the PDU-side round id with the one this drill is bound to.

        Same id  -> the PDU kept our round in memory; bookkeeping may need to
                    be back-filled (done in ``_restore_if_persisted``).
        New id   -> the PDU was reset/restarted: freeze this round as
                    view-only, even if the new configuration looks identical.
        No id yet-> first contact after a fresh controller start; adopt it.
        """
        remote = state.get("round_id")
        if self.sim_round_id is None and remote is not None:
            self.sim_round_id = remote
            self.round_status = ROUND_LIVE
        elif remote is not None and remote != self.sim_round_id:
            if self.round_status != ROUND_DETACHED:
                self.round_status = ROUND_DETACHED
                self.pending_tick = None
                self._log(
                    "中断",
                    f"配电端已重置/重启（新轮次 {remote}）；旧轮次 {self.sim_round_id} "
                    "只供查看，不能再拨钟",
                )
        elif remote is not None and remote == self.sim_round_id:
            if self.round_status == ROUND_UNKNOWN:
                self.round_status = ROUND_LIVE

    def _record_load(self) -> None:
        load = self.current_load()
        if self.history and self.history[-1]["t"] == self.now:
            self.history[-1]["w"] = round(load, 1)
        else:
            self.history.append({"t": self.now, "w": round(load, 1)})
        del self.history[:-2000]
        if load > self.peak_w:
            self.peak_w = load
            self.peak_at = self.now

    def _plan_view(self, result: engine.PlanResult, origin: int) -> dict:
        d = result.to_dict()
        for p in d["placements"]:
            p["on_at"] = origin + p["on_at"]
            p["ready_at"] = origin + p["ready_at"]
        d["origin"] = origin
        return d

    def snapshot(self) -> dict:
        with self.lock:
            # The page polls this endpoint every 2s; a PDU that was reset out
            # of band (its own container restarted, or a direct /api/reset)
            # must be noticed even when the operator performs no action.
            # Throttle the extra HTTP call so polling stays cheap.
            self._maybe_reconcile_on_read()
            plan = self._plan_view(self.plan, self.plan_now) if self.plan else None
            return {
                "configured": self.cap_w is not None,
                "now": self.now,
                "cap_w": self.cap_w,
                "deadline": self.deadline,
                "remaining": (self.deadline - self.now) if self.deadline is not None else None,
                "closed": self.closed,
                "stopped": self.stopped,
                "load_w": self.current_load(),
                "peak_w": self.peak_w,
                "peak_at": self.peak_at,
                "hosts": [h.to_dict() for h in self.hosts.values()],
                "plan": plan,
                "history": list(self.history[-120:]),
                "events": list(self.events[-60:]),
                "requests": list(self.requests[-30:]),
                "sim": self.sim_state,
                "sim_error": self.sim_error,
                "sim_round_id": self.sim_round_id,
                "round_status": self.round_status,
                "view_only": self.round_status != ROUND_LIVE,
                "pending_tick": dict(self.pending_tick) if self.pending_tick else None,
            }

    # ------------------------------------------------------- persistence
    def _save(self) -> None:
        if self.store is None or self.cap_w is None:
            return
        self.store.save(self._to_state())

    def _to_state(self) -> dict:
        return {
            "version": STATE_VERSION,
            "cap_w": self.cap_w,
            "deadline": self.deadline,
            "now": self.now,
            "closed": self.closed,
            "stopped": self.stopped,
            "plan": self.plan.to_dict() if self.plan else None,
            "plan_now": self.plan_now,
            "hosts": [h.to_state() for h in self.hosts.values()],
            "events": list(self.events),
            "requests": list(self.requests),
            "history": list(self.history),
            "peak_w": self.peak_w,
            "peak_at": self.peak_at,
            "sim_round_id": self.sim_round_id,
            "round_status": self.round_status,
            "pending_tick": dict(self.pending_tick) if self.pending_tick else None,
        }

    def _restore_if_persisted(self) -> None:
        """Load the last round at controller boot and reconcile with the PDU."""
        if self.store is None:
            return
        payload = self.store.load()
        if not payload:
            return
        self.cap_w = float(payload["cap_w"])
        self.deadline = int(payload["deadline"])
        self.now = int(payload["now"])
        self.closed = bool(payload["closed"])
        self.stopped = bool(payload["stopped"])
        self.plan = engine.PlanResult.from_dict(payload["plan"]) if payload.get("plan") else None
        self.plan_now = int(payload.get("plan_now", 0))
        self.hosts = {
            d["spec"]["name"]: HostRuntime.from_state(d)
            for d in payload.get("hosts", [])
        }
        self.events = list(payload.get("events", []))
        self.requests = list(payload.get("requests", []))
        self.history = list(payload.get("history", []))
        self.peak_w = float(payload.get("peak_w", 0.0))
        self.peak_at = int(payload.get("peak_at", 0))
        self.sim_round_id = payload.get("sim_round_id")
        self.round_status = payload.get("round_status", ROUND_UNKNOWN)
        self.pending_tick = payload.get("pending_tick")
        self._log("恢复", f"值班台重启，从磁盘恢复至 {self.now}s 的演练轮次")

        # Reconcile against the still-running (or restarted) PDU service.
        try:
            state = self.sim.state()
            self.sim_state = state
            self.sim_error = None
            remote = state.get("round_id")
        except Exception as exc:
            self._sim_fail(exc)
            self.round_status = ROUND_UNKNOWN
            self._save()
            return

        if remote != self.sim_round_id:
            self.round_status = ROUND_DETACHED
            self.pending_tick = None
            self._log(
                "中断",
                f"配电端已重置/重启（新轮次 {remote}）；旧轮次 {self.sim_round_id} "
                "只供查看，不能再拨钟",
            )
            self._save()
            return

        self.round_status = ROUND_LIVE
        self._backfill_from_simulator(state)
        # Back-filled closes may have landed on a different second than the
        # stale in-memory plan assumed (e.g. a crash pushed a close one second
        # later).  Re-plan every still-pending host against the now-authoritative
        # committed load so their planned_on_at stays feasible and the PDU never
        # sees an early (409) close.  The remaining tick target is unaffected:
        # resume walks up to the same absolute target second.
        if self._pending() and self.closed:
            self._replan()
        self._sync_sim()
        self._record_load()
        self._save()

    def _backfill_from_simulator(self, state: dict) -> None:
        """Book the breaker closes the PDU already served while we were down.

        Rule: never re-send a close.  A host the PDU reports as on but that we
        still hold as pending was closed in the "PDU closed, local not yet
        booked" window -- back-fill its actual on_at and startup length.
        """
        sim_hosts = {h["name"]: h for h in state.get("hosts", [])}
        for name, h in self.hosts.items():
            sh = sim_hosts.get(name)
            if sh is None:
                continue
            if sh.get("on") and h.on_at is None:
                actual_on = int(sh["on_at"])
                actual_start_s = int(sh["start_s"])
                extra = max(0, actual_start_s - h.spec.start_s)
                h.delay_s = extra
                h.on_at = actual_on
                h.phase = STARTING
                h.ready_at = actual_on + actual_start_s
                h.note = (
                    f"恢复补记：配电端已于 {actual_on}s 实际合闸（启动 {actual_start_s}s），"
                    "未重发合闸请求"
                )
                self._log(
                    "恢复",
                    f"{name} 补记实际合闸 {actual_on}s（配电端已生效，不重发请求）",
                )
            if h.on_at is not None and sh.get("on") and int(sh["on_at"]) != h.on_at:
                # The PDU is authoritative about when the breaker actually went
                # in; adopt its timestamp rather than our stale guess.
                self._log(
                    "恢复",
                    f"{name} 本地合闸时刻 {h.on_at}s 与配电端 {sh['on_at']}s 不一致，"
                    "以配电端为准补记",
                )
                h.on_at = int(sh["on_at"])
                h.ready_at = h.on_at + max(h.effective_start_s, int(sh["start_s"]))

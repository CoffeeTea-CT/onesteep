"""Codex app-server stdio JSON-RPC 会话适配器。"""

from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import threading
import time
from typing import Any, Callable


class CodexAppServerError(RuntimeError):
    """app-server 通信或会话执行失败。"""


class CodexAppServerEOF(CodexAppServerError):
    """app-server 在请求完成前关闭了 stdout。"""


class CodexAppServerProtocolError(CodexAppServerError):
    """app-server 输出了无法处理的 JSON-RPC 消息。"""


class CodexAppServerTimeout(TimeoutError, CodexAppServerError):
    """等待 app-server 响应或 turn 完成超时。"""


class CodexAppServerCancelled(CodexAppServerError):
    """调用方取消了等待。"""


class CodexAppServerRPCError(CodexAppServerError):
    """app-server 返回 JSON-RPC error。"""

    def __init__(self, method: str, error: Any):
        self.method = method
        self.error = error
        if isinstance(error, dict):
            code = error.get("code")
            message = error.get("message", "unknown JSON-RPC error")
            detail = f"{method} failed ({code}): {message}"
        else:
            detail = f"{method} failed: {error!r}"
        super().__init__(detail)


class _PendingRequest:
    def __init__(self, method: str):
        self.method = method
        self.event = threading.Event()
        self.message: dict[str, Any] | None = None
        self.error: BaseException | None = None


class CodexAppServer:
    """管理一个独立 app-server 子进程及其单个 stdio JSON-RPC 连接。"""

    @classmethod
    def desktop(cls, executable, cwd, home):
        """与原生桌面会话使用同一目录和客户端身份，供目录与目标查询复用。"""
        env = dict(os.environ, HOME=str(home))
        if Path(home) != Path.home().resolve():
            env['CODEX_HOME'] = str(Path(home) / '.codex')
        return cls(executable, cwd, None, client_info=dict(
            name='codex_vscode', title='Codex Desktop', version='1.0.0'), env=env)

    def __init__(self, executable: str | os.PathLike[str], cwd: str | os.PathLike[str], log_dir: str | os.PathLike[str] | None, *, client_info=None, flags=(), env=None):
        self.executable = os.fspath(executable)
        self.cwd = Path(cwd).expanduser().resolve()
        self.log_dir = Path(log_dir).expanduser().resolve() if log_dir is not None else None
        self.client_info = client_info or {"name": "steep_runner", "title": "OneSteep 后台服务", "version": "1.0.0"}
        self.flags = flags
        self.env = env
        self.process: subprocess.Popen[str] | None = None

        self._stderr_file = None
        self._reader_thread: threading.Thread | None = None
        self._inbound: queue.Queue[dict[str, Any] | BaseException] = queue.Queue()
        self._pending: dict[int | str, _PendingRequest] = {}
        self._pending_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._dispatch_lock = threading.RLock()
        self._request_lock = threading.RLock()
        self._ids = itertools.count(1)
        self._fatal_error: BaseException | None = None
        self._state_lock = threading.Lock()
        self._started = False
        self._closing = False
        self.on_deferred_request = None
        self.waiting_on_question = None

    def start(self, *, cancelled=None) -> "CodexAppServer":
        """启动 stdio 服务并完成 initialize 握手。"""
        with self._state_lock:
            if self._started:
                if self.process is not None and self.process.poll() is None:
                    return self
                raise CodexAppServerError("app-server 连接已结束，不能重复启动")
            self._started = True

        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            log_path = self.log_dir / "codex-app-server.stderr.log"
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            self._stderr_file = os.fdopen(fd, "ab", buffering=0)
        try:
            self.process = subprocess.Popen(
                [self.executable, "app-server", "--stdio", *self.flags],
                cwd=str(self.cwd),
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr_file or subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
        except BaseException:
            if self._stderr_file is not None:
                self._stderr_file.close()
                self._stderr_file = None
            raise

        self._reader_thread = threading.Thread(target=self._read_stdout, name="codex-app-server-stdout", daemon=True)
        self._reader_thread.start()
        try:
            self.request(
                "initialize",
                {
                    "clientInfo": self.client_info,
                    "capabilities": {"experimentalApi": True},
                },
                timeout=30, cancelled=cancelled,
            )
            self._write_message({"method": "initialized", "params": {}})
        except BaseException:
            self.close()
            raise
        return self

    def request(
        self,
        method: str,
        params: dict[str, Any] | None,
        timeout: float = 60,
        on_request: Callable[[str, dict[str, Any]], Any] | None = None,
        on_notification: Callable[[str, dict[str, Any]], Any] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        """同步调用一个 JSON-RPC 方法，同时泵送服务端 request/notification。"""
        if timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        if self.process is None:
            raise CodexAppServerError("app-server 尚未启动")

        # 序列化请求的事件泵，避免多个同步调用争抢同一条服务端事件。
        # RLock 允许一个显式请求回调在同一线程中继续调用本适配器。
        with self._request_lock:
            request_id = next(self._ids)
            pending = _PendingRequest(method)
            with self._pending_lock:
                if self._fatal_error is not None:
                    raise self._fatal_error
                self._pending[request_id] = pending
            try:
                self._write_message({"id": request_id, "method": method, "params": params or {}})
                deadline = time.monotonic() + timeout
                while not pending.event.is_set():
                    if cancelled is not None and cancelled():
                        raise CodexAppServerCancelled(f"等待 {method} 时收到取消请求")
                    started = time.monotonic()
                    waiting = method == "turn/start" and self.waiting_on_question and self.waiting_on_question()
                    remaining = max(0.1, deadline - started) if waiting else deadline - started
                    if remaining <= 0:
                        raise CodexAppServerTimeout(f"等待 {method} 响应超时")
                    try:
                        paused = self._dispatch_one(
                            timeout=min(remaining, 0.1),
                            on_request=on_request,
                            on_notification=on_notification,
                        )
                    except CodexAppServerEOF:
                        # EOF 可能紧跟已到达的响应；请求响应优先于随后关闭的流。
                        if pending.event.is_set() and pending.message is not None:
                            break
                        raise
                    # on_request 常用于等待用户给出批准或回答；其等待时间不计入请求超时。
                    deadline += paused + (time.monotonic() - started if waiting else 0)
                if pending.error is not None:
                    raise pending.error
                message = pending.message
                if message is None:
                    raise CodexAppServerProtocolError(f"{method} 收到空响应")
                if "error" in message:
                    raise CodexAppServerRPCError(method, message["error"])
                if "result" not in message:
                    raise CodexAppServerProtocolError(f"{method} 响应缺少 result")
                return message["result"]
            finally:
                with self._pending_lock:
                    self._pending.pop(request_id, None)

    def _begin_background_request(self, method: str, params: dict[str, Any]) -> tuple[int | str, _PendingRequest]:
        """Submit a concurrent request without consuming the active turn's event stream."""
        if self.process is None:
            raise CodexAppServerError("app-server 尚未启动")
        with self._pending_lock:
            if self._fatal_error is not None:
                raise self._fatal_error
            request_id = next(self._ids)
            pending = _PendingRequest(method)
            self._pending[request_id] = pending
        try:
            self._write_message({"id": request_id, "method": method, "params": params})
        except BaseException:
            with self._pending_lock:
                self._pending.pop(request_id, None)
            raise
        return request_id, pending

    def _wait_background_response(
        self,
        request_id: int | str,
        pending: _PendingRequest,
        timeout: float,
        cancelled: Callable[[], bool] | None,
    ) -> Any:
        if timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        deadline = time.monotonic() + timeout
        try:
            while not pending.event.is_set():
                if cancelled is not None and cancelled():
                    raise CodexAppServerCancelled(f"等待 {pending.method} 时收到取消请求")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CodexAppServerTimeout(f"等待 {pending.method} 响应超时")
                pending.event.wait(min(remaining, 0.1))
            if pending.error is not None:
                raise pending.error
            message = pending.message
            if message is None:
                raise CodexAppServerProtocolError(f"{pending.method} 收到空响应")
            if "error" in message:
                raise CodexAppServerRPCError(pending.method, message["error"])
            if "result" not in message:
                raise CodexAppServerProtocolError(f"{pending.method} 响应缺少 result")
            return message["result"]
        finally:
            with self._pending_lock:
                if self._pending.get(request_id) is pending:
                    self._pending.pop(request_id, None)

    def find_model(self, model, *, cancelled=None):
        """在当前客户端和提供方中定位可见模型，不创建线程。"""
        params = {"limit": 100}
        seen = set()
        deadline = time.monotonic() + 10
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CodexAppServerTimeout("读取 Codex 模型目录超时")
            result = self.request("model/list", params, timeout=remaining, cancelled=cancelled)
            if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                raise CodexAppServerProtocolError("Codex 未返回可核对的模型目录")
            for item in result["data"]:
                if not isinstance(item, dict) or model not in (item.get("id"), item.get("model")):
                    continue
                return None if item.get("hidden") is True else item
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                return None
            seen.add(cursor)
            params = {**params, "cursor": cursor}

    def _initial_thread_title(self, started, name, *, on_request, on_notification, cancelled):
        """只给本次 start 回执确认的空会话命名，返回原生端已确认的标题。"""
        thread = (started or {}).get("thread") or {}
        identity = thread.get("id")
        cwd = str(self.cwd)
        if (not isinstance(identity, str) or not identity.strip() or identity != identity.strip()
                or thread.get("ephemeral", False) is not False
                or thread.get("cwd", cwd) != cwd or started.get("cwd", cwd) != cwd):
            return None
        existing = thread.get("name")
        if existing not in (None, ""):
            return existing if isinstance(existing, str) and existing.strip() else None
        if thread.get("turns") or thread.get("preview") or thread.get("forkedFromId"):
            return None
        try:
            self.request(
                "thread/name/set", {"threadId": identity, "name": name}, timeout=2,
                on_request=on_request, on_notification=on_notification, cancelled=cancelled,
            )
        except CodexAppServerRPCError as exc:
            if exc.method != "thread/name/set":
                raise
            return None
        except CodexAppServerTimeout:
            # 旧版可能没有此方法或未及时回执，继续同一线程的首轮，不重试。
            return None
        return name

    def run_turn(
        self,
        prompt: str,
        model: str | None,
        effort: str | None,
        thread_id: str | None = None,
        on_request: Callable[[str, dict[str, Any]], Any] | None = None,
        on_notification: Callable[[str, dict[str, Any]], Any] | None = None,
        cancelled: Callable[[], bool] | None = None,
        output_schema: dict[str, Any] | None = None,
        timeout: float | None = None,
        developer_instructions: str | None = None,
        sandbox: str | None = "workspace-write",
        on_process: Callable[[subprocess.Popen[str]], Any] | None = None,
        approval_policy: str | dict[str, Any] | None = None,
        input_items=None,
        fast_mode: bool | None = None,
        cancel_before_turn: bool = False,
        verify_sandbox: bool = False,
        verify_writable_roots: list[str] | None = None,
        on_turn_ready: Callable[[str, str], Any] | None = None,
        approvals_reviewer: str | None = None,
        permission_profile: str | None = None,
        *,
        initial_thread_name: str | None = None,
    ) -> dict[str, Any]:
        """创建/恢复线程并运行一轮，返回模型文本和协议状态。"""
        # 持续任务的时限由原生 Codex 管理。握手、目录、单次 RPC 和取消确认仍有各自的超时。
        if timeout is None:
            timeout = float("inf") if effort == "persistent" else 1200
        if timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        sandbox_types = {"read-only": "readOnly", "workspace-write": "workspaceWrite",
                         "danger-full-access": "dangerFullAccess"}
        if sandbox is not None and permission_profile is not None:
            raise ValueError("sandbox 和 permission_profile 不可同时指定")
        if sandbox is not None and sandbox not in sandbox_types:
            raise ValueError("sandbox 值不受 app-server schema 支持")
        if (approval_policy is not None and approval_policy not in ("on-request", "never", "untrusted")
                and (not isinstance(approval_policy, dict) or set(approval_policy) != {"granular"}
                     or not isinstance(approval_policy["granular"], dict))):
            raise ValueError("approval_policy 值不受 app-server schema 支持")
        initial_name = (initial_thread_name.strip()
                        if thread_id is None and isinstance(initial_thread_name, str) else "")
        preflight_cancelled = cancelled if cancel_before_turn or initial_name else None
        if self.process is None:
            if preflight_cancelled is None:
                self.start()
            else:
                self.start(cancelled=preflight_cancelled)
        process = self.process
        if process is None:
            raise CodexAppServerError("app-server 子进程未创建")
        if on_process is not None:
            on_process(process)
        if effort == "persistent":
            # 在实际承接本轮的进程内复验，过期缓存不能使请求悄悄降回普通轮。
            selected = self.find_model(model, cancelled=preflight_cancelled) if model else None
            levels = (selected or {}).get("supportedReasoningEfforts")
            if not isinstance(levels, list) or not any(
                    isinstance(level, dict) and level.get("reasoningEffort") == "persistent"
                    for level in levels):
                raise CodexAppServerProtocolError("当前 Codex 未确认该模型支持持续模式，请关闭持续模式或更换模型")

        state: dict[str, Any] = {
            "thread_id": thread_id,
            "approval_policy": None,
            "turn_id": None,
            "messages": {},
            "completed": None,
            "usage": None,
            "instruction_sources": [],
        }
        starting_turn = False
        pending_notifications: list[tuple[str, dict[str, Any]]] = []
        message_phases: dict[str, str] = {}

        def record_message(item: dict[str, Any]) -> None:
            if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                identity = item.get("id")
                if not isinstance(identity, str) or not identity:
                    identity = len(state["messages"])
                elif item.get("phase") is None and identity in message_phases:
                    item = {**item, "phase": message_phases[identity]}
                elif isinstance(item.get("phase"), str):
                    message_phases[identity] = item["phase"]
                state["messages"][identity] = item

        def notification(method: str, params: dict[str, Any]) -> None:
            if params.get("threadId") not in (None, state["thread_id"]):
                return
            turn = params.get("turn") or {}
            notified_turn = turn.get("id") if method in ("turn/started", "turn/completed") else params.get("turnId")
            if method.startswith(("turn/", "item/")):
                if not starting_turn:
                    return
                if notified_turn and state["turn_id"] not in (None, notified_turn):
                    return
                if notified_turn and state["turn_id"] is None and method != "turn/started":
                    pending_notifications.append((method, params))
                    return
            if method == "thread/started":
                thread = params.get("thread") or {}
                # 回执确认后，等待命名等 RPC 时到达的其他线程通知不能改变发送目标。
                state["thread_id"] = state["thread_id"] or thread.get("id")
            elif method == "turn/started":
                state["turn_id"] = turn.get("id") or state["turn_id"]
            elif method == "item/started":
                item = params.get("item") or {}
                if (item.get("type") == "agentMessage" and isinstance(item.get("id"), str)
                        and isinstance(item.get("phase"), str)):
                    message_phases[item["id"]] = item["phase"]
            elif method == "item/completed":
                record_message(params.get("item") or {})
            elif method == "thread/tokenUsage/updated":
                state["usage"] = params.get("tokenUsage")
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                state["turn_id"] = turn.get("id") or state["turn_id"]
                state["completed"] = turn
                for item in turn.get("items") or []:
                    if isinstance(item, dict):
                        record_message(item)
                if state["usage"] is None:
                    state["usage"] = turn.get("usage")
            if on_notification is not None:
                on_notification(method, params)
            if method == "turn/started" and state["turn_id"] is not None:
                flush_pending_notifications()

        def flush_pending_notifications() -> None:
            queued = pending_notifications[:]
            pending_notifications.clear()
            for method, params in queued:
                notification(method, params)

        thread_params: dict[str, Any] = {
            "cwd": str(self.cwd),
            "model": model,
        }
        if sandbox is not None:
            thread_params["sandbox"] = sandbox
        if approvals_reviewer is not None:
            thread_params["approvalsReviewer"] = approvals_reviewer
        if permission_profile is not None:
            thread_params["permissions"] = permission_profile
        if approval_policy is not None:
            thread_params["approvalPolicy"] = approval_policy
        if developer_instructions is not None:
            thread_params["developerInstructions"] = developer_instructions
        if fast_mode is not None:
            thread_params["serviceTier"] = "priority" if fast_mode else None
        if thread_id is None:
            thread_result = self.request(
                "thread/start",
                thread_params,
                on_request=on_request,
                on_notification=notification, cancelled=preflight_cancelled,
            )
        else:
            thread_params["threadId"] = thread_id
            thread_result = self.request(
                "thread/resume",
                thread_params,
                on_request=on_request,
                on_notification=notification, cancelled=preflight_cancelled,
            )
        thread = (thread_result or {}).get("thread") or {}
        state["thread_id"] = thread.get("id") or state["thread_id"]
        if not state["thread_id"]:
            raise CodexAppServerProtocolError("thread/start 或 thread/resume 响应缺少 thread.id")
        if effort == "persistent" and (thread_result or {}).get("model") != model:
            raise CodexAppServerProtocolError("Codex 未确认持续模式所选模型，本轮未发送")
        if effort is None and (thread_result or {}).get("reasoningEffort") == "persistent":
            raise CodexAppServerProtocolError("原会话使用持续模式，请明确选择普通思考强度或开启持续模式")
        state["instruction_sources"] = (thread_result or {}).get("instructionSources") or []
        state["approval_policy"] = (thread_result or {}).get("approvalPolicy")
        if verify_sandbox or verify_writable_roots is not None:
            reported = (thread_result or {}).get("sandbox")
            reviewer = (thread_result or {}).get("approvalsReviewer")
            profile = (thread_result or {}).get("activePermissionProfile")
            equivalent_reviewers = {"auto_review", "guardian_subagent"}
            if (not isinstance(reported, dict)
                    or (sandbox is not None and reported.get("type") != sandbox_types[sandbox])
                    or (approval_policy is not None and state["approval_policy"] != approval_policy)
                    or (permission_profile is not None and (
                        not isinstance(profile, dict) or profile.get("id") != permission_profile))
                    or (approvals_reviewer is not None and reviewer != approvals_reviewer
                        and (not isinstance(reviewer, str) or not {reviewer, approvals_reviewer} <= equivalent_reviewers))
                    or (thread_id is not None and thread.get("id") != thread_id)):
                raise CodexAppServerProtocolError("Codex 未确认本轮权限或原会话")
            if sandbox == "workspace-write" and verify_writable_roots is not None:
                roots = reported.get("writableRoots")
                if (not isinstance(roots, list) or not all(isinstance(path, str) for path in roots)
                        or {Path(path).resolve() for path in roots} != {Path(path).resolve() for path in verify_writable_roots}):
                    raise CodexAppServerProtocolError("Codex 未确认本轮额外可写目录")
        session_title = None
        if initial_name:
            if cancelled is not None and cancelled():
                raise CodexAppServerCancelled("本轮已取消")
            session_title = self._initial_thread_title(
                thread_result, initial_name, on_request=on_request,
                on_notification=notification, cancelled=cancelled,
            )
            if cancelled is not None and cancelled():
                raise CodexAppServerCancelled("本轮已取消")
        if on_notification is not None:
            on_notification(
                "steep/session",
                {
                    "thread_id": state["thread_id"],
                    "resumed": thread_id is not None,
                    "model": (thread_result or {}).get("model"),
                    "requested_model": model,
                    "reasoning_effort": effort,
                    "instruction_sources": state["instruction_sources"],
                    "approval_policy": state["approval_policy"],
                    **({"title": session_title} if session_title else {}),
                },
            )

        turn_params: dict[str, Any] = {
            "threadId": state["thread_id"],
            "input": input_items if input_items is not None else [{"type": "text", "text": prompt}],
        }
        if fast_mode is not None:
            turn_params.update(model=model, serviceTier=thread_params["serviceTier"],
                               serviceTierForTurn="priority" if fast_mode else "default")
        if preflight_cancelled is not None and preflight_cancelled():
            raise CodexAppServerCancelled("本轮已取消")
        if effort is not None:
            turn_params["effort"] = effort
        if output_schema is not None:
            turn_params["outputSchema"] = output_schema
        starting_turn = True
        turn_result = self.request(
            "turn/start",
            turn_params,
            on_request=on_request,
            on_notification=notification, cancelled=preflight_cancelled,
        )
        turn = (turn_result or {}).get("turn") or {}
        state["turn_id"] = turn.get("id") or state["turn_id"]
        if state["completed"] is None and state["turn_id"] and on_turn_ready is not None:
            on_turn_ready(state["thread_id"], state["turn_id"])
        if state["turn_id"] is not None:
            flush_pending_notifications()

        deadline = time.monotonic() + timeout
        cancel_deadline: float | None = None
        while state["completed"] is None:
            if cancel_deadline is None and cancelled is not None and cancelled():
                turn_id = state["turn_id"]
                if not turn_id:
                    raise CodexAppServerProtocolError("收到取消请求，但没有可中断的 turn.id")
                self.request(
                    "turn/interrupt",
                    {"threadId": state["thread_id"], "turnId": turn_id},
                    timeout=15,
                    on_request=on_request,
                    on_notification=notification,
                )
                if state["completed"] is not None:
                    break
                cancel_deadline = time.monotonic() + 10
            started = time.monotonic()
            waiting = cancel_deadline is None and self.waiting_on_question and self.waiting_on_question()
            active_deadline = cancel_deadline if cancel_deadline is not None else deadline
            remaining = max(0.1, active_deadline - started) if waiting else active_deadline - started
            if remaining <= 0:
                if cancel_deadline is not None:
                    raise CodexAppServerTimeout("turn/interrupt 已确认，但等待 turn/completed 超时")
                raise CodexAppServerTimeout("等待模型 turn 完成超时")
            paused = self._dispatch_one(
                timeout=min(remaining, 0.1),
                on_request=on_request,
                on_notification=notification,
            )
            if cancel_deadline is not None:
                cancel_deadline += paused
            else:
                deadline += paused + (time.monotonic() - started if waiting else 0)

        completed = state["completed"]
        messages = state["messages"].values()
        selected_messages = [item["text"] for item in messages if item.get("phase") == "final_answer"]
        if not selected_messages and messages and not any(item.get("phase") for item in messages):
            selected_messages = [next(reversed(state["messages"].values()))["text"]]
        return {
            "thread_id": state["thread_id"],
            "turn_id": state["turn_id"],
            "text": "\n".join(selected_messages),
            "status": completed.get("status"),
            "usage": state["usage"],
            "instruction_sources": state["instruction_sources"],
            "approval_policy": state["approval_policy"],
        }

    def steer_turn(
        self,
        thread_id: str,
        expected_turn_id: str,
        text: str,
        client_user_message_id: str,
        cancelled: Callable[[], bool] | None = None,
        timeout: float = 30,
    ) -> dict[str, Any]:
        """追加纯文本到指定活动 turn，并要求服务端校验 turn 身份。"""
        if (not isinstance(thread_id, str) or not thread_id
                or not isinstance(expected_turn_id, str) or not expected_turn_id
                or not isinstance(client_user_message_id, str) or not client_user_message_id
                or not isinstance(text, str) or not text.strip() or len(text) > 25_000):
            raise ValueError("turn/steer 参数无效")
        request_id, pending = self._begin_background_request("turn/steer", {
            "threadId": thread_id,
            "expectedTurnId": expected_turn_id,
            "input": [{"type": "text", "text": text}],
            "clientUserMessageId": client_user_message_id,
        })
        result = self._wait_background_response(request_id, pending, timeout, cancelled)
        turn_id = (result or {}).get("turnId")
        if turn_id != expected_turn_id:
            raise CodexAppServerProtocolError("turn/steer 响应的 turnId 与活动轮次不一致")
        return {"turn_id": turn_id}

    def close(self, terminate_timeout: float = 3, kill_timeout: float = 2) -> None:
        """仅清理此适配器创建的进程组。"""
        with self._state_lock:
            self._closing = True
        process = self.process
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=max(0, terminate_timeout))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=max(0, kill_timeout))
                except subprocess.TimeoutExpired:
                    pass
        if process is not None:
            for stream in (process.stdin, process.stdout):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
        if self._reader_thread is not None and self._reader_thread is not threading.current_thread():
            self._reader_thread.join(timeout=max(0, terminate_timeout + kill_timeout))
        if self._stderr_file is not None:
            try:
                self._stderr_file.close()
            finally:
                self._stderr_file = None

    def __enter__(self) -> "CodexAppServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def _read_stdout(self) -> None:
        process = self.process
        if process is None or process.stdout is None:
            self._set_fatal(CodexAppServerEOF("app-server stdout 不可用"))
            return
        try:
            for raw_line in process.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError as error:
                    raise CodexAppServerProtocolError(f"app-server 输出了无效 JSON: {error}") from error
                if not isinstance(message, dict):
                    raise CodexAppServerProtocolError("app-server JSON-RPC 消息必须是 object")
                if "id" in message and ("result" in message or "error" in message) and "method" not in message:
                    with self._pending_lock:
                        pending = self._pending.get(message["id"])
                    if pending is not None:
                        pending.message = message
                        pending.event.set()
                    # 已超时请求的迟到响应不影响仍在运行的请求。
                    continue
                if isinstance(message.get("method"), str):
                    self._inbound.put(message)
                    continue
                raise CodexAppServerProtocolError("app-server JSON-RPC 消息缺少 method 或响应字段")
        except BaseException as error:
            self._set_fatal(error)
            return
        self._set_fatal(CodexAppServerEOF("app-server stdout 已关闭"))

    def _set_fatal(self, error: BaseException) -> None:
        with self._pending_lock:
            if self._fatal_error is None:
                self._fatal_error = error
            fatal = self._fatal_error
            pending_requests = [
                pending
                for pending in self._pending.values()
                if not pending.event.is_set()
            ]
        for pending in pending_requests:
            pending.error = fatal
            pending.event.set()
        self._inbound.put(fatal)

    def _write_message(self, message: dict[str, Any]) -> None:
        process = self.process
        if process is None or process.stdin is None:
            raise CodexAppServerEOF("app-server stdin 不可用")
        encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            try:
                process.stdin.write(encoded + "\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as error:
                fatal = self._fatal_error or CodexAppServerEOF("写入 app-server stdin 失败")
                raise fatal from error

    def _dispatch_one(
        self,
        timeout: float,
        on_request: Callable[[str, dict[str, Any]], Any] | None,
        on_notification: Callable[[str, dict[str, Any]], Any] | None,
    ) -> float:
        """处理一条服务端消息；返回用户请求回调占用的时间。"""
        with self._dispatch_lock:
            try:
                message = self._inbound.get(timeout=max(0, timeout))
            except queue.Empty:
                if self._fatal_error is not None:
                    raise self._fatal_error
                return 0.0
            if isinstance(message, BaseException):
                raise message
            method = message["method"]
            params = message.get("params") or {}
            if not isinstance(params, dict):
                raise CodexAppServerProtocolError(f"{method} params 必须是 object")
            if "id" in message:
                return self._answer_server_request(message, method, params, on_request)
            if on_notification is not None:
                on_notification(method, params)
            return 0.0

    def _answer_server_request(
        self,
        message: dict[str, Any],
        method: str,
        params: dict[str, Any],
        on_request: Callable[[str, dict[str, Any]], Any] | None,
    ) -> float:
        if self.on_deferred_request is not None:
            def respond(result):
                self._write_message({"id": message["id"], "result": result})

            if self.on_deferred_request(method, params, message["id"], respond):
                return 0.0
        if on_request is None:
            self._write_message(
                {
                    "id": message["id"],
                    "error": {"code": -32601, "message": "Client has no handler for server request"},
                }
            )
            return 0.0
        started = time.monotonic()
        try:
            result = on_request(method, params)
        except BaseException as error:
            try:
                self._write_message(
                    {
                        "id": message["id"],
                        "error": {"code": -32000, "message": f"Client request handler failed: {error}"},
                    }
                )
            except BaseException:
                pass
            raise CodexAppServerError(f"处理 app-server 请求 {method} 失败: {error}") from error
        self._write_message({"id": message["id"], "result": result})
        return time.monotonic() - started

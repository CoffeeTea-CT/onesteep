import json
from pathlib import Path
import sys
import tempfile
import textwrap
import time
import unittest
from threading import Event, Thread
from unittest.mock import Mock

from runner.codex_appserver import (
    CodexAppServer,
    CodexAppServerCancelled,
    CodexAppServerEOF,
    CodexAppServerProtocolError,
)


class CodexAppServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        self.python_link = self.root / "python"
        self.python_link.symlink_to(sys.executable)
        self.log_dir = self.root / "logs"
        self.server = None

    def tearDown(self):
        if self.server is not None:
            self.server.close()
        self.temp.cleanup()

    def make_fake(self, body):
        executable = self.root / "fake-codex"
        source = "\n".join(
            [
                "#!" + str(self.python_link),
                "import json",
                "import sys",
                "import time",
                "",
                "def recv():",
                "    line = sys.stdin.readline()",
                "    if not line:",
                "        raise SystemExit(0)",
                "    return json.loads(line)",
                "",
                "def send(message):",
                "    sys.stdout.write(json.dumps(message, ensure_ascii=False) + '\\n')",
                "    sys.stdout.flush()",
                "",
                "def respond(request, result):",
                "    send({'id': request['id'], 'result': result})",
                "",
                "request = recv()",
                "assert request['method'] == 'initialize'",
                "assert request['params']['capabilities']['experimentalApi'] is True",
                "respond(request, {'userAgent': 'fake', 'platformFamily': 'unix', 'platformOs': 'test', 'codexHome': '/tmp/codex'})",
                "assert recv()['method'] == 'initialized'",
                textwrap.dedent(body).strip(),
                "",
            ]
        )
        executable.write_text(source, encoding="utf-8")
        executable.chmod(0o700)
        return executable

    def make_server(self, body):
        executable = self.make_fake(body)
        self.server = CodexAppServer(executable, self.cwd, self.log_dir)
        return self.server

    def test_turn_events_are_kept_when_completion_precedes_start_response(self):
        server = self.make_server(
            """
            request = recv()
            assert request['method'] == 'thread/start'
            assert request['params']['cwd'].endswith('/workspace')
            assert 'approvalPolicy' not in request['params']
            assert request['params']['sandbox'] == 'read-only'
            assert request['params']['developerInstructions'] == '规则指令'
            send({'method': 'thread/started', 'params': {'thread': {'id': 'thr-new'}}})
            respond(request, {'thread': {'id': 'thr-new'}, 'instructionSources': ['/workspace/AGENTS.md'], 'approvalPolicy': 'never', 'model': 'gpt-6-astra'})
            request = recv()
            assert request['method'] == 'turn/start'
            assert request['params']['threadId'] == 'thr-new'
            assert request['params']['effort'] == 'medium'
            assert request['params']['outputSchema']['type'] == 'object'
            send({'method': 'turn/started', 'params': {'threadId': 'thr-new', 'turn': {'id': 'turn-new'}}})
            send({'method': 'item/completed', 'params': {'threadId': 'thr-new', 'turnId': 'turn-new', 'item': {'id': 'item-0', 'type': 'agentMessage', 'text': '中间说明', 'phase': 'commentary'}}})
            send({'method': 'item/completed', 'params': {'threadId': 'thr-new', 'turnId': 'turn-new', 'item': {'id': 'item-1', 'type': 'agentMessage', 'text': '{"answer":"完成"}', 'phase': 'final_answer'}}})
            send({'method': 'thread/tokenUsage/updated', 'params': {'threadId': 'thr-new', 'turnId': 'turn-new', 'tokenUsage': {'inputTokens': 12, 'outputTokens': 4}}})
            send({'method': 'turn/completed', 'params': {'threadId': 'thr-new', 'turn': {'id': 'turn-new', 'status': 'completed'}}})
            respond(request, {'turn': {'id': 'turn-new', 'status': 'inProgress'}})
            """
        )
        observed = []
        processes = []

        result = server.run_turn(
            "请执行",
            "gpt-6-astra",
            "medium",
            output_schema={"type": "object"},
            developer_instructions="规则指令",
            sandbox="read-only",
            on_notification=lambda method, params: observed.append((method, params)),
            on_process=processes.append,
        )

        self.assertEqual(result, {
            "thread_id": "thr-new",
            "turn_id": "turn-new",
            "text": '{"answer":"完成"}',
            "status": "completed",
            "usage": {"inputTokens": 12, "outputTokens": 4},
            "instruction_sources": ["/workspace/AGENTS.md"],
            "approval_policy": "never",
        })
        self.assertTrue(any(method == "thread/started" for method, _ in observed))
        self.assertIn(("steep/session", {
            "thread_id": "thr-new",
            "resumed": False,
            "model": "gpt-6-astra", "requested_model": "gpt-6-astra", "reasoning_effort": "medium",
            "instruction_sources": ["/workspace/AGENTS.md"],
            "approval_policy": "never",
        }), observed)
        self.assertEqual(processes, [server.process])
        self.assertTrue((self.log_dir / "codex-app-server.stderr.log").exists())

    def test_initial_name_is_confirmed_on_same_connection_before_session_and_input(self):
        server = self.make_server(
            """
            start = recv()
            assert start['method'] == 'thread/start'
            cwd = start['params']['cwd']
            assert start['params'] == {'cwd': cwd, 'model': 'fixture', 'sandbox': 'workspace-write'}
            respond(start, {'thread': {'id': 'fresh', 'cwd': cwd, 'ephemeral': False,
                                       'turns': [], 'name': None, 'preview': ''},
                            'sandbox': {'type': 'workspaceWrite'}})
            name = recv()
            assert name['method'] == 'thread/name/set'
            assert name['params'] == {'threadId': 'fresh', 'name': '采购进度'}
            send({'method': 'thread/started', 'params': {'thread': {'id': 'unrelated'}}})
            send({'method': 'thread/name/updated', 'params': {'threadId': 'fresh'}})
            send({'id': 'check', 'method': 'fixture/check', 'params': {}})
            assert recv() == {'id': 'check', 'result': {'ok': True}}
            respond(name, {})
            turn = recv()
            assert turn['method'] == 'turn/start'
            assert turn['params'] == {'threadId': 'fresh', 'input': [{'type': 'text', 'text': '完整问题'}]}
            respond(turn, {'turn': {'id': 't'}})
            send({'method': 'turn/completed', 'params': {
                'threadId': 'fresh', 'turn': {'id': 't', 'status': 'completed'}}})
            """
        )
        events = []
        result = server.run_turn(
            "完整问题", "fixture", None, initial_thread_name="采购进度", verify_sandbox=True,
            on_request=lambda method, params: {"ok": method == "fixture/check"},
            on_notification=lambda method, params: events.append((method, params)),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["thread_id"], "fresh")
        methods = [method for method, _ in events]
        self.assertLess(methods.index("thread/name/updated"), methods.index("steep/session"))
        self.assertEqual(dict(events)["steep/session"]["title"], "采购进度")

    def test_only_a_fresh_thread_from_start_response_can_be_named(self):
        for title, thread, expected in [
            ("   ", {"id": "new"}, None),
            ("新标题", {"id": "old", "name": "原生标题"}, "原生标题"),
            ("新标题", {"id": "tmp", "ephemeral": True}, None),
            ("新标题", {"id": "other", "cwd": "/other"}, None),
            ("新标题", {"id": "old", "turns": [{"id": "t"}]}, None),
            ("新标题", {"id": "old", "preview": "已有内容"}, None),
            ("新标题", {"id": "fork", "forkedFromId": "parent"}, None),
            ("新标题", {}, None),
        ]:
            with self.subTest(thread=thread):
                server = CodexAppServer("fixture", self.cwd, None)
                server.process = Mock()
                sessions = []

                def request(method, params, **options):
                    notify = options["on_notification"]
                    if method == "thread/start":
                        notify("thread/started", {"thread": {"id": "only-notified"}})
                        return {"thread": thread}
                    self.assertEqual(method, "turn/start")
                    notify("turn/completed", {"turn": {"id": "t", "status": "completed"}})
                    return {"turn": {"id": "t"}}

                server.request = request
                server.run_turn("提问", "fixture", None, initial_thread_name=title,
                    on_notification=lambda method, params: sessions.append(params) if method == "steep/session" else None)
                self.assertEqual(len(sessions), 1)
                if expected:
                    self.assertEqual(sessions[0]["title"], expected)
                else:
                    self.assertNotIn("title", sessions[0])

    def test_initial_name_rejection_and_late_response_do_not_retry_or_claim_success(self):
        server = self.make_server(
            """
            for code in (-32601, -32000, None):
                start = recv()
                assert start['method'] == 'thread/start'
                respond(start, {'thread': {'id': 'fresh'}})
                name = recv()
                assert name['method'] == 'thread/name/set'
                if code is not None:
                    send({'id': name['id'], 'error': {'code': code, 'message': 'unavailable'}})
                turn = recv()
                assert turn['method'] == 'turn/start'
                assert turn['params'] == {'threadId': 'fresh', 'input': [{'type': 'text', 'text': '原始输入'}]}
                if code is None:
                    respond(name, {})
                respond(turn, {'turn': {'id': 't'}})
                send({'method': 'turn/completed', 'params': {
                    'threadId': 'fresh', 'turn': {'id': 't', 'status': 'completed'}}})
            """
        )
        for case in ("unsupported", "rejected", "timeout"):
            with self.subTest(case=case):
                events = []
                result = server.run_turn("原始输入", "fixture", None, initial_thread_name="建议标题",
                    on_notification=lambda method, params: events.append((method, params)))
                self.assertEqual(result["status"], "completed")
                self.assertNotIn("title", dict(events)["steep/session"])

    def test_initial_name_cancellation_and_disconnect_stop_before_session_or_input(self):
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                server = self.make_server(
                    f"""
                    start = recv()
                    respond(start, {{'thread': {{'id': 'fresh'}}}})
                    name = recv()
                    assert name['method'] == 'thread/name/set'
                    if {cancel!r}:
                        send({{'method': 'fixture/cancel', 'params': {{}}}})
                        assert not recv()
                    """
                )
                events = []
                try:
                    with self.assertRaises(CodexAppServerCancelled if cancel else CodexAppServerEOF):
                        server.run_turn("提问", "fixture", None, initial_thread_name="标题",
                            cancelled=lambda: "fixture/cancel" in events,
                            on_notification=lambda method, params: events.append(method))
                finally:
                    server.close()
                self.assertNotIn("steep/session", events)

    def test_initial_name_waits_for_permission_and_effort_checks(self):
        for fields, options in [
            ({"sandbox": {"type": "readOnly"}}, {"verify_sandbox": True}),
            ({"sandbox": {"type": "workspaceWrite", "writableRoots": ["/other"]}}, {"verify_writable_roots": []}),
            ({"reasoningEffort": "persistent"}, {}),
        ]:
            with self.subTest(fields=fields):
                server = CodexAppServer("fixture", self.cwd, None)
                server.process = Mock()
                server.request = Mock(return_value={"thread": {"id": "fresh"}, **fields})
                with self.assertRaises(CodexAppServerProtocolError):
                    server.run_turn("提问", "fixture", None, initial_thread_name="标题", **options)
                self.assertEqual([call.args[0] for call in server.request.call_args_list], ["thread/start"])

    def test_cancellation_at_start_or_name_reply_stops_even_if_rpc_already_returned(self):
        for cancel_at in ("thread/start", "thread/name/set"):
            with self.subTest(cancel_at=cancel_at):
                server = CodexAppServer("fixture", self.cwd, None)
                server.process = Mock()
                cancelled = Event()
                notify = Mock()

                def request(method, params, **options):
                    if method == cancel_at:
                        cancelled.set()
                    if method == "thread/start":
                        return {"thread": {"id": "fresh"}}
                    self.assertEqual(method, "thread/name/set")
                    self.assertIs(options["cancelled"](), True)
                    return {}

                server.request = Mock(side_effect=request)
                with self.assertRaises(CodexAppServerCancelled):
                    server.run_turn("提问", "fixture", None, initial_thread_name="标题",
                        on_notification=notify, cancelled=cancelled.is_set, cancel_before_turn=True)
                self.assertEqual(server.request.call_args.args[0], cancel_at)
                notify.assert_not_called()

    def test_turn_steer_uses_expected_active_turn_and_only_text_input(self):
        server = self.make_server(
            """
            request = recv()
            assert request['method'] == 'thread/start'
            respond(request, {'thread': {'id': 'thr-live'}})
            request = recv()
            assert request['method'] == 'turn/start'
            respond(request, {'turn': {'id': 'turn-live', 'status': 'inProgress'}})
            steer = recv()
            assert steer['method'] == 'turn/steer'
            assert steer['params'] == {
                'threadId': 'thr-live',
                'expectedTurnId': 'turn-live',
                'input': [{'type': 'text', 'text': '补充纯文本'}],
                'clientUserMessageId': '11111111-1111-4111-8111-111111111111',
            }
            send({'method': 'turn/completed', 'params': {
                'threadId': 'thr-live', 'turn': {'id': 'turn-live', 'status': 'completed'}}})
            time.sleep(0.05)
            respond(steer, {'turnId': 'turn-live'})
            """
        )
        ready = Event()
        result = []
        notifications = []

        def on_turn_ready(thread_id, turn_id):
            result.append((thread_id, turn_id))
            ready.set()

        def run():
            try:
                result.append(server.run_turn(
                    "初始问题", "gpt-6-astra", "medium", on_turn_ready=on_turn_ready,
                    on_notification=lambda method, params: notifications.append((method, params))))
            except BaseException as error:
                result.append(error)

        worker = Thread(target=run)
        worker.start()
        self.assertTrue(ready.wait(5), "当前 turn 未报告 steer_ready")
        receipt = server.steer_turn(
            "thr-live", "turn-live", "补充纯文本", "11111111-1111-4111-8111-111111111111",
        )
        self.assertEqual(receipt, {"turn_id": "turn-live"})
        worker.join(5)
        self.assertFalse(worker.is_alive(), "Codex turn 没有结束")
        self.assertEqual(result[0], ("thr-live", "turn-live"))
        self.assertEqual(result[1]["status"], "completed")
        self.assertTrue(any(method == "turn/completed" for method, _ in notifications))

    def test_resume_forwards_thread_started_notification_and_callbacks_are_explicit(self):
        server = self.make_server(
            """
            request = recv()
            assert request['method'] == 'thread/resume'
            assert request['params']['threadId'] == 'thr-old'
            assert request['params']['cwd'].endswith('/workspace')
            assert request['params']['model'] == 'gpt-6-luna'
            assert request['params']['approvalPolicy'] == 'on-request'
            send({'method': 'thread/started', 'params': {'thread': {'id': 'thr-old'}}})
            respond(request, {'thread': {'id': 'thr-old'}, 'instructionSources': ['/workspace/rules.md'], 'approvalPolicy': 'on-request'})
            request = recv()
            assert request['method'] == 'turn/start'
            respond(request, {'turn': {'id': 'turn-resume', 'status': 'inProgress'}})
            approval = {'id': 'approval-1', 'method': 'item/commandExecution/requestApproval', 'params': {'threadId': 'thr-old', 'turnId': 'turn-resume', 'itemId': 'item-1'}}
            send(approval)
            answer = recv()
            assert answer['id'] == 'approval-1'
            assert answer['result'] == {'decision': 'accept'}
            send({'method': 'turn/completed', 'params': {'threadId': 'thr-old', 'turn': {'id': 'turn-resume', 'status': 'completed'}}})
            """
        )
        notifications = []
        requests = []

        result = server.run_turn(
            "继续",
            "gpt-6-luna",
            "low",
            thread_id="thr-old",
            initial_thread_name="续聊不改名",
            approval_policy="on-request",
            on_request=lambda method, params: requests.append((method, params)) or {"decision": "accept"},
            on_notification=lambda method, params: notifications.append((method, params)),
        )

        self.assertEqual(result["thread_id"], "thr-old")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(requests[0][0], "item/commandExecution/requestApproval")
        self.assertEqual(notifications[0][0], "thread/started")
        self.assertIn(("steep/session", {
            "thread_id": "thr-old",
            "resumed": True,
            "model": None, "requested_model": "gpt-6-luna", "reasoning_effort": "low",
            "instruction_sources": ["/workspace/rules.md"],
            "approval_policy": "on-request",
        }), notifications)
        self.assertEqual(result["instruction_sources"], ["/workspace/rules.md"])
        self.assertEqual(result["approval_policy"], "on-request")

    def test_user_input_wait_does_not_consume_turn_timeout(self):
        server = self.make_server(
            """
            request = recv()
            assert request['method'] == 'thread/start'
            respond(request, {'thread': {'id': 'thr-input'}})
            request = recv()
            assert request['method'] == 'turn/start'
            respond(request, {'turn': {'id': 'turn-input', 'status': 'inProgress'}})
            send({'id': 'question-1', 'method': 'tool/requestUserInput', 'params': {'threadId': 'thr-input', 'turnId': 'turn-input', 'itemId': 'item-question', 'isBlocking': True, 'questions': []}})
            answer = recv()
            assert answer['id'] == 'question-1'
            assert answer['result'] == {'answers': {'q1': {'answers': ['确认']}}}
            send({'method': 'turn/completed', 'params': {'threadId': 'thr-input', 'turn': {'id': 'turn-input', 'status': 'completed'}}})
            """
        )

        def answer_user(method, params):
            self.assertEqual(method, "tool/requestUserInput")
            time.sleep(0.12)
            return {"answers": {"q1": {"answers": ["确认"]}}}

        result = server.run_turn(
            "需要用户回答",
            "gpt-6-astra",
            "medium",
            timeout=0.03,
            on_request=answer_user,
        )

        self.assertEqual(result["status"], "completed")

    def test_deferred_blocking_question_pauses_timeout_without_blocking_event_pump(self):
        for blocking in (True, False):
            with self.subTest(blocking=blocking):
                server = self.make_server(
                    f"""
                    request = recv()
                    assert request['method'] == 'thread/start'
                    respond(request, {{'thread': {{'id': 'thr'}}}})
                    request = recv()
                    assert request['method'] == 'turn/start'
                    respond(request, {{'turn': {{'id': 'turn', 'status': 'inProgress'}}}})
                    send({{'id':'native', 'method':'item/tool/requestUserInput', 'params':{{'isBlocking': {blocking!r}}}}})
                    send({{'method':'item/agentMessage/delta','params':{{'delta':'继续流事件'}}}})
                    answer = recv()
                    assert answer == {{'id':'native', 'result':{{'answers':{{'q':{{'answers':['确认']}}}}}}}}
                    send({{'method':'turn/completed', 'params':{{'threadId':'thr','turn':{{'id':'turn','status':'completed'}}}}}})
                    """
                )
                has_event, offered, waiting = Event(), Event(), Event()
                response = []

                def defer(method, params, native_id, respond):
                    self.assertEqual(method, 'item/tool/requestUserInput')
                    self.assertEqual(native_id, 'native')
                    self.assertEqual(params['isBlocking'], blocking)
                    response.append(respond)
                    if blocking:
                        waiting.set()
                    offered.set()
                    return True

                def answer_user():
                    if has_event.wait(1) and offered.wait(1):
                        time.sleep(.10)
                        response[0]({'answers': {'q': {'answers': ['确认']}}})
                        waiting.clear()

                server.on_deferred_request = defer
                server.waiting_on_question = waiting.is_set
                thread = Thread(target=answer_user)
                thread.start()
                try:
                    result = server.run_turn("提问", "fixture", "medium",
                        timeout=.08 if blocking else 1,
                        on_notification=lambda method, params: has_event.set() if method == 'item/agentMessage/delta' else None)
                finally:
                    thread.join(timeout=2)
                    server.close()
                self.assertTrue(has_event.is_set())
                self.assertEqual(result['status'], 'completed')

    def test_unhandled_server_request_is_rejected_without_approval(self):
        server = self.make_server(
            """
            request = recv()
            assert request['method'] == 'thread/start'
            respond(request, {'thread': {'id': 'thr-no-handler'}})
            request = recv()
            assert request['method'] == 'turn/start'
            respond(request, {'turn': {'id': 'turn-no-handler', 'status': 'inProgress'}})
            send({'id': 'approval-2', 'method': 'item/commandExecution/requestApproval', 'params': {'threadId': 'thr-no-handler', 'turnId': 'turn-no-handler', 'itemId': 'item-2'}})
            answer = recv()
            assert answer['id'] == 'approval-2'
            assert answer['error']['code'] == -32601
            assert 'result' not in answer
            send({'method': 'turn/completed', 'params': {'threadId': 'thr-no-handler', 'turn': {'id': 'turn-no-handler', 'status': 'failed'}}})
            """
        )

        result = server.run_turn("不要自动批准", "gpt-6-astra", "medium")

        self.assertEqual(result["status"], "failed")

    def test_stdout_disconnect_raises_explicit_eof(self):
        server = self.make_server(
            """
            request = recv()
            assert request['method'] == 'thread/start'
            respond(request, {'thread': {'id': 'thr-eof'}})
            request = recv()
            assert request['method'] == 'turn/start'
            """
        )

        with self.assertRaises(CodexAppServerEOF):
            server.run_turn("断线", "gpt-6-astra", "medium")

    def test_cancel_sends_interrupt_and_waits_for_interrupted_completion(self):
        server = self.make_server(
            """
            request = recv()
            assert request['method'] == 'thread/start'
            respond(request, {'thread': {'id': 'thr-cancel'}})
            request = recv()
            assert request['method'] == 'turn/start'
            respond(request, {'turn': {'id': 'turn-cancel', 'status': 'inProgress'}})
            request = recv()
            assert request['method'] == 'turn/interrupt'
            assert request['params'] == {'threadId': 'thr-cancel', 'turnId': 'turn-cancel'}
            send({'method': 'turn/completed', 'params': {'threadId': 'thr-cancel', 'turn': {'id': 'turn-cancel', 'status': 'interrupted'}}})
            respond(request, {})
            """
        )

        result = server.run_turn("取消", "gpt-6-astra", "medium", cancelled=lambda: True)

        self.assertEqual(result["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()

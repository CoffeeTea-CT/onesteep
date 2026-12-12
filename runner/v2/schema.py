"""v2 表结构、状态与本机会话定位规则。"""
from contextlib import closing
from enum import Enum
import os
from pathlib import Path
import re
import sqlite3


class TaskStatus(str, Enum):
    RECEIVED = 'received'
    COLLECTING = 'collecting'
    MATERIAL_READY = 'material_ready'
    MATERIAL_PARTIAL = 'material_partial'
    DISPATCHED = 'dispatched'
    RUNNING = 'running'
    WAITING_USER = 'waiting_user'
    DELIVERED = 'delivered'
    COMPLETED = 'completed'
    INTERRUPTED = 'interrupted'
    FAILED = 'failed'
    CANCELLED = 'cancelled'
    LEGACY_READONLY = 'legacy_readonly'


STATUS_LABELS = dict(zip(TaskStatus, (
    '收到消息', '材料整理中', '材料就绪', '材料部分就绪', '已派发',
    '处理中', '等你决定', '结果已送达', '已完成', '中断待核',
    '异常需处理', '已取消', '旧版记录',
)))
TRUTH_KINDS = {'fact', 'agent_reported', 'inferred'}
TERMINAL_TASK_STATES = {'delivered', 'completed', 'failed', 'cancelled', 'legacy_readonly'}

DDL = '''
CREATE TABLE IF NOT EXISTS v2_messages(
    message_id TEXT PRIMARY KEY, account TEXT, app_id TEXT, chat_id TEXT,
    sender_id TEXT, sender_type TEXT, parent_id TEXT, root_id TEXT, thread_id TEXT,
    msg_type TEXT, raw_json TEXT NOT NULL, text_plain TEXT, sent_at TEXT,
    received_at TEXT NOT NULL, linked_task_id TEXT, link_rule TEXT, link_reason TEXT
);
CREATE TABLE IF NOT EXISTS v2_materials(
    id TEXT PRIMARY KEY, task_id TEXT, message_id TEXT NOT NULL, item_index INTEGER NOT NULL,
    kind TEXT NOT NULL, source_account TEXT, title TEXT, text_content TEXT, file_key TEXT,
    local_path TEXT, mime_type TEXT, size_bytes INTEGER, sha256 TEXT, status TEXT NOT NULL,
    error_reason TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS v2_material_bundles(
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL,
    readiness TEXT NOT NULL, summary TEXT NOT NULL, items_json TEXT NOT NULL, source_account TEXT,
    created_at TEXT NOT NULL, UNIQUE(task_id, version)
);
CREATE TABLE IF NOT EXISTS v2_tasks(
    id TEXT PRIMARY KEY, title TEXT NOT NULL, title_source TEXT NOT NULL, workspace TEXT NOT NULL,
    workflow_id TEXT NOT NULL, entry_type TEXT NOT NULL, owner TEXT NOT NULL, owner_source TEXT NOT NULL,
    status TEXT NOT NULL, status_detail TEXT NOT NULL, needs_user INTEGER NOT NULL DEFAULT 0,
    needs_user_summary TEXT, dual_plan INTEGER NOT NULL DEFAULT 0, dual_plan_source TEXT,
    latest_bundle_version INTEGER NOT NULL DEFAULT 0, routing_json TEXT NOT NULL,
    config_snapshot_json TEXT NOT NULL, decision_record_json TEXT, result_summary TEXT, result_text TEXT,
    delivery_receipt_json TEXT, origin_chat_id TEXT, origin_message_id TEXT, origin_account TEXT,
    origin_conversation_id TEXT, legacy_readonly INTEGER NOT NULL DEFAULT 0, legacy_body_json TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_activity_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS v2_nodes(
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, parent_node_id TEXT, node_key TEXT NOT NULL,
    seq INTEGER NOT NULL, title TEXT NOT NULL, role TEXT NOT NULL, actor TEXT NOT NULL, tool TEXT NOT NULL,
    tier TEXT, sandbox TEXT, status TEXT NOT NULL, status_truth TEXT NOT NULL, progress_text TEXT,
    model_configured TEXT, effort_configured TEXT, model_confirmed TEXT, effort_confirmed TEXT,
    service_tier_confirmed TEXT, session_id TEXT, external_call_id TEXT, brief_hash TEXT, bundle_version INTEGER,
    read_files_json TEXT, output_summary TEXT, output_text TEXT, artifacts_json TEXT, pid INTEGER,
    exit_code INTEGER, error_text TEXT, started_at TEXT, ended_at TEXT, updated_at TEXT NOT NULL,
    execution_attempt INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS v2_sessions(
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, node_id TEXT, tool TEXT NOT NULL, session_id TEXT NOT NULL,
    cwd TEXT, transcript_path TEXT, jump_kind TEXT NOT NULL, jump_target TEXT, jump_label TEXT NOT NULL,
    state TEXT NOT NULL, pid INTEGER, model_confirmed TEXT, effort_confirmed TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(tool, session_id)
);
CREATE TABLE IF NOT EXISTS v2_questions(
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, node_id TEXT, session_id TEXT, prompt_text TEXT NOT NULL,
    options_json TEXT, kind TEXT NOT NULL, feishu_message_id TEXT, chat_id TEXT, status TEXT NOT NULL,
    answer_text TEXT, answer_message_id TEXT, answered_at TEXT, version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS v2_actions(
    idempotency_key TEXT PRIMARY KEY, task_id TEXT NOT NULL, node_id TEXT NOT NULL, assigned_actor TEXT NOT NULL,
    action_type TEXT NOT NULL, payload_hash TEXT NOT NULL, payload_json TEXT NOT NULL, lease_owner TEXT,
    status TEXT NOT NULL, result_json TEXT, error_text TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS v2_outbox(
    idempotency_key TEXT PRIMARY KEY, task_id TEXT, question_id TEXT, kind TEXT NOT NULL, account TEXT NOT NULL,
    chat_id TEXT NOT NULL, reply_to_message_id TEXT, reply_in_thread INTEGER NOT NULL DEFAULT 1,
    text_body TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    platform_message_id TEXT, error_text TEXT, next_retry_at TEXT, created_at TEXT NOT NULL,
    sent_at TEXT, delivered_at TEXT
);
CREATE TABLE IF NOT EXISTS v2_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, node_id TEXT, event_type TEXT NOT NULL,
    truth_kind TEXT NOT NULL, summary TEXT NOT NULL, detail_json TEXT, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS v2_requests(
    kind TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(kind,id)
);
CREATE INDEX IF NOT EXISTS v2_task_activity ON v2_tasks(last_activity_at DESC);
CREATE INDEX IF NOT EXISTS v2_task_conversation ON v2_tasks(origin_conversation_id, status);
CREATE INDEX IF NOT EXISTS v2_message_task ON v2_messages(linked_task_id);
CREATE INDEX IF NOT EXISTS v2_material_task ON v2_materials(task_id, message_id, item_index);
CREATE INDEX IF NOT EXISTS v2_node_task ON v2_nodes(task_id, seq);
CREATE INDEX IF NOT EXISTS v2_node_status ON v2_nodes(status);
CREATE INDEX IF NOT EXISTS v2_session_task ON v2_sessions(task_id, node_id);
CREATE INDEX IF NOT EXISTS v2_question_task ON v2_questions(task_id, status);
CREATE INDEX IF NOT EXISTS v2_action_task ON v2_actions(task_id, status);
CREATE INDEX IF NOT EXISTS v2_outbox_retry ON v2_outbox(status, next_retry_at);
CREATE INDEX IF NOT EXISTS v2_event_task ON v2_events(task_id, id);
CREATE INDEX IF NOT EXISTS v2_outbox_task_result ON v2_outbox(task_id, created_at DESC) WHERE kind='result';
'''


def session_uuid(value):
    return isinstance(value, str) and re.fullmatch(
        r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', value
    ) is not None


def _existing(path):
    if not path:
        return None
    try:
        value = Path(path).expanduser().resolve()
        return str(value) if value.is_file() else None
    except (OSError, RuntimeError, ValueError):
        return None


def codex_directory(home=None):
    current = Path.home().resolve()
    home = Path(home).resolve() if home is not None else current
    override = os.environ.get('CODEX_HOME') if home == current else None
    return (Path(override).expanduser() if override else home / '.codex').resolve()


def _codex_thread(home, session_id):
    codex = codex_directory(home)
    db = codex / 'state_5.sqlite'
    row = None
    if db.is_file():
        try:
            with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=0.25)) as conn:
                row = conn.execute('SELECT rollout_path FROM threads WHERE id=?', (session_id,)).fetchone()
        except sqlite3.Error:
            pass
    rollout = _existing(row[0]) if row else None
    if rollout and not Path(rollout).is_relative_to(codex):
        rollout = None
    if not rollout:
        rollout = next((str(p.resolve()) for p in sorted((codex / 'sessions').rglob(
            f'rollout-*-{session_id}.jsonl')) if p.is_file() and p.resolve().is_relative_to(codex)), None)
    return row is not None or rollout is not None, rollout


def resolve_session_jump(tool, session_id, state, cwd=None, transcript_path=None):
    home = Path.home()
    recorded = _existing(transcript_path)
    valid_id = session_uuid(session_id)
    if tool == 'codex' and valid_id:
        found, rollout = _codex_thread(home, session_id)
        if found:
            return dict(can_open_origin=True, jump_kind='codex_deeplink',
                        jump_target=f'codex://threads/{session_id}', jump_label='打开原会话',
                        fallback_cli=f'codex resume {session_id}', transcript_path=rollout or recorded)
    elif tool == 'claude_code' and valid_id:
        projects = home / '.claude/projects'
        auto = next((str(p.resolve()) for p in sorted(projects.glob(f'*/{session_id}.jsonl'))
                     if p.is_file() and p.resolve().is_relative_to(projects.resolve())), None)
        official = recorded if (recorded and Path(recorded).name == f'{session_id}.jsonl'
                                and Path(recorded).is_relative_to(projects.resolve())
                                and len(Path(recorded).relative_to(projects.resolve()).parts) == 2) else auto
        if official and state not in {'running', 'starting'}:
            return dict(can_open_origin=True, jump_kind='claude_terminal_resume',
                        jump_target=session_id, jump_label='打开原会话', cwd=cwd, transcript_path=official)
        recorded = official or recorded
    elif tool == 'antigravity' and valid_id:
        recorded = recorded or next((
            found for base in ('antigravity', 'antigravity-cli', 'antigravity-ide')
            if (found := _existing(home / '.gemini' / base / 'brain' / session_id /
                                   '.system_generated/logs/transcript.jsonl'))
        ), None)
        if recorded and state not in {'running', 'starting'}:
            cli = Path(recorded).is_relative_to(home / '.gemini/antigravity-cli')
            return dict(can_open_origin=True, jump_kind='antigravity_terminal_resume' if cli else 'antigravity_ide',
                        jump_target=session_id, jump_label='打开原会话', cwd=cwd, transcript_path=recorded)
    elif tool == 'dsh':
        from .dsh_sessions import dsh_session_path
        native = dsh_session_path(session_id, home)
        if native and state not in {'running', 'starting', 'queued'}:
            return dict(can_open_origin=True, jump_kind='dsh_app_session',
                        jump_target=session_id, jump_label='打开原会话', cwd=cwd, transcript_path=str(native))
        recorded = str(native) if native else recorded
    if recorded:
        return dict(can_open_origin=False, jump_kind='transcript',
                    jump_target=recorded, jump_label='查看执行记录')
    return dict(can_open_origin=False, jump_kind='none', jump_label='暂无执行记录')


FEISHU_COLUMNS = {
    'v2_messages': ('processed_at TEXT', 'upper_message_id TEXT',),
    'v2_tasks': ('collect_until TEXT', 'collect_window_seconds INTEGER', 'dispatched_at TEXT', 'delivered_at TEXT'),
    'v2_outbox': ('attempt_started_at TEXT',),
}

FEISHU_DDL = '''
CREATE TABLE IF NOT EXISTS v2_feishu_disambiguations(
    message_id TEXT PRIMARY KEY, account TEXT NOT NULL, chat_id TEXT NOT NULL,
    candidates_json TEXT NOT NULL, outbox_key TEXT NOT NULL,
    selected_task_id TEXT, resolved_at TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS v2_feishu_pending ON v2_messages(account,chat_id,processed_at,sent_at);
CREATE INDEX IF NOT EXISTS v2_feishu_tasks ON v2_tasks(origin_account,origin_chat_id,status);
CREATE INDEX IF NOT EXISTS v2_feishu_question_mid ON v2_questions(feishu_message_id);
CREATE INDEX IF NOT EXISTS v2_feishu_outbox_mid ON v2_outbox(platform_message_id);
CREATE INDEX IF NOT EXISTS v2_feishu_clarifications
    ON v2_feishu_disambiguations(account,chat_id,resolved_at);
'''

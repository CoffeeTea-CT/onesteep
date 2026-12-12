"""把已验证的原生表单问题关联至发起窗口、原生会话和活动轮次。"""

from functools import lru_cache
from pathlib import Path
import shutil
import subprocess
from threading import RLock, Timer
from uuid import uuid4

from ..util import RunnerError, safe_text
from .schema import session_uuid


_METHODS = ('item/tool/requestUserInput', 'tool/requestUserInput')
_APPROVALS = {
    'item/commandExecution/requestApproval': ('批准执行命令', 'command'),
    'item/fileChange/requestApproval': ('批准文件修改', 'grantRoot'),
}


def _approval_data(method, params):
    title, detail_key = _APPROVALS[method]
    available = params.get('availableDecisions')
    decisions = ['accept', 'decline'] if available is None else [
        decision for decision in ('accept', 'decline') if isinstance(available, list) and decision in available]
    if decisions != ['accept', 'decline']:
        return None
    detail = '\n'.join(safe_text(params.get(key))[:1000] for key in (detail_key, 'reason')).strip()
    return _question_data([dict(id='approval', header=title, question=detail or title,
                                options=[dict(label='允许这一次'), dict(label='拒绝')])])

@lru_cache(maxsize=16)
def _codex_supports_default_question_input(binary, stamp):
    try:
        completed = subprocess.run([binary, 'features', 'list'], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=3, check=True, text=True)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return False
    return any(line.split()[:1] == ['default_mode_request_user_input'] for line in completed.stdout.splitlines())


def codex_question_flags(binary):
    path = Path(shutil.which(binary) or binary)
    try:
        found = path.resolve(strict=True)
        stamp = found.stat().st_mtime_ns
    except OSError:
        return ()
    return ('--enable', 'default_mode_request_user_input') if _codex_supports_default_question_input(str(found), stamp) else ()



def _question_data(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        return None
    questions, wire_labels, seen = [], {}, set()
    for question in value:
        if not isinstance(question, dict) or question.get('isSecret') is True:
            return None
        key, text = question.get('id'), question.get('question')
        if not isinstance(key, str) or not 1 <= len(key) <= 160 or key in seen:
            return None
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            return None
        seen.add(key)
        options = question.get('options')
        if options is None:
            options = []
        if not isinstance(options, list) or len(options) > 20:
            return None
        items, labels = [], []
        for index, option in enumerate(options):
            if not isinstance(option, dict):
                return None
            label = option.get('label')
            if not isinstance(label, str) or not label.strip() or len(label) > 1000:
                return None
            items.append(dict(index=index, label=safe_text(label), description=safe_text(option.get('description'))[:1500]))
            labels.append(label)
        questions.append(dict(id=key, header=safe_text(question.get('header'))[:180], prompt=safe_text(text),
                              options=items, custom=not items or question.get('isOther') is True))
        wire_labels[key] = labels
    return questions, wire_labels


class DirectQuestions:
    def __init__(self, chat, timeout=300):
        self.chat = chat
        self.timeout = timeout
        self.lock = RLock()

    @staticmethod
    def _refresh_pending(job):
        records = job.get('direct_questions', {})
        first = next((record for record in records.values() if record['blocking']), next(iter(records.values()), None))
        if first:
            job['pending_question'] = {'request_id': first['request_id'], 'blocking': first['blocking']}
        else:
            job.pop('pending_question', None)

    def offer(self, job, method, params, wire_id, respond):
        is_approval = method in _APPROVALS and job.get('permission_mode') == 'follow_native'
        if method not in _METHODS and not is_approval:
            return False
        cards = _approval_data(method, params) if is_approval else _question_data(params.get('questions'))
        fallback = {'decision': 'decline'} if is_approval else {'answers': {}}
        accepted = None
        blocking = True if is_approval else params.get('isBlocking')
        if blocking is None and method == 'tool/requestUserInput':
            blocking = True
        if (cards and type(wire_id) in (str, int) and type(blocking) is bool and
                isinstance(params.get('itemId'), str) and params['itemId']):
            with self.lock:
                with self.chat.lock:
                    active = self.chat.jobs.get(job['id']) is job and not job['cancel'].is_set()
                    turn_id = job.get('question_turn_id') or job.get('turn_id')
                    if (active and job.get('agent') == 'codex' and session_uuid(job.get('window_scope')) and
                            params.get('threadId') == job.get('thread_id') and params.get('turnId') == turn_id and
                            turn_id and self.chat._steer_workspace_valid(job)):
                        wire_ids = job.setdefault('question_wire_ids', set())
                        records = job.setdefault('direct_questions', {})
                        if wire_id in wire_ids:
                            return True
                        wire_ids.add(wire_id)
                        if len(records) < 10:
                            request_id = str(uuid4())
                            public = dict(request_id=request_id, thread_id=job['thread_id'], turn_id=turn_id,
                                          blocking=blocking, questions=cards[0])
                            timer = Timer(self.timeout, self._expire, args=(job, request_id))
                            timer.daemon = True
                            accepted = dict(public, wire_id=wire_id, labels=cards[1], respond=respond, timer=timer,
                                            fallback=fallback, is_approval=is_approval)
                            records[request_id] = accepted
                            self._refresh_pending(job)
                if accepted:
                    self.chat._emit(job, 'question', **{key: value for key, value in public.items() if key != 'questions'})
                    timer.start()
                    return True
        # 非法、超量或已失去原窗口的请求按原生空答案收口。
        respond(fallback)
        return True

    def blocking(self, job):
        with self.chat.lock:
            return any(record['blocking'] for record in job.get('direct_questions', {}).values())

    def _finish(self, job, request_id, reason, result=None):
        with self.lock:
            with self.chat.lock:
                record = job.get('direct_questions', {}).pop(request_id, None)
                if record:
                    self._refresh_pending(job)
            if not record:
                return False
            record['timer'].cancel()
            if reason in ('expired', 'cancelled'):
                result = record['fallback']
            if result is not None:
                try:
                    record['respond'](result)
                except Exception:
                    reason = 'closed'
            self.chat._emit(job, 'question_resolved', request_id=request_id, thread_id=record['thread_id'], state=reason)
            return reason

    def _expire(self, job, request_id):
        self._finish(job, request_id, 'expired')

    def native_resolved(self, job, params):
        if params.get('threadId') != job.get('thread_id'):
            return
        with self.lock:
            with self.chat.lock:
                request = next((record['request_id'] for record in job.get('direct_questions', {}).values()
                                if record['wire_id'] == params.get('requestId')), None)
            if request:
                self._finish(job, request, 'resolved')

    def close(self, job, *, cancel=False):
        with self.lock:
            with self.chat.lock:
                requests = list(job.get('direct_questions', {}))
            for request_id in requests:
                self._finish(job, request_id, 'cancelled' if cancel else 'closed')

    @staticmethod
    def _answer_data(record, answers):
        questions = record['questions']
        if not isinstance(answers, dict) or set(answers) != {question['id'] for question in questions}:
            raise RunnerError('请逐题完成当前问题')
        result = {}
        for question in questions:
            key = question['id']
            item = answers[key]
            if not isinstance(item, dict) or set(item) not in ({'option'}, {'text'}):
                raise RunnerError('回答类型或选项无效')
            if 'option' in item:
                index = item['option']
                if type(index) is not int or not 0 <= index < len(record['labels'][key]):
                    raise RunnerError('选项不在原生问题的候选范围内')
                text = record['labels'][key][index]
            else:
                text = item['text']
                if not question['custom'] or not isinstance(text, str) or not text.strip() or len(text) > 4000:
                    raise RunnerError('当前问题的补充回答无效')
            result[key] = {'answers': [text]}
        if record.get('is_approval'):
            return {'decision': ('accept' if result['approval']['answers'] == ['允许这一次'] else 'decline')}
        return {'answers': result}

    def _scoped_record(self, body, scope):
        run_id, request_id, thread_id = (body.get(key) for key in ('run_id', 'request_id', 'thread_id'))
        if not session_uuid(scope) or not session_uuid(request_id) or not isinstance(run_id, str) or not isinstance(thread_id, str):
            raise RunnerError('需要有效的原窗口和问题标识')
        job = self.chat.jobs.get(run_id)
        if (not job or job.get('window_scope') != scope or job.get('thread_id') != thread_id or
                job['cancel'].is_set() or job.get('done') or not self.chat._steer_workspace_valid(job)):
            raise RunnerError('只可在原窗口处理当前会话仍待处理的问题')
        record = job.get('direct_questions', {}).get(request_id)
        if not record:
            raise RunnerError('这个问题已处理或已过期')
        if record['turn_id'] != (job.get('question_turn_id') or job.get('turn_id')):
            raise RunnerError('原生运行轮次已变化')
        return job, record

    def read(self, body, scope):
        with self.lock, self.chat.lock:
            job, record = self._scoped_record(body, scope)
            return dict(run_id=job['id'], **{key: record[key] for key in
                        ('request_id', 'thread_id', 'turn_id', 'blocking', 'questions')})

    def answer(self, body, scope):
        with self.lock:
            with self.chat.lock:
                job, record = self._scoped_record(body, scope)
                result = self._answer_data(record, body.get('answers'))
            if self._finish(job, record['request_id'], 'answered', result) != 'answered':
                raise RunnerError('原生会话已关闭，无法送达本次答复')
            return dict(answered=True, run_id=job['id'], request_id=record['request_id'], thread_id=record['thread_id'])

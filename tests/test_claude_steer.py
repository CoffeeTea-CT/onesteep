"""Claude Code 原生插话在结束前吸收后，恢复到原会话轮次。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from runner.v2.direct_chat import claude_turns


class ClaudeSteerHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / f'{uuid4()}.jsonl'
        self.session_id = self.path.stem

    def write_rows(self, rows):
        self.path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')

    def test_absorbed_queued_command_is_a_supplement_on_the_original_turn(self):
        supplement = '工具执行时补充：处理完成后列出验证结果。'
        rows = [
            {'type':'user', 'uuid':'user-1', 'sessionId':self.session_id,
             'message':{'role':'user','content':'原始问题'}},
            {'type':'assistant', 'uuid':'assistant-tool', 'sessionId':self.session_id,
             'message':{'id':'message-1','role':'assistant','model':'mock','content':[
                 {'type':'tool_use','id':'tool-1','name':'Bash','input':{'command':'sleep 1'}}]}},
            {'type':'user', 'uuid':'tool-result', 'parentUuid':'assistant-tool', 'sessionId':self.session_id,
             'message':{'role':'user','content':[{'type':'tool_result','tool_use_id':'tool-1','content':'done'}]}},
            {'type':'queue-operation', 'operation':'remove', 'reason':'absorbed_mid_turn',
             'commandUuid':'command-1','sessionId':self.session_id,'content':supplement},
            {'type':'attachment', 'uuid':'queued-attachment', 'parentUuid':'tool-result',
             'sessionId':self.session_id, 'attachment':{'type':'queued_command',
                 'source_uuid':'command-1','hostsOwnTurn':True,
                 'prompt':[{'type':'text','text':supplement}]}},
            {'type':'assistant', 'uuid':'assistant-final', 'parentUuid':'tool-result',
             'sessionId':self.session_id,
             'message':{'id':'message-2','role':'assistant','model':'mock','content':[
                 {'type':'text','text':'验证完成。'}]}},
        ]
        self.write_rows(rows)

        turns = claude_turns(self.path)

        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]['text'], '原始问题')
        self.assertEqual(turns[0]['supplements'], [supplement])
        self.assertEqual(turns[0]['reply'], '验证完成。')
        self.assertEqual(turns[0]['steps'][0]['label'], 'Bash')

    def test_queued_or_cross_session_input_is_not_restored_as_absorbed(self):
        queued = '尚未吸收的补充。'
        rows = [
            {'type':'user','uuid':'user-1','sessionId':self.session_id,
             'message':{'role':'user','content':'原始问题'}},
            {'type':'user','uuid':'tool-result','sessionId':self.session_id,
             'message':{'role':'user','content':[{'type':'tool_result','tool_use_id':'tool-1','content':'done'}]}},
            {'type':'queue-operation','operation':'remove','reason':'turn_complete',
             'commandUuid':'command-1','sessionId':self.session_id,'content':queued},
            {'type':'attachment','uuid':'queued-attachment','parentUuid':'tool-result',
             'sessionId':self.session_id,'attachment':{'type':'queued_command','source_uuid':'command-1',
                 'hostsOwnTurn':True,'prompt':[{'type':'text','text':queued}]}},
            {'type':'queue-operation','operation':'remove','reason':'absorbed_mid_turn',
             'commandUuid':'command-2','sessionId':'another-session','content':'另一个 session'},
            {'type':'attachment','uuid':'foreign-attachment','parentUuid':'tool-result',
             'sessionId':'another-session','attachment':{'type':'queued_command','source_uuid':'command-2',
                 'hostsOwnTurn':True,'prompt':[{'type':'text','text':'另一个 session'}]}},
        ]
        self.write_rows(rows)

        turns = claude_turns(self.path)

        self.assertEqual(len(turns), 1)
        self.assertNotIn('supplements', turns[0])


if __name__ == '__main__':
    unittest.main()

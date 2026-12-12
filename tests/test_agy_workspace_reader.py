import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import quote

from runner.v2 import agy_workspace_reader as service


class WorkspaceReaderTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / 'project'
        self.root.mkdir()
        self.notes = self.root / '材料'
        self.notes.mkdir()
        (self.notes / '说明.md').write_text('title\n已通过\nneedle here\nlast\n', encoding='utf-8')

    def test_lists_reads_and_searches_relative_paths(self):
        reader = service.WorkspaceReader(self.root)
        self.assertEqual(reader.execute({'operation': 'list'})['entries'], [
            {'name': '材料', 'kind': 'directory'},
        ])
        result = reader.execute(dict(operation='read', path='材料/说明.md', start_line=2, end_line=3))
        self.assertEqual((result['path'], result['start_line'], result['end_line'], result['text']),
                         ('材料/说明.md', 2, 3, '已通过\nneedle here'))
        matches = reader.execute(dict(operation='search', path='材料', query='NEEDLE'))['matches']
        self.assertEqual(matches, [dict(path='材料/说明.md', line=3, text='needle here', truncated=False)])
        self.assertEqual(reader.execute(dict(operation='search', path='材料/说明.md', query='.*'))['matches'], [])

    def test_filters_protected_links_nested_bindings_and_special_files(self):
        outside = self.base / 'outside'
        outside.mkdir()
        marker = 'SYNTHETIC_PRIVATE_SENTINEL'
        (outside / 'note.txt').write_text(marker, encoding='utf-8')
        vault = self.root / 'vault'
        vault.mkdir()
        (vault / 'note.txt').write_text(marker, encoding='utf-8')
        for path in ('.ssh', '.gemini', '.agent/private', '.docker'):
            private = self.root / path
            private.mkdir(parents=True)
            (private / 'note.txt').write_text(marker, encoding='utf-8')
        for name in ('.env.local', 'mcp_config.json', 'private.P12', 'access_token.txt'):
            (self.root / name).write_text(marker, encoding='utf-8')
        (self.root / 'link.txt').symlink_to(outside / 'note.txt')
        (self.root / 'linkdir').symlink_to(outside, target_is_directory=True)
        os.link(outside / 'note.txt', self.root / 'hard.txt')
        os.mkfifo(self.root / 'pipe')
        reader = service.WorkspaceReader(self.root, (vault, self.root / 'missing'))

        listed = reader.execute(dict(operation='list'))['entries']
        self.assertEqual({entry['name'] for entry in listed}, {'材料', '.agent'})
        self.assertEqual(reader.execute(dict(operation='list', path='.agent'))['entries'], [])
        self.assertEqual(reader.execute(dict(operation='search', query=marker))['matches'], [])
        for path in ('link.txt', 'linkdir/note.txt', 'hard.txt', 'pipe', 'vault/note.txt',
                     'VAULT/note.txt', 'missing/note.txt', '.ssh/note.txt', '.gemini/note.txt',
                     '.agent/private/note.txt', '.docker/note.txt', 'mcp_config.json',
                     '.env.local', 'private.P12', 'access_token.txt'):
            with self.subTest(path=path), self.assertRaises(service.ReadError):
                reader.execute(dict(operation='read', path=path))

        # The leased scope must not follow the same excluded directory after a rename.
        vault.rename(self.root / 'renamed')
        with self.assertRaises(service.ReadError):
            reader.execute(dict(operation='read', path='renamed/note.txt'))
        self.assertNotIn('renamed', {entry['name'] for entry in reader.execute(dict(operation='list'))['entries']})

    def test_keeps_sensitive_policy_when_root_is_inside_special_parent(self):
        agent = self.root / '.agent'
        private = agent / 'private'
        private.mkdir(parents=True)
        (private / 'note.txt').write_text('synthetic hidden content', encoding='utf-8')
        reader = service.WorkspaceReader(agent)
        self.assertEqual(reader.execute(dict(operation='list'))['entries'], [])
        with self.assertRaises(service.ReadError):
            reader.execute(dict(operation='read', path='private/note.txt'))

    def test_exclusion_uses_metadata_without_opening_the_excluded_directory(self):
        nested = self.root / 'division' / 'excluded'
        nested.mkdir(parents=True)
        (nested / 'fixture.txt').write_text('synthetic excluded file', encoding='utf-8')
        original_open = os.open

        def restricted_open(path, flags, *args, **kwargs):
            if path == nested.name:
                raise PermissionError('synthetic sandbox directory open refusal')
            return original_open(path, flags, *args, **kwargs)

        with patch.object(service.os, 'open', side_effect=restricted_open):
            reader = service.WorkspaceReader(self.root, (nested,))
        self.assertIn(service._identity(nested.stat()), reader.excluded_ids)
        nested.rename(self.root / 'renamed')
        with self.assertRaises(service.ReadError):
            reader.execute(dict(operation='read', path='renamed/fixture.txt'))

    def test_exclusion_preserves_path_boundary_when_metadata_is_denied(self):
        nested = self.root / 'nested'
        nested.mkdir()
        (nested / 'fixture.txt').write_text('synthetic excluded file', encoding='utf-8')
        original_stat = os.stat

        def restricted_stat(path, *args, **kwargs):
            if path == nested.name and kwargs.get('dir_fd') is not None:
                raise PermissionError('synthetic sandbox metadata refusal')
            return original_stat(path, *args, **kwargs)

        with patch.object(service.os, 'stat', side_effect=restricted_stat):
            reader = service.WorkspaceReader(self.root, (nested,))
            self.assertFalse(reader.excluded_ids)
            result = reader.execute(dict(operation='list'))
            self.assertEqual({entry['name'] for entry in result['entries']}, {'材料'})
            self.assertEqual(reader.execute(dict(operation='search', query='excluded file'))['matches'], [])
            with self.assertRaisesRegex(service.ReadError, 'another workspace'):
                reader.execute(dict(operation='read', path='nested/fixture.txt'))

    def test_portable_reader_checks_nested_workspace_markers_on_access(self):
        parent_config = self.root / '.steep'
        parent_config.mkdir()
        (parent_config / 'collaboration.json').write_text('{}')
        reader = service.WorkspaceReader(self.root, portable_boundaries=True)
        team = self.root / 'team'
        for name in ('nested', 'linked-marker', 'linked-config', 'no-marker'):
            project = team / name
            project.mkdir(parents=True)
            (project / 'note.txt').write_text('portable-sentinel')
        (team / 'nested/.steep').mkdir()
        (team / 'nested/.steep/collaboration.json').write_text('malformed-marker')
        (team / 'linked-marker/.steep').mkdir()
        (team / 'linked-marker/.steep/collaboration.json').symlink_to(self.base / 'missing')
        (team / 'linked-config/.steep').symlink_to(parent_config, target_is_directory=True)
        (team / 'no-marker/.steep').mkdir()
        (team / 'no-marker/.steep/README.md').write_text('no configuration yet')

        self.assertEqual(reader.execute(dict(operation='list', path='team'))['entries'],
                         [dict(name='no-marker', kind='directory')])
        self.assertEqual([match['path'] for match in reader.execute(
            dict(operation='search', query='portable-sentinel'))['matches']], ['team/no-marker/note.txt'])
        for name in ('nested', 'linked-marker', 'linked-config'):
            path = 'team/' + name
            for args in (dict(operation='list', path=path), dict(operation='read', path=path + '/note.txt'),
                         dict(operation='search', path=path, query='portable-sentinel')):
                with self.subTest(args=args), self.assertRaises(service.ReadError):
                    reader.execute(args)

        managed = service.WorkspaceReader(self.root)
        self.assertEqual(managed.execute(dict(operation='read', path='team/nested/note.txt'))['text'],
                         'portable-sentinel')

    def test_native_markdown_boundaries_apply_to_portable_reader_and_startup(self):
        team = self.root / 'team'
        cases = {'nested': '.agent/rules/model-collaboration.md',
                 'linked-rule': '.agent/rules/model-collaboration.md',
                 'linked-rules': '.agent/rules', 'linked-agent': '.agent',
                 'ordinary': '.agent/rules/README.md'}
        for name, relative in cases.items():
            project = team / name
            marker = project / relative
            marker.parent.mkdir(parents=True)
            (project / 'note.txt').write_text('portable-native-sentinel')
            if name.startswith('linked'):
                marker.symlink_to(self.base / 'missing')
            else:
                marker.write_text('# Rules\n')

        reader = service.WorkspaceReader(self.root, portable_boundaries=True)
        self.assertEqual(reader.execute(dict(operation='list', path='team'))['entries'],
                         [dict(name='ordinary', kind='directory')])
        self.assertEqual([match['path'] for match in reader.execute(
            dict(operation='search', query='portable-native-sentinel'))['matches']], ['team/ordinary/note.txt'])
        service.check_portable_scope(self.root, team / 'ordinary')
        for name in cases.keys() - {'ordinary'}:
            with self.subTest(project=name):
                with self.assertRaises(service.ReadError):
                    reader.execute(dict(operation='read', path=f'team/{name}/note.txt'))
                with self.assertRaises(service.ReadError):
                    service.check_portable_scope(self.root, team / name)

    def test_rejects_ambiguous_paths_and_invalid_arguments(self):
        reader = service.WorkspaceReader(self.root)
        for path in ('/etc/hosts', '../outside', '材料/../材料/说明.md', '材料//说明.md',
                     '材料/./说明.md', '~/.profile', 'file:///x', 'C:\\x', 'x\0y', 'x\ny',
                     '.'.join(['a'] * 600), '/'.join(['a'] * (service.MAX_DEPTH + 1))):
            with self.subTest(path=path), self.assertRaises(service.ReadError):
                reader.execute(dict(operation='read', path=path))
        for args in (dict(operation='write', path='n'), dict(operation='list', query='x'),
                     dict(operation='search', query=''), dict(operation='search', query='a\nb'),
                     dict(operation='search', query='a', start_line=2),
                     dict(operation='read', path='材料/说明.md', start_line=True),
                     dict(operation='read', path='材料/说明.md', start_line=2, end_line=1),
                     dict(operation='read', path='材料/说明.md', command='anything')):
            with self.subTest(args=args), self.assertRaises(service.ReadError):
                reader.execute(args)

    def test_enforces_text_read_scan_and_result_limits(self):
        reader = service.WorkspaceReader(self.root)
        (self.root / 'big.txt').write_bytes(b'x' * (service.MAX_FILE_BYTES + 1))
        (self.root / 'binary.bin').write_bytes(b'header\x00bytes')
        (self.root / 'long.txt').write_text('x\n' * (service.MAX_LINES + 20), encoding='utf-8')
        (self.root / 'many.txt').write_text('needle\n' * (service.MAX_MATCHES + 20), encoding='utf-8')
        (self.root / 'wide.txt').write_text('汉' * service.MAX_TEXT_BYTES, encoding='utf-8')
        for name in ('big.txt', 'binary.bin'):
            with self.subTest(name=name), self.assertRaises(service.ReadError):
                reader.execute(dict(operation='read', path=name))
        result = reader.execute(dict(operation='read', path='long.txt'))
        self.assertEqual(result['end_line'], service.MAX_LINES)
        self.assertTrue(result['truncated'])
        self.assertLessEqual(len(reader.execute(dict(operation='read', path='wide.txt'))['text'].encode('utf-8')),
                             service.MAX_TEXT_BYTES)
        result = reader.execute(dict(operation='search', path='many.txt', query='needle'))
        self.assertEqual(len(result['matches']), service.MAX_MATCHES)
        self.assertTrue(result['truncated'])

        for index in range(5):
            (self.root / f'{index}.bin').write_bytes(b'\0' * service.MAX_FILE_BYTES)
        with patch.object(service.os, 'read', wraps=os.read) as read:
            result = reader.execute(dict(operation='search', query='no match'))
        self.assertTrue(result['truncated'])
        self.assertLessEqual(sum(len_ for _, len_ in (args for args, _ in read.call_args_list)),
                             service.MAX_SEARCH_BYTES)
        with patch.object(service, 'MAX_SCAN_ENTRIES', 2):
            self.assertTrue(reader.execute(dict(operation='list'))['truncated'])

    def test_refuses_replaced_root_and_swap_to_symlink_before_open(self):
        reader = service.WorkspaceReader(self.root)
        start = self.root / 'safe.txt'
        start.write_text('original fixture', encoding='utf-8')
        outside = self.base / 'instead.txt'
        outside.write_text('synthetic outside content', encoding='utf-8')
        original_open = os.open

        def swap(path, flags, *args, **kwargs):
            if path == start.name and kwargs.get('dir_fd') is not None:
                start.unlink()
                start.symlink_to(outside)
            return original_open(path, flags, *args, **kwargs)

        with patch.object(service.os, 'open', side_effect=swap), patch.object(service.os, 'read') as read:
            with self.assertRaises(service.ReadError):
                reader.execute(dict(operation='read', path=start.name))
            read.assert_not_called()
        self.root.rename(self.base / 'old')
        self.root.mkdir()
        with self.assertRaisesRegex(service.ReadError, 'workspace directory changed'):
            reader.execute(dict(operation='list'))

    @staticmethod
    def request(method, request_id=None, **params):
        payload = dict(jsonrpc='2.0', method=method, params=params)
        if request_id is not None:
            payload['id'] = request_id
        return json.dumps(payload).encode('ascii') + b'\n'

    def _start_stdio(self, messages, *, excludes=(), audit=None):
        home, work, tmp, codex = (self.base / name for name in ('home', 'work', 'tmp', 'codex'))
        for path in (home, work, tmp, codex):
            path.mkdir(exist_ok=True)
        (work / 'runner.py').write_text('raise RuntimeError("unexpected cwd import")', encoding='utf-8')
        init = [
            self.request('initialize', 1, protocolVersion='2025-03-26', capabilities={},
                         clientInfo=dict(name='fixture', version='1')),
            self.request('notifications/initialized'),
        ]
        argv = [sys.executable, '-I', '-B', str(Path(service.__file__).resolve()), str(self.root),
                *(arg for path in excludes for arg in ('--exclude', str(path)))]
        if audit is not None:
            argv.extend(('--audit', str(audit)))
        return subprocess.run(
            argv,
            input=b''.join([*init, *messages]), capture_output=True, cwd=work,
            env=dict(HOME=str(home), CFFIXED_USER_HOME=str(home), TMPDIR=str(tmp), CODEX_HOME=str(codex),
                     XDG_CONFIG_HOME=str(home), PATH=os.defpath, PYTHONPATH=str(work)),
            timeout=10,
        )

    def _stdio(self, messages, **options):
        completed = self._start_stdio(messages, **options)
        completed.check_returncode()
        self.assertEqual(completed.stderr, b'')
        return [json.loads(line) for line in completed.stdout.splitlines()]

    def test_isolated_stdio_negotiates_and_exposes_one_uri_tool_for_resources(self):
        message = self.request
        replies = self._stdio([
            message('ping', 2),
            message('tools/list', 'tools'),
            message('tools/call', 3, name='read_workspace', arguments=dict(operation='read', path='材料/说明.md')),
            message('tools/call', 4, name='unknown', arguments={'uri': 'ctworkspace://help'}),
            message('tools/call', 5, name='read_workspace', arguments={'uri': 'ctworkspace://read/../outside'}),
            message('tools/call', 6, name='read_workspace', arguments={'uri': 'ctworkspace://read/missing.txt'}),
            b'{"break"\n',
            b'x' * (service.MAX_REQUEST_BYTES + 100) + b'\n',
            message('ping', 7),
        ])
        self.assertEqual([row['id'] for row in replies], [1, 2, 'tools', 3, 4, 5, 6, None, None, 7])
        self.assertEqual(replies[0]['result']['protocolVersion'], '2025-03-26')
        self.assertEqual(replies[0]['result']['capabilities'], {'resources': {}, 'tools': {}})
        self.assertEqual(replies[1]['result'], {})
        tools = replies[2]['result']['tools']
        self.assertEqual([tool['name'] for tool in tools], ['read_workspace'])
        self.assertEqual(set(tools[0]['inputSchema']['properties']), {'uri'})
        self.assertFalse(tools[0]['inputSchema']['additionalProperties'])
        self.assertTrue(tools[0]['annotations']['readOnlyHint'])
        self.assertEqual([row['error']['code'] for row in replies[3:6]], [-32602, -32602, -32602])
        self.assertTrue(replies[6]['result']['isError'])
        self.assertEqual([row['error']['code'] for row in replies[7:9]], [-32700, -32700])
        self.assertEqual(replies[-1]['result'], {})

    def test_isolated_stdio_lists_reads_and_searches_mcp_resources(self):
        name = '含 空格+%.txt'
        (self.notes / name).write_text('first\n精确+A & B#\nthird\n', encoding='utf-8')
        path = quote('材料/' + name, safe='')
        query = quote('精确+A & B#', safe='')
        read_uri = f'ctworkspace://read/{path}?start_line=2&end_line=2'
        rows = self._stdio([
            self.request('resources/list', 2),
            self.request('resources/templates/list', 3),
            self.request('resources/read', 4, uri='ctworkspace://help'),
            self.request('resources/read', 5, uri='ctworkspace://list/.'),
            self.request('resources/read', 6, uri=read_uri),
            self.request('resources/read', 7, uri=f'ctworkspace://search/.?query={query}'),
            self.request('resources/read', 8, uri='ctworkspace://read/' + quote('材料/说明.md')),
        ])
        self.assertEqual([entry['uri'] for entry in rows[1]['result']['resources']], ['ctworkspace://help'])
        self.assertEqual([entry['uriTemplate'] for entry in rows[2]['result']['resourceTemplates']], [
            'ctworkspace://list/{path}', 'ctworkspace://read/{path}{?start_line,end_line}',
            'ctworkspace://search/{path}{?query}',
        ])
        resources = [row['result']['contents'][0] for row in rows[3:]]
        self.assertEqual(resources[0]['mimeType'], 'text/plain')
        self.assertIn('ctworkspace://list/.', resources[0]['text'])
        self.assertEqual(resources[2]['uri'], read_uri)
        self.assertTrue(all(resource['mimeType'] == 'application/json' for resource in resources[1:]))
        listed, read, searched, raw_path = (json.loads(resource['text']) for resource in resources[1:])
        self.assertEqual(listed, dict(path='.', entries=[dict(name='材料', kind='directory')], truncated=False))
        self.assertEqual((read['path'], read['text']), ('材料/' + name, '精确+A & B#'))
        self.assertEqual(searched['matches'], [
            dict(path='材料/' + name, line=2, text='精确+A & B#', truncated=False),
        ])
        self.assertEqual(raw_path['path'], '材料/说明.md')

    def test_isolated_stdio_resources_reject_invalid_uris_and_protected_paths(self):
        nested = self.root / 'nested'
        nested.mkdir()
        marker = 'SYNTHETIC_RESOURCE_MARKER'
        (nested / 'fixture.txt').write_text(marker, encoding='utf-8')
        (self.root / '.env').write_text(marker, encoding='utf-8')
        (self.root / 'symlink.txt').symlink_to(nested / 'fixture.txt')
        os.link(nested / 'fixture.txt', self.root / 'hardlink.txt')
        (self.root / 'large.txt').write_bytes(b'x' * (service.MAX_FILE_BYTES + 1))
        invalid = [
            'file:///any', 'ctworkspace://help/', 'ctworkspace://write/a',
            'ctworkspace://read:11/a', 'ctworkspace://user@read/a', 'ctworkspace://read/a#tag',
            'ctworkspace://read//absolute', 'ctworkspace://read/%2Fabsolute',
            'ctworkspace://read/%2e%2E%2Fa', 'ctworkspace://list/.%2f..',
            'ctworkspace://read/a%5C..%5Cb', 'ctworkspace://read/%GG', 'ctworkspace://read/%F2',
            'ctworkspace://read/a%00b', 'ctworkspace://read/材料', 'ctworkspace://read/a b',
            'ctworkspace://read/a?', 'ctworkspace://read/a?start_line=1&start_line=2',
            'ctworkspace://read/a?start_line=1&%73tart_line=2', 'ctworkspace://read/a?query=test',
            'ctworkspace://read/a?end_line=abc', 'ctworkspace://list/.?start_line=1',
            'ctworkspace://search/.', 'ctworkspace://search/.?query=', 'ctworkspace://search/.?query=a&query=b',
        ]
        unavailable = [
            'ctworkspace://read/.env', 'ctworkspace://read/nested%2Ffixture.txt',
            'ctworkspace://list/nested', 'ctworkspace://read/symlink.txt', 'ctworkspace://read/hardlink.txt',
            'ctworkspace://read/large.txt', 'ctworkspace://read/missing.txt',
        ]
        replies = self._stdio([
            *(self.request('resources/read', i, uri=uri) for i, uri in enumerate(invalid + unavailable, 2)),
            self.request('ping', 'alive'),
        ], excludes=(nested,))
        expected_codes = [-32602] * len(invalid) + [-32002] * len(unavailable)
        self.assertEqual([row['error']['code'] for row in replies[1:-1]], expected_codes)
        self.assertFalse(any('result' in row for row in replies[1:-1]))
        self.assertNotIn(marker, json.dumps(replies))
        self.assertEqual(replies[-1]['result'], {})

    def test_isolated_stdio_audits_successful_reads_only_to_the_host_file(self):
        audit = self.base / 'reads.jsonl'
        audit.write_text('"earlier.txt"\n', encoding='utf-8')
        audit.chmod(0o600)
        evidence = '材料/句\u2028号.md'
        (self.root / evidence).write_text('SYNTHETIC_FILE_MARKER', encoding='utf-8')
        other = self.base / 'not-authorized'
        other.write_text('untouched', encoding='utf-8')
        read_uri = 'ctworkspace://read/' + quote(evidence, safe='')
        replies = self._stdio([
            self.request('resources/read', 2, uri='ctworkspace://help'),
            self.request('resources/read', 3, uri='ctworkspace://list/.'),
            self.request('resources/read', 4, uri='ctworkspace://search/.?query=SYNTHETIC_FILE_MARKER'),
            self.request('resources/read', 5, uri='ctworkspace://read/missing.txt'),
            self.request('resources/read', 6, uri=read_uri, audit=str(other)),
            self.request('resources/read', 7, uri=read_uri, _meta={'audit': str(other)}),
            self.request('tools/call', 8, name='read_workspace', arguments={'uri': read_uri}),
            self.request('tools/call', 9, name='read_workspace', arguments={'uri': read_uri, 'audit': str(other)}),
        ], audit=audit)
        self.assertEqual([replies[i]['error']['code'] for i in (4, 5, 8)], [-32002, -32602, -32602])
        resource = replies[6]['result']['contents'][0]['text']
        tool = replies[7]['result']['content'][0]['text']
        self.assertEqual(json.loads(resource), json.loads(tool))
        data = audit.read_text(encoding='utf-8')
        self.assertNotIn('SYNTHETIC_FILE_MARKER', data)
        self.assertEqual([json.loads(line) for line in data.splitlines()], ['earlier.txt', evidence, evidence])
        self.assertEqual(other.read_text(encoding='utf-8'), 'untouched')

    def test_audit_rejects_ineligible_destinations_and_never_creates_a_file(self):
        audit = self.base / 'reads.jsonl'
        absent = self.base / 'absent.jsonl'
        same_root = self.root / 'inside.txt'
        mode = self.base / 'mode.jsonl'
        alias = self.base / 'alias.jsonl'
        hard = self.base / 'hardlink.jsonl'
        fifo = self.base / 'pipe.jsonl'
        for existing in (audit, same_root, mode):
            existing.touch(mode=0o600)
        mode.chmod(0o640)
        alias.symlink_to(audit)
        os.link(audit, hard)
        os.mkfifo(fifo, 0o600)
        paths = (absent, same_root, '/' + str(same_root), mode, alias, hard, fifo, self.base)
        for path in paths:
            with self.subTest(path=path):
                process = self._start_stdio([], audit=path)
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, b'')
                self.assertIn(b'host audit file', process.stderr)
        self.assertFalse(absent.exists())
        self.assertEqual(audit.read_bytes(), b'')
        self.assertEqual(same_root.read_bytes(), b'')

    def test_audit_stops_at_its_limit_without_returning_unrecorded_read(self):
        audit = self.base / 'reads.jsonl'
        contents = b'"a"\n' * (service.MAX_AUDIT_BYTES // 4)
        audit.write_bytes(contents)
        audit.chmod(0o600)
        replies = self._stdio([
            self.request('resources/read', 2, uri='ctworkspace://read/' + quote('材料/说明.md', safe='')),
            self.request('resources/read', 3, uri='ctworkspace://list/.'),
        ], audit=audit)
        self.assertEqual(replies[1]['error']['code'], -32603)
        self.assertNotIn('result', replies[1])
        self.assertIn('result', replies[2])
        self.assertEqual(audit.read_bytes(), contents)

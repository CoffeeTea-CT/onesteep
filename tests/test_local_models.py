"""Antigravity model discovery reuses isolated disk snapshots and refreshes in the background."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from time import time
from unittest import TestCase
from unittest.mock import patch

from runner.v2 import local_models as catalog


class AntigravityCatalogTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.executable = self.home / '.gemini/bin/agy'
        self.executable.parent.mkdir(parents=True)
        self.executable.write_text('#!/bin/sh\nexit 91\n', encoding='utf-8')
        self.executable.chmod(0o700)
        self._patch = patch.object(catalog, '_AGY_CACHE', {})
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_passive_cold_catalog_uses_client_default_and_preserves_other_agents(self):
        codex = self.home / '.codex/config.toml'
        codex.parent.mkdir()
        codex.write_text('model = "gpt-fixture"\nmodel_reasoning_effort = "high"\n', encoding='utf-8')
        claude = self.home / '.claude/settings.json'
        claude.parent.mkdir()
        claude.write_text('{"model":"fixture-model"}', encoding='utf-8')
        with patch.object(catalog.subprocess, 'run') as process:
            for _ in range(8):
                models = catalog.local_models(self.home, self.home, include_direct=True)
            models = catalog.local_models(self.home, self.home, include_direct=True, wait_antigravity=True)
        process.assert_not_called()
        self.assertEqual(set(models), {'codex', 'claude_code', 'dsh', 'antigravity'})
        self.assertEqual(models['codex']['default_model'], 'gpt-fixture')
        self.assertEqual(models['claude_code']['default_model'], 'fixture-model')
        self.assertEqual(models['antigravity']['models'][0]['label'], '跟随客户端')
        self.assertTrue(models['antigravity']['available'])
        self.assertFalse(models['antigravity']['loading'])
        expected = {
            'codex': {'background_owner', 'rename', 'aside', 'fork', 'subagents', 'questions',
                      'goals', 'open_origin', 'fast_mode', 'turn_review'},
            'claude_code': {'background_owner', 'rename', 'aside', 'open_origin', 'turn_review'},
            'dsh': {'background_owner', 'rename', 'aside', 'goals'},
            'antigravity': {'aside', 'open_origin', 'turn_review'},
        }
        for agent, supported in expected.items():
            self.assertEqual(models[agent]['capabilities'],
                             {name: name in supported for name in expected['codex']})
        self.assertEqual(catalog.agent_default(models, 'antigravity'), {
            'agent': 'antigravity', 'model': 'follow_client', 'effort': None, 'fast_mode': False,
        })

    def test_explicit_catalog_refresh_is_single_flight_and_resolves_model_variants(self):
        state = self.home / '.gemini/antigravity/antigravity_state.pbtxt'
        state.parent.mkdir()
        state.write_text('last_selected_agent_model: "gemini-4-neon-xhigh"\n', encoding='utf-8')
        started, finish = Event(), Event()
        self.addCleanup(finish.set)

        def models(*args, **kwargs):
            started.set()
            finish.wait(2)
            return subprocess.CompletedProcess(args[0], 0, stdout=(
                'gemini-4-neon-low Gemini 4 Neon (Low)\n'
                'gemini-4-neon-xhigh Gemini 4 Neon (XHigh)\n'
            ))

        with patch.object(catalog.subprocess, 'run', side_effect=models) as process:
            first = catalog.local_models(self.home, self.home, include_direct=True, refresh_antigravity=True)['antigravity']
            self.assertTrue(started.wait(1))
            self.assertTrue(first['loading'])
            self.assertEqual(first['default_model'], 'follow_client')
            self.assertTrue(catalog.agy_catalog(self.home)['loading'])
            self.assertTrue(catalog.agy_catalog(self.home, refresh=True)['loading'])
            finish.set()
            settled = catalog.local_models(self.home, self.home, include_direct=True, refresh_antigravity=True,
                                           wait_antigravity=True)['antigravity']
        process.assert_called_once()
        self.assertEqual(process.call_args.args, ([str(self.executable), 'models'],))
        self.assertEqual(process.call_args.kwargs['env']['HOME'], str(self.home))
        self.assertFalse(settled['loading'])
        self.assertEqual((settled['default_model'], settled['default_effort']), ('gemini-4-neon', 'xhigh'))
        follow, neon = settled['models']
        self.assertEqual(follow['id'], 'follow_client')
        self.assertEqual(neon['efforts'], ['low', 'xhigh'])
        self.assertEqual(neon['model_ids']['xhigh'], 'gemini-4-neon-xhigh')

    def seed_disk(self, age=0):
        path = catalog._agy_cache_path(self.home)
        path.parent.mkdir(parents=True)
        previous = catalog.parse_agy_models('gemini-4-neon-low Gemini 4 Neon (Low)')
        record = dict(catalog._agy_identity(str(self.executable)), updated_at=time() - age, models=previous)
        path.write_text(json.dumps(record), encoding='utf-8')
        return path, record

    def test_recent_disk_catalog_restores_memory_but_does_not_cross_install_paths(self):
        path, record = self.seed_disk()
        alias = self.home / 'agy-alias'
        alias.symlink_to(self.executable)
        record['executable'] = str(alias)
        path.write_text(json.dumps(record), encoding='utf-8')
        with patch.object(catalog.subprocess, 'run') as process:
            for refresh in (False, True):
                result = catalog.agy_catalog(self.home, refresh=refresh)
                self.assertEqual(result['models'][1:], record['models'])
                self.assertFalse(result['loading'])
            path.unlink()
            self.assertEqual(catalog.agy_catalog(self.home)['models'][1:], record['models'])
            path.write_text(json.dumps(record), encoding='utf-8')
            replacement = self.home / 'different-install'
            replacement.write_bytes(self.executable.read_bytes())
            replacement.chmod(0o700)
            self.executable.unlink()
            self.executable.symlink_to(replacement)
            self.assertEqual([row['id'] for row in catalog.agy_catalog(self.home)['models']], ['follow_client'])
            process.assert_not_called()

    def test_same_path_upgrade_serves_last_success_immediately_then_replaces_it(self):
        path, old = self.seed_disk(age=60)
        self.executable.write_text('#!/bin/sh\nexit 101\n', encoding='utf-8')
        finish = Event()
        self.addCleanup(finish.set)

        def slow(*args, **kwargs):
            finish.wait(3)
            return subprocess.CompletedProcess(args[0], 0, stdout='gemini-5-fixture Gemini 5 Fixture')

        with patch.object(catalog.subprocess, 'run', side_effect=slow) as process:
            try:
                for refresh in (False, True, True):
                    view = catalog.agy_catalog(self.home, refresh=refresh)
                    self.assertEqual(view['models'][1:], old['models'])
                    self.assertTrue(view['loading'])
                pending = catalog._AGY_CACHE[self.home].pending
            finally:
                finish.set()
            self.assertTrue(pending.wait(2))
            process.assert_called_once()
        self.assertEqual(catalog.agy_catalog(self.home)['models'][1]['id'], 'gemini-5-fixture')
        self.assertEqual(json.loads(path.read_text())['size'], self.executable.stat().st_size)

    def test_failed_upgrade_refresh_keeps_snapshot_after_restart_but_not_indefinitely(self):
        path, old = self.seed_disk(age=3600)
        self.executable.write_text('#!/bin/sh\nexit 101\n', encoding='utf-8')
        with patch.object(catalog.subprocess, 'run', side_effect=subprocess.TimeoutExpired('agy', 8)):
            for _ in range(2):
                catalog._AGY_CACHE.clear()
                self.assertEqual(catalog.agy_catalog(self.home, refresh=True)['models'][1:], old['models'])
                pending = catalog._AGY_CACHE[self.home].pending
                if pending:
                    self.assertTrue(pending.wait(1))
                self.assertFalse(catalog.agy_catalog(self.home)['loading'])
                self.assertEqual(json.loads(path.read_text()), old)
            old['updated_at'] = time() - 8 * 86400
            path.write_text(json.dumps(old))
            catalog._AGY_CACHE.clear()
            self.assertEqual(len(catalog.agy_catalog(self.home)['models']), 1)

    def test_manual_retry_does_not_get_swallowed_by_the_empty_catalog_cooldown(self):
        with patch.object(catalog.subprocess, 'run', side_effect=[
            subprocess.CompletedProcess('agy', 0, stdout=''),
            subprocess.CompletedProcess('agy', 0, stdout='gemini-5-fixture Gemini 5 Fixture'),
        ]) as process:
            first = catalog.agy_catalog(self.home, refresh=True, wait=True)
            self.assertFalse(first['loading'])
            self.assertEqual(len(first['models']), 1)
            retried = catalog.agy_catalog(self.home, refresh=True, retry=True, wait=True)
            self.assertEqual(len(retried['models']), 2)
            self.assertEqual(process.call_count, 2)

    def test_stale_disk_catalog_is_returned_during_single_flight_refresh(self):
        path, record = self.seed_disk(age=1900)
        finish = Event()
        self.addCleanup(finish.set)

        def models(*args, **kwargs):
            if not finish.wait(5):
                raise subprocess.TimeoutExpired(args[0], 5)
            return subprocess.CompletedProcess(args[0], 0, stdout='gemini-5-fixture Gemini 5 Fixture')

        with patch.object(catalog.subprocess, 'run', side_effect=models) as process:
            result = catalog.agy_catalog(self.home)
            self.assertTrue(result['loading'])
            self.assertEqual(result['models'][1:], record['models'])
            pending = catalog._AGY_CACHE[self.home].pending
            self.assertEqual(catalog.agy_catalog(self.home, refresh=True, wait=True), result)
            finish.set()
            self.assertTrue(pending.wait(3))
            process.assert_called_once()
        result = catalog.agy_catalog(self.home)
        self.assertEqual(result['models'][1]['id'], 'gemini-5-fixture')
        self.assertFalse(result['loading'])
        updated = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(set(updated), {'executable', 'mtime_ns', 'size', 'updated_at', 'models'})
        self.assertEqual(updated['executable'], str(self.executable))
        self.assertGreater(updated['updated_at'], record['updated_at'])
        catalog._AGY_CACHE.clear()
        self.assertEqual(catalog.agy_catalog(self.home), result)

    def test_failed_explicit_refresh_keeps_disk_and_debounces(self):
        path, record = self.seed_disk(age=301)
        with patch.object(catalog.subprocess, 'run', side_effect=subprocess.TimeoutExpired('agy', 20)) as process:
            passive = catalog.agy_catalog(self.home)
            self.assertEqual(passive['models'][1:], record['models'])
            process.assert_not_called()
            self.assertEqual(catalog.agy_catalog(self.home, refresh=True, wait=True)['models'][1:], record['models'])
            pending = catalog._AGY_CACHE[self.home].pending
            if pending:
                self.assertTrue(pending.wait(3))
            self.assertFalse(catalog.agy_catalog(self.home, refresh=True)['loading'])
            self.assertEqual(process.call_count, 1)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), record)

    def test_empty_probe_can_retry_without_waiting_for_the_normal_cache_interval(self):
        started_at = time()
        with patch.object(catalog, 'time', return_value=started_at) as clock, \
                patch.object(catalog.subprocess, 'run', side_effect=[
                    subprocess.CompletedProcess('agy', 0, stdout=''),
                    subprocess.CompletedProcess('agy', 0, stdout='gemini-4-neon-low\tGemini 4 Neon (Low)'),
                ]) as process:
            first = catalog.agy_catalog(self.home, refresh=True, wait=True)
            self.assertEqual([row['id'] for row in first['models']], ['follow_client'])
            self.assertEqual(catalog.agy_catalog(self.home, refresh=True, wait=True), first)
            process.assert_called_once()
            clock.return_value += catalog._AGY_EMPTY_RETRY_INTERVAL
            self.assertEqual(catalog.agy_catalog(self.home), first)
            settled = catalog.agy_catalog(self.home, refresh=True, wait=True)
            self.assertEqual([row['id'] for row in settled['models']], ['follow_client', 'gemini-4-neon'])
            self.assertEqual(process.call_count, 2)

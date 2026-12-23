import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core_logic import ScannerCore


class AudioScanDurationTests(unittest.TestCase):
    def test_process_uses_selected_audio_duration_not_subtitle_duration(self):
        core = ScannerCore()
        core.drop_caches = Mock()
        core.get_smart_audio_map = Mock(return_value='0:2')
        from typing import Any
        probe: dict[str, Any] = {'format': {'duration': '7199.9'}, 'streams': [
            {'index': 0, 'codec_type': 'video', 'tags': {'DURATION': '00:24:12.075'}},
            {'index': 1, 'codec_type': 'audio', 'duration': '1000'},
            {'index': 2, 'codec_type': 'audio', 'tags': {'DURATION': '00:24:12.094'}},
            {'index': 3, 'codec_type': 'subtitle', 'duration': '7199.9'}]}
        # Accept both the old scalar query and the fixed JSON query: the RED
        # must be the actual wrong duration, not a changed mock protocol.
        def run_probe(cmd, timeout=300, capture=True):
            selected = probe
            if '-select_streams' in cmd:
                selector = cmd[cmd.index('-select_streams') + 1]
                selected = {'streams': [probe['streams'][int(selector)]]}
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps(selected) if 'json' in cmd else '7199.9', '')
        core.run_cmd = run_probe
        core.scan_audio_cloud_fallback_local = Mock(return_value=(False, None))
        plan_cb = Mock(return_value=[])
        with patch('core_logic.os.path.exists', return_value=True):
            result = core.process_file('episode.mkv', {'check_audio': True}, {}, audio_plan_cb=plan_cb)
        self.assertEqual(result['status'], 'ready_to_upload')
        self.assertIs(core.scan_audio_cloud_fallback_local.call_args.kwargs['audio_plan_cb'], plan_cb)
        self.assertAlmostEqual(core.scan_audio_cloud_fallback_local.call_args.args[1], 1452.094)

    def test_missing_audio_track_fails_once_with_clear_reason(self):
        core = ScannerCore()
        core.drop_caches = Mock()
        core.run_cmd = Mock(return_value=subprocess.CompletedProcess([], 0, '{"streams": []}', ''))
        core.scan_audio_cloud_fallback_local = Mock()
        with patch('core_logic.os.path.exists', return_value=True):
            result = core.process_file('episode.mkv', {'check_audio': True}, {})
        self.assertEqual(result, {'status': 'error', 'msg': '文件无音轨，请更换片源', 'retryable': False})
        core.scan_audio_cloud_fallback_local.assert_not_called()

    def test_failed_probe_is_not_reported_as_missing_audio(self):
        core = ScannerCore()
        for reply in (None, subprocess.CompletedProcess([], 1, '', 'EBML header parsing failed'),
                      subprocess.CompletedProcess([], 0, 'bad json', '')):
            with self.subTest(reply=reply):
                core.run_cmd = Mock(return_value=reply)
                self.assertEqual(core.get_smart_audio_map('episode.mkv'), '0:a:0')

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg not installed')
    def test_real_mkv_without_audio_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, 'silent.mkv')
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=d=2:s=64x64',
                            '-c:v', 'mpeg4', '-y', media], check=True, timeout=30)
            core = ScannerCore()
            core.drop_caches = Mock()
            result = core.process_file(media, {'check_audio': True}, {})
        self.assertEqual(result['msg'], '文件无音轨，请更换片源')
        self.assertFalse(result['retryable'])

    def test_changed_plan_does_not_skip_old_same_named_segments(self):
        core = ScannerCore()
        core.run_audio_pending_tasks = Mock(return_value=(False, None))
        config = {'enable_cloud_asr': False, 'audio_double_sample': True,
                  'audio_segment_len': 360, 'audio_max_segments': 10}
        captured = []
        def validate_plan(plan):
            captured.append(plan)
            return []
        with tempfile.NamedTemporaryFile(suffix='.mkv') as source:
            core.scan_audio_cloud_fallback_local(
                source.name, 1452.094, 1, '0:2', [], False, config,
                passed_segments=['01片头', '03抽样'], audio_plan_cb=validate_plan)
        args = core.run_audio_pending_tasks.call_args.args
        self.assertEqual(args[7], 0)
        self.assertEqual(len(args[6]), 5)
        self.assertEqual(captured[0]['audio_map'], '0:2')
        self.assertEqual(len(captured[0]['tasks']), 5)


    def test_audio_extraction_failure_is_not_treated_as_passed(self):
        core = ScannerCore()
        core.extract_audio = Mock(return_value=False)
        core.can_reuse_audio_cache = Mock(return_value=False)
        with tempfile.NamedTemporaryFile(suffix='.mkv') as source:
            with self.assertRaisesRegex(RuntimeError, '音频提取失败'):
                core.scan_one_audio_task(source.name, 'test-audio-duration', '0:0', [], False,
                                         {'enable_cloud_asr': False},
                                         {'name': '01片头', 'start': 0, 'duration': 6})

    def test_duration_fallbacks_and_invalid_values(self):
        def response(data, rc=0):
            return subprocess.CompletedProcess([], rc, json.dumps(data), '')
        cases = [
            ([response({'streams': [{'duration': '12.5'}]})], 12.5),
            ([response({'streams': [{'duration': 'N/A', 'tags': {'DURATION': '00:00:09.25'}}]})], 9.25),
            ([response({'streams': []}), response({'streams': [{'duration': '24.1'}]})], 24.1),
            ([response({'streams': [{'duration': 'nan'}]}), response({'streams': [{'duration': '-1'}]}),
              subprocess.CompletedProcess([], 0, '32', '')], 32),
            ([subprocess.CompletedProcess([], 0, 'bad json', ''), response({'streams': []}),
              subprocess.CompletedProcess([], 0, 'nan', '')], None),
        ]
        for replies, expected in cases:
            with self.subTest(expected=expected):
                core = ScannerCore()
                core.run_cmd = Mock(side_effect=replies)
                if expected is None:
                    with self.assertRaisesRegex(RuntimeError, '有效音频检测时长'):
                        core.get_audio_scan_duration('episode.mkv', '0:a:0')
                else:
                    self.assertEqual(core.get_audio_scan_duration('episode.mkv', '0:a:0'), expected)
                self.assertEqual(core.run_cmd.call_args_list[0].args[0][4], 'a:0')

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg not installed')
    def test_real_mkv_late_subtitle_does_not_extend_audio_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            subtitle = os.path.join(tmp, 'late.srt')
            media = os.path.join(tmp, 'episode.mkv')
            with open(subtitle, 'w', encoding='utf-8') as f:
                f.write('1\n00:01:59,000 --> 00:02:00,000\nLate subtitle\n')
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=d=6:s=64x64',
                '-f', 'lavfi', '-i', 'sine=d=6', '-i', subtitle,
                '-map', '0:v', '-map', '1:a', '-map', '2:s',
                '-c:v', 'mpeg4', '-c:a', 'pcm_s16le', '-c:s', 'srt', '-y', media
            ], check=True, timeout=30)
            core = ScannerCore()
            audio_map = core.get_smart_audio_map(media)
            duration = core.get_audio_scan_duration(media, audio_map)
            self.assertGreaterEqual(core.get_media_duration(media), 120)
            self.assertAlmostEqual(duration, 6, delta=0.1)
            tasks = core.build_audio_scan_tasks(duration, {
                'audio_double_sample': True, 'audio_segment_len': 1, 'audio_max_segments': 10})
            for index, task in enumerate(tasks):
                self.assertLessEqual(task['start'] + task['duration'], duration + 0.001)
                self.assertTrue(core.extract_audio(
                    media, task['start'], task['duration'], os.path.join(tmp, f'{index}.wav'), audio_map,
                    min_duration=0.9))


class AudioPlanCheckpointTests(unittest.TestCase):
    def test_plan_change_clears_legacy_passes_and_preserves_other_overrides(self):
        # Load the real small DB-facing helper without initializing the web app.
        import ast
        from pathlib import Path
        source = Path(__file__).resolve().parents[1] / 'app.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        helper = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                       and n.name == 'prepare_audio_scan_plan'), None)
        assert helper is not None, 'worker needs a persisted plan validation boundary'
        task = Mock()
        state = {'upload_remote': 'keep', '_passed': ['01片头', '03抽样'],
                 '_passed_file': 'episode.mkv', '_audio_segments': {'03抽样': {'status': 'passed'}},
                 '_audio_segments_file': 'episode.mkv'}
        from typing import Any
        namespace: dict[str, Any] = {'get_task_overrides': lambda t: state.copy(),
                     'set_task_overrides': lambda t, ov: (state.clear(), state.update(ov)),
                     'safe_db_commit': Mock(return_value=True)}
        exec(compile(ast.Module(body=[helper], type_ignores=[]), str(source), 'exec'), namespace)
        prepare = namespace['prepare_audio_scan_plan']
        plan = {'path': 'episode.mkv', 'tasks': [{'start': 0, 'duration': 360}], 'audio_map': '0:2'}
        self.assertEqual(prepare(task, plan), [])
        self.assertEqual(state['upload_remote'], 'keep')
        self.assertEqual(state['_audio_scan_plan'], plan)
        self.assertNotIn('_passed', state)
        self.assertNotIn('_audio_segments', state)
        state['_passed'] = ['01片头']
        self.assertEqual(prepare(task, plan), ['01片头'])
        state['_audio_segments'] = {'02片尾': {'status': 'passed'}, '03抽样': {'status': 'error'}}
        self.assertEqual(prepare(task, plan), ['01片头', '02片尾'])
        for changed in (dict(plan, audio_map='0:1'), dict(plan, path='other.mkv'),
                        dict(plan, size=999), dict(plan, mtime_ns=123),
                        dict(plan, tasks=[{'start': 10, 'duration': 360}])):
            state['_audio_scan_plan'] = plan
            state['_passed'] = ['01片头']
            self.assertEqual(prepare(task, changed), [])
            self.assertNotIn('_passed', state)
        state['_passed'] = ['01片头']
        namespace['safe_db_commit'].return_value = False
        with self.assertRaisesRegex(RuntimeError, '保存音频抽样计划失败'):
            prepare(task, dict(plan, audio_map='0:3'))


if __name__ == '__main__':
    unittest.main()

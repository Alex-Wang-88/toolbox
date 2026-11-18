import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import gpu_headroom  # noqa: E402
import chat_gpu      # noqa: E402


class HeadroomTests(unittest.TestCase):
    def test_need_gb_zero_short_circuits(self):
        """need_gb<=0 是 Router/CPU 路径：必须一个 worker 都不碰。"""
        with mock.patch.object(gpu_headroom, 'unload_tts_models') as tts, \
             mock.patch.object(gpu_headroom, 'stop_asr') as asr, \
             mock.patch.object(gpu_headroom.chat_gpu, 'unload_all') as oll, \
             mock.patch.object(gpu_headroom.chat_gpu, 'probe_vram',
                               return_value={'free_gb': 1.0, 'total_gb': 8.0}):
            result = gpu_headroom.ensure_gpu_headroom('chat_turn', need_gb=0)
        self.assertTrue(result.get('skipped'))
        tts.assert_not_called()
        asr.assert_not_called()
        oll.assert_not_called()

    def test_include_chat_true_unloads_ollama(self):
        with mock.patch.object(gpu_headroom, 'unload_tts_models', return_value=[]), \
             mock.patch.object(gpu_headroom, 'stop_asr', return_value=False), \
             mock.patch.object(gpu_headroom.chat_gpu, 'unload_all',
                               return_value={'unloaded': ['qwen3.5:9b-q4_K_M'],
                                             'warning': ''}) as oll, \
             mock.patch.object(gpu_headroom.chat_gpu, 'probe_vram',
                               return_value={'free_gb': 7.5, 'total_gb': 8.0}):
            result = gpu_headroom.ensure_gpu_headroom('composer', need_gb=7.0,
                                                     include_chat=True)
        oll.assert_called_once()
        self.assertTrue(result['ok'])
        self.assertIn('ollama:qwen3.5:9b-q4_K_M', result['freed'])

    def test_insufficient_vram_marks_not_ok(self):
        with mock.patch.object(gpu_headroom, 'unload_tts_models', return_value=[]), \
             mock.patch.object(gpu_headroom, 'stop_asr', return_value=False), \
             mock.patch.object(gpu_headroom.chat_gpu, 'unload_all',
                               return_value={'unloaded': []}), \
             mock.patch.object(gpu_headroom.chat_gpu, 'probe_vram',
                               return_value={'free_gb': 2.0, 'total_gb': 8.0}):
            result = gpu_headroom.ensure_gpu_headroom('composer', need_gb=7.0,
                                                     include_chat=True)
        self.assertFalse(result['ok'])
        self.assertTrue(any('不足' in note for note in result['notes']))

    def test_unknown_free_space_is_not_treated_as_failure(self):
        """AMD 拿不到 free 时不能判失败（否则台式机永远跑不了 Composer）。"""
        with mock.patch.object(gpu_headroom, 'unload_tts_models', return_value=[]), \
             mock.patch.object(gpu_headroom, 'stop_asr', return_value=False), \
             mock.patch.object(gpu_headroom.chat_gpu, 'unload_all',
                               return_value={'unloaded': []}), \
             mock.patch.object(gpu_headroom.chat_gpu, 'probe_vram',
                               return_value={'free_gb': None, 'total_gb': 16.0}):
            result = gpu_headroom.ensure_gpu_headroom('composer', need_gb=7.0,
                                                     include_chat=True)
        self.assertTrue(result['ok'])
        self.assertTrue(any('无法读取' in note for note in result['notes']))

    def test_tts_unload_collects_engine_names(self):
        class FakeClient:
            def probe_loaded(self, timeout=2.0):
                return True

            def unload_model(self):
                return {}

        with mock.patch.object(gpu_headroom, '_tts_clients',
                               return_value=[('gptsovits', FakeClient())]):
            self.assertEqual(gpu_headroom.unload_tts_models(), ['gptsovits'])

    def test_tts_probe_unknown_is_treated_as_loaded(self):
        class FakeClient:
            def probe_loaded(self, timeout=2.0):
                return None  # 无法确认 → 必须按已加载处理

        self.assertTrue(gpu_headroom._tts_maybe_loaded(FakeClient()))


class KeepAliveTests(unittest.TestCase):
    def test_router_defaults_to_long_resident(self):
        with mock.patch.dict('os.environ', {}, clear=False):
            for key in ('TOOLBOX_CHAT_ROUTER_KEEP_ALIVE',):
                import os
                os.environ.pop(key, None)
            self.assertEqual(chat_gpu.keep_alive_for('router'), '30m')

    def test_composer_defaults_to_unload(self):
        import os
        os.environ.pop('TOOLBOX_CHAT_COMPOSER_KEEP_ALIVE', None)
        self.assertEqual(chat_gpu.keep_alive_for('composer'), '0')

    def test_env_override(self):
        import os
        os.environ['TOOLBOX_CHAT_COMPOSER_KEEP_ALIVE'] = '2m'
        try:
            self.assertEqual(chat_gpu.keep_alive_for('composer'), '2m')
        finally:
            os.environ.pop('TOOLBOX_CHAT_COMPOSER_KEEP_ALIVE', None)


if __name__ == '__main__':
    unittest.main()

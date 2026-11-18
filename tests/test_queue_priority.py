import sys, time, threading, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from task_queue import TaskQueue


class QueuePriorityTests(unittest.TestCase):
    def setUp(self):
        self.tasks = {}
        self.queue = TaskQueue(self.tasks)

    def submit(self, key, fn, kind='test', **kw):
        self.tasks[key] = {}
        self.queue.submit(key, fn, kind=kind, title=key, page='/tts', **kw)

    def idle(self, timeout=5):
        end = time.monotonic() + timeout
        while self.queue.busy and time.monotonic() < end:
            time.sleep(.005)
        self.assertFalse(self.queue.busy, 'queue did not drain')

    def blocker(self):
        """占住执行通道，让后续提交停在待执行区。"""
        started = threading.Event()
        release = threading.Event()

        def run():
            started.set()
            release.wait(2)

        self.submit('blocker', run)
        self.assertTrue(started.wait(1))
        return release

    # ---------------------------------------------------------------- 优先级
    def test_priority_jumps_ahead_of_lower_priority(self):
        release = self.blocker()
        order = []
        self.submit('a', lambda: order.append('a'))
        self.submit('b', lambda: order.append('b'))
        self.submit('urgent', lambda: order.append('urgent'), priority=100)
        self.assertEqual(self.tasks['urgent']['queue_position'], 1)
        self.assertEqual(self.tasks['a']['queue_position'], 2)
        self.assertEqual(self.tasks['b']['queue_position'], 3)
        release.set()
        self.idle()
        self.assertEqual(order, ['urgent', 'a', 'b'])

    def test_same_priority_keeps_fifo(self):
        release = self.blocker()
        order = []
        for key in ('1', '2', '3'):
            self.submit(key, lambda k=key: order.append(k))
        release.set()
        self.idle()
        self.assertEqual(order, ['1', '2', '3'])

    def test_active_task_never_preempted(self):
        started = threading.Event()
        release = threading.Event()
        order = []

        def slow():
            order.append('slow-start')
            started.set()
            release.wait(2)
            order.append('slow-end')

        self.submit('slow', slow)
        self.assertTrue(started.wait(1))
        self.submit('urgent', lambda: order.append('urgent'), priority=999)
        time.sleep(.08)
        self.assertEqual(order, ['slow-start'], '插队不应打断正在执行的任务')
        release.set()
        self.idle()
        self.assertEqual(order, ['slow-start', 'slow-end', 'urgent'])

    # ---------------------------------------------------------------- 取消
    def test_cancel_pending_reindexes_following_tasks(self):
        release = self.blocker()
        cleaned = []
        order = []
        self.submit('a', lambda: order.append('a'))
        self.submit('b', lambda: order.append('b'), cleanup=lambda: cleaned.append('b'))
        self.submit('c', lambda: order.append('c'))
        self.assertTrue(self.queue.cancel('b'))
        self.assertEqual(cleaned, ['b'])
        self.assertEqual(self.tasks['c']['queue_position'], 2)
        release.set()
        self.idle()
        self.assertEqual(order, ['a', 'c'])

    # ---------------------------------------------------------------- 快照
    def test_snapshot_exposes_priority(self):
        self.submit('p', lambda: None, priority=7)
        self.idle()
        task = next(t for t in self.queue.snapshot()['tasks'] if t['task_id'] == 'p')
        self.assertEqual(task['priority'], 7)

    def test_hidden_terminal_turn_is_filtered(self):
        self.submit('visible', lambda: None)
        self.idle()
        self.tasks['hidden_turn'] = {'page': '/', 'status': 'completed', '_hidden': True}
        ids = [t['task_id'] for t in self.queue.snapshot()['tasks']]
        self.assertIn('visible', ids)
        self.assertNotIn('hidden_turn', ids)

    def test_waiting_kinds_follow_execution_order(self):
        release = self.blocker()
        self.submit('chat', lambda: None, kind='chat', priority=100)
        self.submit('video', lambda: None, kind='video')
        self.assertEqual(self.queue.waiting_kinds(), ['chat', 'video'])
        release.set()
        self.idle()


if __name__ == '__main__':
    unittest.main()

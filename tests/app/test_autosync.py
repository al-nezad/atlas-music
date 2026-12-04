import unittest

from app.autosync_ctl import AutoSyncSwitch


class Svc:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def set_auto_sync(self, v):
        if self.fail:
            raise RuntimeError('boom')
        self.calls.append(v)


class AutoSyncSwitchTest(unittest.TestCase):
    def make(self, svc, setting=True, locked=False):
        st = {'setting': setting, 'locked': locked}
        sw = AutoSyncSwitch(lambda: svc, lambda: st['setting'], lambda: st['locked'])
        return sw, st

    def test_follows_setting_and_lock(self):
        svc = Svc()
        sw, st = self.make(svc)
        sw.refresh(force=True)
        self.assertEqual(svc.calls, [True])
        sw.refresh()
        self.assertEqual(svc.calls, [True])          # no change, no call
        st['locked'] = True
        sw.refresh()
        self.assertEqual(svc.calls, [True, False])   # session locked -> stop capture
        st['locked'] = False
        sw.refresh()
        self.assertEqual(svc.calls, [True, False, True])
        st['setting'] = False
        sw.refresh()
        self.assertEqual(svc.calls[-1], False)

    def test_not_gated_on_window_state(self):
        # Only setting + lock matter; there is no visibility/foreground input at all.
        svc = Svc()
        sw, _ = self.make(svc)
        self.assertTrue(sw.effective())

    def test_missing_or_failing_service_tolerated(self):
        class NoMethod:
            pass
        for svc in (None, NoMethod(), Svc(fail=True)):
            sw, _ = self.make(svc)
            sw.refresh(force=True)
            sw.refresh()
        sw, _ = self.make(None)
        self.assertEqual(sw.calls, [])

    def test_lock_probe_failure_means_unlocked(self):
        svc = Svc()
        sw = AutoSyncSwitch(lambda: svc, lambda: True, lambda: 1 / 0)
        sw.refresh(force=True)
        self.assertEqual(svc.calls, [True])

    def test_background_loop(self):
        import time
        svc = Svc()
        st = {'locked': False}
        sw = AutoSyncSwitch(lambda: svc, lambda: True, lambda: st['locked'], interval=0.05)
        sw.start()
        st['locked'] = True
        time.sleep(0.3)
        sw.stop()
        self.assertEqual(svc.calls[:2], [True, False])


if __name__ == '__main__':
    unittest.main()

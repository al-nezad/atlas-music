import http.client
import json
import logging
import threading
import time
import unittest

from app.hardening import CommandPool, TeardownRaceFilter, TruncatingFilter, classify_message, make_server_class
from app.paths import FRONTEND_INDEX


def msg(*parts):
    return json.dumps(list(parts))


class ClassifyTest(unittest.TestCase):
    def test_send_command_allowed(self):
        self.assertEqual(classify_message(msg('send_command', json.dumps(['{"a":1}']), '8123749123')),
                         ('send_command', '{"a":1}', '8123749123'))
        self.assertEqual(classify_message(msg('send_command', json.dumps(['x']), '123e-7'))[0], 'send_command')

    def test_move_allowed_only_well_formed(self):
        self.assertEqual(classify_message(msg('pywebviewMoveWindow', '[10,-20]', 'move')), ('move', [10, -20], 'move'))
        for bad in [msg('pywebviewMoveWindow', '[10,20]', 'x'), msg('pywebviewMoveWindow', '[10]', 'move'),
                    msg('pywebviewMoveWindow', '[1.5,2]', 'move'), msg('pywebviewMoveWindow', '[true,2]', 'move'),
                    msg('pywebviewMoveWindow', '[999999,2]', 'move'), msg('pywebviewMoveWindow', '"a"', 'move')]:
            self.assertIsNone(classify_message(bad), bad)

    def test_everything_else_blocked(self):
        bad = [
            msg('_pywebviewAlert', '"hi"', 'alert'),
            msg('pywebviewStateUpdate', '{"key":"a","value":1}', '1'),
            msg('pywebviewStateDelete', '"a"', '1'),
            msg('pywebviewEventHandler', '{}', '1'),
            msg('pywebviewAsyncCallback', '1', '1'),
            msg('__class__.__base__.__subclasses__', '[]', '1'),
            msg('send_command.__globals__.clear', '[]', '1'),
            msg('send_command', json.dumps(['x']), '1"]);window.__pwn=1;//'),   # value_id injection
            msg('send_command', json.dumps(['x']), ''),
            msg('send_command', json.dumps(['x']), '1' * 25),
            msg('send_command', json.dumps(['x']), 1),
            '"FilesDropped"', '[]', 'null', '{}', 'garbage', None, 5,
            json.dumps(['send_command', json.dumps(['x']), '1', 'extra']),
            '[' * 5000 + ']' * 5000,
        ]
        for b in bad:
            self.assertIsNone(classify_message(b), str(b)[:80])


    def test_bad_send_command_args_rejected_but_answerable(self):
        for b in [msg('send_command', '[1]', '11'), msg('send_command', '["a","b"]', '11'),
                  msg('send_command', '[]', '11'), msg('send_command', '{"0":"a"}', '11'),
                  msg('send_command', 'not json', '11'), msg('send_command', json.dumps(['x' * 70_001]), '11'),
                  msg('send_command', '[' * 5000 + ']' * 5000, '11')]:
            self.assertEqual(classify_message(b), ('reject', None, '11'), b[:60])
        self.assertIsNone(classify_message(msg('send_command', '[1]', 'bad id')))
        self.assertIsNone(classify_message('x' * 1_000_001))


class CommandPoolTest(unittest.TestCase):
    def test_bounded_and_all_answered(self):
        sent = []
        lock = threading.Lock()
        gate = threading.Event()           # blocks workers AND the overflow responder

        def handle(m):
            gate.wait(5)
            return json.dumps({'echo': m})

        def respond(script):
            gate.wait(5)
            with lock:
                sent.append(script)
        pool = CommandPool(handle, respond, lambda: '{"overload":true}', workers=2, max_queue=10)
        t0 = threading.active_count()
        for i in range(100):
            pool.submit(f'm{i}', str(i))
        self.assertLessEqual(threading.active_count() - t0, 0)   # no thread per call
        # 10 queued + up to 2 taken by blocked workers; overflow holds 64 (+ up to 1 taken).
        self.assertIn(pool.rejected, (88, 89, 90))
        self.assertIn(pool.dropped, (pool.rejected - 64, pool.rejected - 65))
        gate.set()
        end = time.monotonic() + 5
        while time.monotonic() < end and len(sent) < 100 - pool.dropped:
            time.sleep(0.01)
        time.sleep(0.05)
        self.assertEqual(len(sent), 100 - pool.dropped)          # everything not dropped is answered
        overloads = [x for x in sent if 'overload' in x]
        self.assertEqual(len(overloads), pool.rejected - pool.dropped)
        self.assertEqual(len([x for x in sent if 'echo' in x]), pool.handled)
        for x in sent:
            self.assertTrue(x.startswith('window.pywebview._returnValuesCallbacks["send_command"]["'))

    def test_overflow_bound_applies_to_rejects_too(self):
        gate = threading.Event()
        sent = []

        def respond(script):
            gate.wait(5)
            sent.append(script)
        pool = CommandPool(lambda m: '{}', respond, lambda: '{}', workers=1, max_queue=1, max_overflow=5)
        for i in range(50):
            pool.reject(str(i))
        self.assertGreaterEqual(pool.dropped, 50 - 5 - 1)
        self.assertLessEqual(pool._overflow.qsize(), 5)
        gate.set()

    def test_reject_answers_invalid(self):
        sent = []
        pool = CommandPool(lambda m: 'never', sent.append, lambda: '"overload"', invalid=lambda: '"invalid"')
        pool.reject('77')
        end = time.monotonic() + 2
        while not sent and time.monotonic() < end:
            time.sleep(0.01)
        self.assertIn('["77"]', sent[0])
        self.assertIn('invalid', sent[0])

    def test_response_script_escaping(self):
        sent = []
        pool = CommandPool(lambda m: json.dumps({'t': "a'b\\c</script> "}), sent.append, lambda: '{}')
        pool.submit('x', '42')
        end = time.monotonic() + 2
        while not sent and time.monotonic() < end:
            time.sleep(0.01)
        script = sent[0]
        self.assertIn('["42"]', script)
        inner = script[script.index("value: '") + len("value: '"):script.rindex("'})")]
        self.assertNotIn("'", inner.replace("\\'", ''))   # no unescaped quote can end the JS string


class TruncatingFilterTest(unittest.TestCase):
    def test_caps_records(self):
        rec = logging.LogRecord('x', logging.ERROR, __file__, 1, 'Function %s() does not exist', ('A' * 5_000_000,), None)
        TruncatingFilter(2000).filter(rec)
        self.assertLess(len(rec.getMessage()), 2100)
        self.assertIn('truncated', rec.getMessage())
        small = logging.LogRecord('x', logging.INFO, __file__, 1, 'hello %s', ('w',), None)
        TruncatingFilter(2000).filter(small)
        self.assertEqual(small.getMessage(), 'hello w')


class TeardownRaceFilterTest(unittest.TestCase):
    def rec(self, exc):
        try:
            raise exc
        except Exception:
            import sys
            info = sys.exc_info()
        return logging.LogRecord('pywebview', logging.ERROR, __file__, 1, 'Error occurred in script', None, info)

    def test_only_disposed_errors_while_closing(self):
        class ObjectDisposedException(Exception):
            pass
        state = {'closing': False}
        f = TeardownRaceFilter(lambda: state['closing'])
        disposed = self.rec(ObjectDisposedException("Cannot access a disposed object. Object name: 'WebView2'."))
        other = self.rec(RuntimeError('real script bug'))
        self.assertTrue(f.filter(disposed))      # not closing: keep everything
        state['closing'] = True
        self.assertFalse(f.filter(disposed))     # closing + disposed: dropped
        self.assertTrue(f.filter(other))         # closing + other error: kept
        plain = logging.LogRecord('pywebview', logging.ERROR, __file__, 1, 'something else', None, None)
        self.assertTrue(f.filter(plain))
        self.assertEqual(f.suppressed, 1)


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addr, _, cls.server = make_server_class().start_server([str(FRONTEND_INDEX)], None)
        cls.port = cls.server.port
        for _ in range(50):
            try:
                cls.get('/index.html', f'127.0.0.1:{cls.port}')
                break
            except OSError:
                time.sleep(0.05)

    @classmethod
    def get(cls, path, host, method='GET', body=None):
        c = http.client.HTTPConnection('127.0.0.1', cls.port, timeout=5)
        c.putrequest(method, path, skip_host=True)
        if host is not None:
            c.putheader('Host', host)
        if body is not None:
            c.putheader('Content-Length', str(len(body)))
        c.endheaders(body)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict(r.getheaders()), data

    def test_bound_to_loopback(self):
        self.assertTrue(self.addr.startswith('http://127.0.0.1:'))

    def test_host_allowlist(self):
        status, headers, body = self.get('/index.html', f'127.0.0.1:{self.port}')
        self.assertEqual(status, 200)
        self.assertIn(b'Atlas Music', body)
        self.assertEqual(headers.get('X-Content-Type-Options'), 'nosniff')
        self.assertEqual(headers.get('Content-Security-Policy'), "frame-ancestors 'none'")
        self.assertEqual(self.get('/index.html', f'localhost:{self.port}')[0], 200)
        for host in ['evil.example', f'evil.example:{self.port}', '127.0.0.1', f'127.0.0.1:{self.port + 1}',
                     f'127.0.0.1.evil.example:{self.port}', '', None]:
            status, _, body = self.get('/index.html', host)
            self.assertEqual(status, 403, host)
            self.assertEqual(body, b'')

    def test_no_js_api_route_and_no_reflection(self):
        h = f'127.0.0.1:{self.port}'
        status, _, body = self.get(f'/js_api/{self.server.uid}', h, 'POST', b'{"uid":"' + b'A' * 100000 + b'"}')
        self.assertEqual(status, 405)       # body drained, clean reply (no RST), nothing reflected
        self.assertEqual(body, b'')
        self.assertEqual(self.get('/', h, 'POST', b'x' * 10)[0], 405)
        self.assertEqual(self.get('/index.html', h, 'OPTIONS')[0], 405)
        status, _, body = self.get('/<script>alert(1)</script>', h)
        self.assertEqual(status, 404)
        self.assertNotIn(b'script', body)
        self.assertNotEqual(self.get('/../../run.py', h)[0], 200)
        self.assertNotEqual(self.get('/..%5c..%5crun.py', h)[0], 200)
        self.assertEqual(len(self.server.uid), 36)   # uuid4, not the MAC-bearing uuid1


if __name__ == '__main__':
    unittest.main()

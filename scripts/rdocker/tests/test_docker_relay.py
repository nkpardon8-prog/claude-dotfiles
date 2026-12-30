"""server/rd-docker-relay.py: each direction of a connection ends on its own, also for many at once."""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

RELAY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server", "rd-docker-relay.py")


class Relay(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rdr", dir="/tmp")
        self.addCleanup(subprocess.call, ["rm", "-rf", self.d])
        self.docker, self.listen = os.path.join(self.d, "d"), os.path.join(self.d, "l")
        server = socket.socket(socket.AF_UNIX)
        server.bind(self.docker)
        server.listen(100)
        self.addCleanup(server.close)

        def answer(c):      # like `docker exec`: all input first, the output only some time later
            got = b""
            while True:
                b = c.recv(65536)
                if not b:
                    break
                got += b
            time.sleep(0.3)
            c.sendall(got + b" late")
            c.close()

        def accept():
            while True:
                try:
                    c, _ = server.accept()
                except OSError:
                    return
                threading.Thread(target=answer, args=(c,), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        self.p = subprocess.Popen([sys.executable, RELAY, self.listen, self.docker])
        self.addCleanup(self.p.wait)
        self.addCleanup(self.p.kill)
        for _ in range(100):
            if os.path.exists(self.listen):
                break
            time.sleep(0.05)

    def ask(self, body):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(20)
        for _ in range(40):
            try:
                s.connect(self.listen)
                break
            except OSError:
                time.sleep(0.05)
        s.sendall(body)
        s.shutdown(socket.SHUT_WR)
        out = b""
        while True:
            b = s.recv(65536)
            if not b:
                s.close()
                return out
            out += b

    def test_the_answer_comes_after_the_input_ended_for_many_at_once(self):
        bodies = [b"%d " % i * 50000 for i in range(40)]
        got = [None] * len(bodies)

        def one(i):
            got[i] = self.ask(bodies[i])

        ts = [threading.Thread(target=one, args=(i,)) for i in range(len(bodies))]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual([i for i, b in enumerate(bodies) if got[i] != b + b" late"], [])

    def test_only_its_own_user_may_connect(self):
        self.assertEqual(os.stat(self.listen).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

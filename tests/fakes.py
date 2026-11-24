"""In-memory stand-ins used by the unit tests (no Redis, no DB)."""
import threading
import time

import redis


class FakeRedis:
    """The subset of redis-py the app uses, with TTLs and NX semantics.
    Thread-safe so singleflight tests can hammer it from several threads."""

    def __init__(self):
        self.data: dict = {}
        self.exp: dict = {}
        self.hashes: dict = {}
        self.lock = threading.Lock()
        self.fail = False          # raise RedisError on every call when True
        self.calls = 0

    def _check(self):
        self.calls += 1
        if self.fail:
            raise redis.ConnectionError("fake redis down")

    def _alive(self, k):
        e = self.exp.get(k)
        if e is not None and time.time() >= e:
            self.data.pop(k, None)
            self.exp.pop(k, None)
        return k in self.data

    def get(self, k):
        with self.lock:
            self._check()
            return self.data.get(k) if self._alive(k) else None

    def set(self, k, v, nx=False, ex=None):
        with self.lock:
            self._check()
            if nx and self._alive(k):
                return None
            self.data[k] = v
            if ex:
                self.exp[k] = time.time() + ex
            else:
                self.exp.pop(k, None)
            return True

    def delete(self, *ks):
        with self.lock:
            self._check()
            n = 0
            for k in ks:
                n += 1 if self.data.pop(k, None) is not None else 0
                self.exp.pop(k, None)
            return n

    def exists(self, k):
        with self.lock:
            self._check()
            return 1 if self._alive(k) else 0

    def expire(self, k, s):
        with self.lock:
            self._check()
            if self._alive(k):
                self.exp[k] = time.time() + s
                return True
            return False

    def incr(self, k):
        with self.lock:
            self._check()
            v = int(self.data.get(k, 0) if self._alive(k) else 0) + 1
            self.data[k] = str(v)
            return v

    def eval(self, script, numkeys, *args):
        keys, argv = args[:numkeys], args[numkeys:]
        if "INCR" in script:              # rate-limit script
            n = self.incr(keys[0])
            if n == 1:
                self.expire(keys[0], int(argv[0]))
            return n
        # lock-release script: delete only if the token matches
        with self.lock:
            self._check()
            if self.data.get(keys[0]) == argv[0]:
                self.data.pop(keys[0], None)
                return 1
            return 0

    def hgetall(self, k):
        with self.lock:
            self._check()
            return dict(self.hashes.get(k, {}))

    def hincrby(self, k, f, n):
        with self.lock:
            self._check()
            h = self.hashes.setdefault(k, {})
            h[f] = str(int(h.get(f, 0)) + n)
            return int(h[f])

    def pipeline(self, transaction=False):
        return _Pipe(self)


class _Pipe:
    def __init__(self, r):
        self.r, self.ops = r, []

    def __getattr__(self, name):
        def queue(*a, **kw):
            self.ops.append((name, a, kw))
            return self
        return queue

    def execute(self):
        return [getattr(self.r, n)(*a, **kw) for n, a, kw in self.ops]

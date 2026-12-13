"""Offline synthetic checks for the independent sidebar response cache."""

USER_CONFIG = {
    "module_path": r"C:\project1\AI-agent-service\scrm_sidebar_cache.py",
    "threads": 16,
}

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import threading


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def raises(exception, action):
    try:
        action()
    except exception:
        return
    raise AssertionError(f"expected {exception.__name__}")


def load_module(path):
    spec = importlib.util.spec_from_file_location("verified_sidebar_cache", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def verify(module, threads):
    Cache = module.SidebarResponseCache

    def reuse_unicode_immutable():
        cache = Cache()
        payload = {"label": "合成客户你好", "items": [1, 2]}
        calls = []

        def build():
            calls.append(1)
            return payload

        first = cache.get_or_build("v1", build)
        for _ in range(20):
            require(cache.get_or_build("v1", build) is first, "response not reused")
        require(len(calls) == 1, "unchanged key rebuilt")
        require(first.body == '{"label":"合成客户你好","items":[1,2]}'.encode(), "JSON format")
        payload["items"].append(3)
        require(json.loads(first.body)["items"] == [1, 2], "builder data leaked")
        raises(FrozenInstanceError, lambda: setattr(first, "body", b"changed"))

    def concurrent_singleflight():
        clock = Clock()
        cache = Cache(clock=clock)
        calls = []
        for expected in (1, 2):
            barrier = threading.Barrier(threads + 1)
            entered = threading.Event()
            release = threading.Event()

            def build():
                calls.append(1)
                entered.set()
                require(release.wait(5), "builder release timeout")
                return {"version": expected}

            def request():
                barrier.wait(timeout=5)
                return cache.get_or_build("same", build)

            with ThreadPoolExecutor(max_workers=threads) as pool:
                futures = [pool.submit(request) for _ in range(threads)]
                barrier.wait(timeout=5)
                try:
                    require(entered.wait(5), "builder never started")
                finally:
                    release.set()
                results = [future.result(timeout=5) for future in futures]
            require(len(calls) == expected, "parallel builder ran more than once")
            require(all(result is results[0] for result in results), "different cached objects")
            clock.now += 30

    def key_replacement():
        cache = Cache()
        calls = []

        def request(key):
            def build():
                calls.append(key)
                return {"scope": key}
            return cache.get_or_build(key, build)

        first = request("synthetic-A")
        second = request("synthetic-B")
        third = request("synthetic-A")
        require(calls == ["synthetic-A", "synthetic-B", "synthetic-A"], "not one slot")
        require(first is not third, "older version remained cached")
        require(json.loads(second.body)["scope"] == "synthetic-B", "cross-key leak")

    def ttl_does_not_slide():
        clock = Clock()
        cache = Cache(clock=clock)
        build = lambda: {"built_at": clock.now}
        first = cache.get_or_build("ttl", build)
        for clock.now in (110, 120, 129.99):
            require(cache.get_or_build("ttl", build) is first, "10-second polling rebuilt")
        clock.now = 130
        second = cache.get_or_build("ttl", build)
        require(second is not first, "TTL boundary ignored")
        clock.now = 159
        require(cache.get_or_build("ttl", build, 60) is second, "unexpected early expiry")
        clock.now = 160
        require(cache.get_or_build("ttl", build, 60) is not second, "hit extended original TTL")

    def explicit_expiry_and_version_only():
        clock = Clock()
        cache = Cache(clock=clock)
        build = lambda: {"built_at": clock.now}
        first = cache.get_or_build("deadline", build, None, expires_at=150)
        clock.now = 149
        require(cache.get_or_build("deadline", build, None, expires_at=150) is first, "early deadline")
        clock.now = 150
        require(cache.get_or_build("deadline", build, None, expires_at=200) is not first, "deadline lost")
        permanent = cache.get_or_build("version-only", build, None)
        clock.now += 100000
        require(cache.get_or_build("version-only", build, None) is permanent, "version-only expired")
        shorter = cache.get_or_build("shorter", build, 30, expires_at=clock.now + 5)
        clock.now += 5
        require(cache.get_or_build("shorter", build, 30) is not shorter, "earliest limit ignored")

    def exceptions_preserve_and_recover():
        clock = Clock()
        cache = Cache(clock=clock)
        original = cache.get_or_build("A", lambda: {"scope": "A"})

        def fail():
            raise RuntimeError("synthetic builder failure")

        raises(RuntimeError, lambda: cache.get_or_build("B", fail))
        require(cache.get_or_build("A", fail) is original, "failure replaced prior cache")
        raises(TypeError, lambda: cache.get_or_build("B", lambda: {"invalid": object()}))
        require(cache.get_or_build("A", fail) is original, "encoding failure replaced cache")
        recovered = cache.get_or_build("B", lambda: {"scope": "B"})
        require(json.loads(recovered.body)["scope"] == "B", "recovery cross-key leak")
        clock.now += 30
        raises(RuntimeError, lambda: cache.get_or_build("B", fail))
        refreshed = cache.get_or_build("B", lambda: {"scope": "B", "refreshed": True})
        require(refreshed is not recovered, "expired cache returned after error")

    def concurrent_crosskey_and_error_wakeup():
        cache = Cache()
        entered = threading.Event()
        release = threading.Event()
        active = 0
        maximum = 0
        lock = threading.Lock()

        def request(key):
            def build():
                nonlocal active, maximum
                with lock:
                    active += 1
                    maximum = max(maximum, active)
                try:
                    if key == "failure":
                        entered.set()
                        require(release.wait(5), "failure release timeout")
                        raise RuntimeError("synthetic concurrent failure")
                    return {"scope": key}
                finally:
                    with lock:
                        active -= 1
            return cache.get_or_build(key, build)

        with ThreadPoolExecutor(max_workers=threads) as pool:
            failed = pool.submit(request, "failure")
            try:
                require(entered.wait(5), "failing build did not enter")
                keys = [f"synthetic-{index % 2}" for index in range(threads - 1)]
                pending = [(key, pool.submit(request, key)) for key in keys]
            finally:
                release.set()
            raises(RuntimeError, lambda: failed.result(timeout=5))
            for key, future in pending:
                require(json.loads(future.result(timeout=5).body)["scope"] == key, "cross-key leak")
        require(maximum == 1, "different-key builds overlapped")

    def encoding_etag_and_argument_edges():
        payload = {"items": [{"name": "合成客户", "status": "待处理"}] * 1000}
        first = Cache().get_or_build("large", lambda: payload)
        second = Cache().get_or_build("large", lambda: payload)
        require(gzip.decompress(first.gzip_body) == first.body, "gzip round trip failed")
        require(first.gzip_body == second.gzip_body, "gzip not deterministic")
        require(first.gzip_body[4:8] == b"\0\0\0\0", "gzip mtime not zero")
        require(len(first.gzip_body) < len(first.body) / 4, "synthetic compression too small")
        require(first.etag == f'W/"{hashlib.sha256(first.body).hexdigest()}"', "wrong weak ETag")
        cache = Cache()
        for invalid in (-1, float("nan"), float("inf")):
            raises(ValueError, lambda value=invalid: cache.get_or_build("invalid", lambda: {}, value))
        raises(ValueError, lambda: cache.get_or_build("invalid", lambda: {}, expires_at=float("nan")))
        zero = cache.get_or_build("zero", lambda: {}, 0)
        require(cache.get_or_build("zero", lambda: {}, 0) is not zero, "zero TTL cached")
        raises(RuntimeError, lambda: cache.get_or_build("recursive", lambda: cache.get_or_build("nested", lambda: {})))
        require(cache.get_or_build("recovered", lambda: {}).body == b"{}", "recursive error locked cache")
        print(f"  synthetic JSON={len(first.body)} bytes; gzip={len(first.gzip_body)} bytes "
              f"({100 * len(first.gzip_body) / len(first.body):.2f}%)")

    tests = [
        reuse_unicode_immutable,
        concurrent_singleflight,
        key_replacement,
        ttl_does_not_slide,
        explicit_expiry_and_version_only,
        exceptions_preserve_and_recover,
        concurrent_crosskey_and_error_wakeup,
        encoding_etag_and_argument_edges,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"PASS all {len(tests)} offline checks ({threads} worker threads)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module-path", default=USER_CONFIG["module_path"])
    parser.add_argument("--threads", type=int, default=USER_CONFIG["threads"])
    args = parser.parse_args()
    if args.threads < 2:
        parser.error("--threads must be at least 2")
    sys.dont_write_bytecode = True
    module = load_module(Path(args.module_path).resolve(strict=True))
    verify(module, args.threads)


if __name__ == "__main__":
    main()

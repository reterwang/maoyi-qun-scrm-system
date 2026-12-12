"""Bounded in-memory vision HTTP calls; no image or credential files."""
import json
import multiprocessing
import threading
import time
import urllib.request
import urllib.error
from contextlib import contextmanager

USER_CONFIG = {"concurrency": 3, "waiting": 12, "queue_seconds": 30,
               "total_seconds": 180, "call_seconds": 60, "max_calls": 6}
_admission = threading.BoundedSemaphore(USER_CONFIG["concurrency"] + USER_CONFIG["waiting"])
_active = threading.BoundedSemaphore(USER_CONFIG["concurrency"])
_keys_lock = threading.Lock()
_keys = set()


@contextmanager
def image_inflight(key):
    with _keys_lock:
        admitted = key not in _keys and len(_keys) < 12
        if admitted:
            _keys.add(key)
    try:
        yield admitted
    finally:
        if admitted:
            with _keys_lock:
                _keys.discard(key)


@contextmanager
def vision_slot():
    deadline = time.monotonic() + USER_CONFIG["total_seconds"]
    if not _admission.acquire(blocking=False):
        raise TimeoutError("vision_queue_full")
    acquired = False
    try:
        acquired = _active.acquire(timeout=min(USER_CONFIG["queue_seconds"], max(0, deadline-time.monotonic())))
        if not acquired:
            raise TimeoutError("vision_queue_timeout")
        yield deadline
    finally:
        if acquired:
            _active.release()
        _admission.release()


def _http_worker(pipe, url, body, headers, timeout):
    try:
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            content = response.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024:
            pipe.send((False, "vision_response_too_large"))
        else:
            pipe.send((True, content))
    except urllib.error.HTTPError as exc:
        # Keep diagnostics actionable without returning response bodies, request
        # headers, credentials, or image bytes to the parent process.
        pipe.send((False, f"vision_http_{int(exc.code)}"))
    except urllib.error.URLError as exc:
        reason = exc.reason
        winerror = getattr(reason, "winerror", None)
        suffix = f"_winerror_{winerror}" if winerror is not None else ""
        pipe.send((False, f"vision_network_{type(reason).__name__.lower()}{suffix}"))
    except PermissionError as exc:
        winerror = getattr(exc, "winerror", None)
        suffix = f"_winerror_{winerror}" if winerror is not None else ""
        pipe.send((False, "vision_permission_denied" + suffix))
    except Exception as exc:
        # Exception types are safe to expose and make packaging/spawn failures
        # distinguishable from a remote gateway outage.
        pipe.send((False, "vision_transport_" + type(exc).__name__.lower()))
    finally:
        pipe.close()


def bounded_request(url, body, headers, timeout):
    """Terminate the HTTP process, including slow streaming reads, on deadline."""
    if timeout <= 0:
        raise TimeoutError("vision_total_timeout")
    started = time.monotonic()
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_http_worker, args=(writer, url, body, headers, timeout), daemon=True)
    try:
        process.start()
        writer.close()
        if not reader.poll(max(0, timeout - (time.monotonic()-started))):
            raise TimeoutError("vision_call_timeout")
        ok, value = reader.recv()
        if time.monotonic()-started >= timeout:
            raise TimeoutError("vision_call_timeout")
        if not ok:
            raise OSError(value)
        return json.loads(value.decode("utf-8"))
    finally:
        reader.close()
        writer.close()
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
            process.join(timeout=0.5)
            if process.is_alive():
                process.kill()
                process.join(timeout=0.5)
            if not process.is_alive():
                process.close()

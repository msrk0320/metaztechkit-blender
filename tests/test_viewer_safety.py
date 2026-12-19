"""Browser safety of the GLB viewer, without a real browser: renders end every process they start (on Windows
through a job object), renders are limited, and the page is never opened twice.
blender -b --factory-startup --python-exit-code 1 --python tests/test_viewer_safety.py  (or plain python 3.11+)"""
import ctypes
import importlib.util
import os
import stat
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

here = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("mz_links", here.parent / "metaztechkit" / "links.py")
links = importlib.util.module_from_spec(spec)
spec.loader.exec_module(links)

td = Path(tempfile.mkdtemp())
pids = td / "pids"
pids.mkdir()
os.environ["MZ_PIDS"] = str(pids)
fake = here / "helpers" / "fake_browser.py"
if os.name == "nt":  # a .cmd, so the tree is cmd -> python -> 3 helpers, all of which must end
    browser = td / "browser.cmd"
    browser.write_text(f'@"{sys.executable}" "{fake}" %*\r\n', encoding="utf-8")
else:
    browser = td / "browser"
    browser.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n', encoding="utf-8")
    browser.chmod(browser.stat().st_mode | stat.S_IEXEC)


def alive(pid: int) -> bool:
    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
        k32.CloseHandle(ctypes.c_void_p(h))
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie is ended, only not yet reaped
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] != "Z"
    except (OSError, IndexError):
        return True


def leftovers(started: int) -> list[int]:
    for _ in range(40):
        found = [int(p.name) for p in pids.iterdir()]
        if len(found) >= started and not any(alive(p) for p in found):
            break
        time.sleep(0.25)
    return [p for p in (int(p.name) for p in pids.iterdir()) if alive(p)]


sku = "MAYA00000001"
(td / sku).mkdir()
(td / sku / f"{sku}_HP.glb").write_bytes(b"glTF")
v = links.GlbViewer()
url = v.show(td, sku)
v.browser = str(browser)
try:
    # 1. a render ends the browser and all its helpers
    for i in range(3):
        assert v.render("HP", "front") == b"\x89PNGfake"
        assert not leftovers(4 * (i + 1)), ("leftover processes after a render", i)
    print("PASS renders leave no processes")
    if os.name == "nt":
        tree = links._ProcessTree([str(browser), "x"])
        assert tree.job, "the browser must run in a job object"
        tree.end()
        print("PASS the browser runs in a job object")

    # 2. a hung render times out and is still cleaned up
    links.RENDER_TIMEOUT = 5
    os.environ["MZ_HANG"] = "1"
    try:
        v.render("HP", "front")
        raise SystemExit("a hung render must fail")
    except RuntimeError as e:
        assert "5 seconds" in str(e), e
    del os.environ["MZ_HANG"]
    assert not leftovers(16) and v.shot is None
    print("PASS a hung render stops and leaves no processes")

    # 3. a browser that cannot start leaves nothing behind
    v.browser = str(td / "missing.exe")
    try:
        v.render("HP", "front")
        raise SystemExit("a missing browser must fail")
    except OSError:
        pass
    assert v.shot is None and not v.render_lock.locked()
    v.browser = str(browser)
    print("PASS a browser that cannot start leaves nothing behind")

    # 4. the hidden render browser is not an open page
    assert not v.page_open()
    print("PASS a render is not an open page")

    # 5. at most RENDER_LIMIT renders a minute (5 so far, the failed start included)
    links.RENDER_LIMIT = (7, 60)
    n = 0
    try:
        for _ in range(10):
            v.render("HP", "front")
            n += 1
        raise SystemExit("the rate limit was not applied")
    except ValueError as e:
        assert "Wait a minute" in str(e), e
    assert n == 2, n
    assert not leftovers(24)
    print("PASS renders are rate limited")

    # 6. the page is opened once, never while a tab is open, also in the background, and again once it is closed
    def bye(page):
        urllib.request.urlopen(urllib.request.Request(url + f"bye?page={page}", data=b"")).read()

    assert v.should_open() and not v.should_open()
    urllib.request.urlopen(url + "state?page=a").read()
    v.opened -= 60
    assert not v.should_open(), "a tab is open"
    v.pages["a"] -= 70  # in the background, it asks only once a minute
    assert not v.should_open(), "a background tab is still open"
    bye("a")
    assert v.should_open(), "the tab was closed"
    assert not v.should_open(), "never twice in OPEN_GAP"
    urllib.request.urlopen(url + "state?page=b").read()
    v.pages["b"] -= links.PAGE_ALIVE + 1  # silent for long: the browser was killed and could not say bye
    v.opened -= 60
    assert v.should_open()
    for i in range(200):  # whatever asks, the list of pages stays small
        urllib.request.urlopen(url + f"state?page={i}").read()
    assert len(v.pages) <= 50
    print("PASS the viewer page opens at most once and never while a tab is open")
finally:
    v.stop()
print("VIEWER SAFETY TEST PASSED")

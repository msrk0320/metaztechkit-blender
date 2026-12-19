"""Stands in for Edge in test_viewer_safety: starts lingering helper processes, as a browser does, then hands in a
PNG like viewer.html (unless MZ_HANG is set). Every process it starts writes its pid into MZ_PIDS."""
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

pids = os.environ["MZ_PIDS"]
url = sys.argv[-1]
helper = f"import os,time; open(os.path.join({pids!r}, str(os.getpid())), 'w').close(); time.sleep(600)"
for _ in range(3):
    subprocess.Popen([sys.executable, "-c", helper])
open(os.path.join(pids, str(os.getpid())), "w").close()
q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
base = url.split("?")[0]
ua = {"User-Agent": "Mozilla/5.0 HeadlessEdg/131"}
urllib.request.urlopen(urllib.request.Request(base + "state", headers=ua)).read()
if not os.environ.get("MZ_HANG"):
    req = urllib.request.Request(f"{base}shot/{q['shot']}", data=b"\x89PNGfake", method="POST", headers=ua)
    urllib.request.urlopen(req).read()
time.sleep(600)

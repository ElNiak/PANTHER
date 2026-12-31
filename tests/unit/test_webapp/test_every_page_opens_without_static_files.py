"""The web app starts, each page opens, and none asks for a file under /static.

PANTHER ships no static files of its own, so nothing may be served there. The
app runs in a process of its own, because its pages stay registered with NiceGUI
until the process ends. NiceGUI's own files lie under ``/_nicegui``.
"""

import json
import os
import subprocess
import sys

OPEN_EACH_PAGE = """\
import asyncio
import json
import sys

from nicegui import app, run
from nicegui.testing import user_simulation

from panther.webapp.app import create_app
from panther.webapp.components.layout import NAV_ITEMS

# No page here needs NiceGUI's pool of processes, which some sandboxes refuse
run.setup = lambda: None


async def main():
    async with user_simulation() as user:
        create_app(output_dir=sys.argv[1])
        pages = {}
        for address, _, _ in NAV_ITEMS:
            answer = await user.http_client.get(address)
            pages[address] = [answer.status_code, answer.text]
        served = [getattr(route, "path", "") for route in app.routes]
    with open(sys.argv[2], "w", encoding="utf-8") as report:
        json.dump({"pages": pages, "served": served}, report)


asyncio.run(main())
"""


def test_every_page_opens_and_none_asks_for_a_static_file(tmp_path):
    """Each address of the menu answers with 200."""
    report = tmp_path / "report.json"
    done = subprocess.run(
        [sys.executable, "-c", OPEN_EACH_PAGE, str(tmp_path), str(report)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    found = json.loads(report.read_text(encoding="utf-8"))

    assert {"/", "/config", "/topology"} <= found["pages"].keys()
    assert [status for status, _ in found["pages"].values()] == [200] * len(
        found["pages"]
    )
    asking = [name for name, (_, text) in found["pages"].items() if '"/static' in text]
    assert asking == []
    assert [path for path in found["served"] if path.startswith("/static")] == []

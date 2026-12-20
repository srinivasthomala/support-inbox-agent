"""Full-page screenshots of the dashboard into docs/, using headless Microsoft Edge.

    venv/Scripts/python scripts/screenshots.py                  # the local demo server
    venv/Scripts/python scripts/screenshots.py --base http://127.0.0.1:8000 --password <pw>

Signs in by setting the dashboard's session cookie directly (made with the
same password the server uses), then saves one PNG per page. Standard library
only: it speaks Edge's DevTools protocol over a tiny WebSocket client.
"""
import argparse
import base64
import shutil
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.dashboard import COOKIE, make_session  # noqa: E402

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
PAGES = {  # file name: path
    "client-home.png": "/dashboard",
    "dashboard-overview.png": "/dashboard/support",
    "dashboard-activity.png": "/dashboard/activity",
    "dashboard-approvals.png": "/dashboard/approvals",
    "dashboard-email-steps.png": "/dashboard/activity/{refund}",
    "client-home-leads-tab.png": "/dashboard?agent=leads",
    "leads-overview.png": "/dashboard/leads",
    "leads-list.png": "/dashboard/leads/list",
    "lead-steps-offer-waiting.png": "/dashboard/leads/{corner}",
    "lead-steps-booked.png": "/dashboard/leads/{juniper}",
    "lead-steps-followups.png": "/dashboard/leads/{harbor}",
    "lead-approvals.png": "/dashboard/leads/approvals",
}
# --set live: the real records, copied by scripts/snapshot_live.py (personal details swapped).
LIVE_PAGES = {
    "live-client-home.png": "/dashboard?agent=leads",
    "live-leads-overview.png": "/dashboard/leads",
    "live-leads-list.png": "/dashboard/leads/list",
    "live-lead-steps.png": "/dashboard/leads/{lead}",
    "live-support-overview.png": "/dashboard/support?range=all",
    "live-support-refund.png": "/dashboard/activity/3",  # the first live refund, approved by a person in Slack
}


class WS:
    """Just enough of RFC 6455 for one local DevTools connection."""

    def __init__(self, url: str):
        host_port, path = url[len("ws://"):].split("/", 1)
        host, port = host_port.split(":")
        self.sock = socket.create_connection((host, int(port)))
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{path} HTTP/1.1\r\nHost: {host_port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        response = b""
        while b"\r\n\r\n" not in response:
            response += self.sock.recv(1)
        self.n = 0

    def send(self, method: str, **params) -> dict:
        self.n += 1
        payload = json.dumps({"id": self.n, "method": method, "params": params}).encode()
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", length)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", length)
        mask = os.urandom(4)
        self.sock.sendall(bytes(header) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        while True:
            msg = json.loads(self._recv())
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})

    def _read(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError("closed")
            data += chunk
        return data

    def _recv(self) -> str:
        message = b""
        while True:
            b1, b2 = self._read(2)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            message += self._read(length)
            if b1 & 0x80:
                return message.decode("utf-8")


def first_lead_id(base: str, cookie: str) -> dict:
    """The most recent lead on the list (the live snapshot's own lead)."""
    import re

    req = urllib.request.Request(f"{base}/dashboard/leads/list", headers={"Cookie": f"{COOKIE}={cookie}"})
    m = re.search(r"/dashboard/leads/(\d+)'>", urllib.request.urlopen(req).read().decode())
    if not m:
        raise SystemExit("No lead on the leads list.")
    return {"lead": m.group(1)}


def lead_ids(base: str, cookie: str) -> dict:
    """Find the demo leads by their headline on the leads list."""
    req = urllib.request.Request(f"{base}/dashboard/leads/list", headers={"Cookie": f"{COOKIE}={cookie}"})
    html = urllib.request.urlopen(req).read().decode()
    import re

    found = {}
    for key, needle in (("corner", "Corner Caf"), ("juniper", "Juniper Deli"), ("harbor", "Harbor Bistro")):
        m = re.search(r"/dashboard/leads/(\d+)'>[^<]*" + needle, html)
        if not m:
            raise SystemExit(f"Could not find the {needle} lead on the leads list. Rebuild demo.db first.")
        found[key] = m.group(1)
    req = urllib.request.Request(f"{base}/dashboard/activity", headers={"Cookie": f"{COOKIE}={cookie}"})
    m = re.search(r"/dashboard/activity/(\d+)'>[^<]*BRW-1038", urllib.request.urlopen(req).read().decode())
    if not m:
        raise SystemExit("Could not find the BRW-1038 refund email. Rebuild demo.db first.")
    found["refund"] = m.group(1)
    return found


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    parser.add_argument("--password", default=os.environ.get("DEMO_DASHBOARD_PASSWORD", "demo"))
    parser.add_argument("--out", default="docs")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--scale", type=float, default=1, help="device pixel ratio, e.g. 2 for retina shots")
    parser.add_argument("--set", choices=["demo", "live"], default="demo")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(exist_ok=True)
    cookie = make_session(args.password)
    pages = LIVE_PAGES if args.set == "live" else PAGES
    ids = first_lead_id(args.base, cookie) if args.set == "live" else lead_ids(args.base, cookie)

    profile = tempfile.mkdtemp(prefix="edge-shots-")
    edge = subprocess.Popen([EDGE, "--headless=new", "--remote-debugging-port=9333", f"--user-data-dir={profile}",
                             "--hide-scrollbars", "--force-device-scale-factor=1", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                tabs = json.load(urllib.request.urlopen("http://127.0.0.1:9333/json"))
                page = next(t for t in tabs if t["type"] == "page")
                break
            except Exception:
                time.sleep(0.2)
        ws = WS(page["webSocketDebuggerUrl"])
        ws.send("Network.enable")
        ws.send("Network.setCookie", name=COOKIE, value=cookie, url=args.base, path="/dashboard", httpOnly=True)
        for name, path in pages.items():
            ws.send("Emulation.setDeviceMetricsOverride", width=args.width, height=900, deviceScaleFactor=args.scale,
                    mobile=False)
            ws.send("Page.navigate", url=args.base + path.format(**ids))
            time.sleep(1.8)  # page and web fonts
            height = ws.send("Runtime.evaluate", expression="document.documentElement.scrollHeight",
                             returnByValue=True)["result"]["value"]
            ws.send("Emulation.setDeviceMetricsOverride", width=args.width, height=int(height),
                    deviceScaleFactor=args.scale, mobile=False)
            time.sleep(0.3)
            shot = ws.send("Page.captureScreenshot", format="png", captureBeyondViewport=True)
            (out / name).write_bytes(base64.b64decode(shot["data"]))
            print(f"saved {out / name} ({height}px)")
    finally:
        # Edge starts helper processes; end the whole tree, or a headless Edge keeps the port.
        # Edge hands off to processes outside its tree, so also stop any that use this run's profile.
        subprocess.run(["taskkill", "/PID", str(edge.pid), "/T", "/F"], capture_output=True)
        folder = Path(profile).name
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
                        f"Where-Object {{ $_.CommandLine -like '*{folder}*' }} | "
                        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"],
                       capture_output=True)
        time.sleep(0.5)
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    main()

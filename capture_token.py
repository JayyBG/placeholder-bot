#!/usr/bin/env python3
"""Auto-capture proxy: intercepts Fortnite v2 tokens and stacks them.

No other files needed — give this script to anyone.  They run it, launch
Fortnite for each account, and send you back captured_tokens.json.

Requirements:  pip install mitmproxy

First run:
    python capture_token.py --install-cert

Each session (can do multiple accounts in one run):
    python capture_token.py
    - Launch Fortnite from Xbox app
    - Script catches the token, kills Fortnite
    - Switch Xbox account, launch again
    - Repeat for each account
    - Ctrl+C when done
    - Send captured_tokens.json to the bot owner
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import time

LISTEN_PORT = int(os.getenv("CAPTURE_PORT", "8888"))
TARGET_URL = "/epic/oauth/v2/token"
TARGET_HOST = "api.epicgames.dev"
OUTPUT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captured_tokens.json")


def _decode_jwt(token):
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        seg = parts[1]
        seg += "=" * (-len(seg) % 4)
        return json.loads(base64.urlsafe_b64decode(seg))
    except Exception:
        return {}


def kill_fortnite():
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/IM", "FortniteClient-Win64-Shipping.exe"],
                       capture_output=True)
        subprocess.run(["taskkill", "/F", "/IM", "FortniteLauncher.exe"],
                       capture_output=True)
    else:
        subprocess.run(["pkill", "-f", "FortniteClient"], capture_output=True)


def load_captured():
    if not os.path.exists(OUTPUT_FILE):
        return {}
    with open(OUTPUT_FILE) as f:
        return json.load(f)


def save_captured(data):
    tmp = OUTPUT_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, OUTPUT_FILE)


def save_token(body):
    refresh = body.get("refresh_token", "")
    access = body.get("access_token", "")
    account_id = body.get("account_id", "")
    id_token = body.get("id_token", "")

    claims = _decode_jwt(refresh) if refresh else {}
    id_claims = _decode_jwt(id_token) if id_token else {}
    display_name = id_claims.get("dn") or id_claims.get("eadn") or claims.get("dn") or claims.get("eadn") or ""
    eat = claims.get("eat") or id_claims.get("eat") or ""

    store = load_captured()
    store[account_id] = {
        "refresh_token": refresh,
        "display_name": display_name,
        "eat": eat,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    save_captured(store)

    return account_id, display_name, eat


def install_cert():
    from mitmproxy.certs import CertStore
    cert_dir = os.path.expanduser("~/.mitmproxy")
    if not os.path.exists(os.path.join(cert_dir, "mitmproxy-ca-cert.pem")):
        print("[CERT] generating mitmproxy CA certificate...")
        os.makedirs(cert_dir, exist_ok=True)
        CertStore.from_store(cert_dir, "mitmproxy", 2048)

    pem_path = os.path.join(cert_dir, "mitmproxy-ca-cert.pem")
    cer_path = os.path.join(cert_dir, "mitmproxy-ca-cert.cer")

    if sys.platform == "win32":
        if os.path.exists(pem_path) and not os.path.exists(cer_path):
            import shutil
            shutil.copy2(pem_path, cer_path)
        print("[CERT] installing CA cert into Windows trust store...")
        result = subprocess.run(
            ["certutil", "-addstore", "-user", "Root", cer_path],
            capture_output=True, text=True,
        )
        if result.returncode == 0:
            print("[CERT] done — Windows trusts the proxy now")
        else:
            print(f"[CERT] certutil failed: {result.stderr.strip()}")
            print(f"[CERT] manually double-click and install: {cer_path}")
    else:
        print(f"[CERT] CA cert at: {pem_path}")
        print("[CERT] on macOS: open it in Keychain Access and trust it for SSL")
        print("[CERT] on Windows: copy to Windows and run:")
        print(f"       certutil -addstore -user Root mitmproxy-ca-cert.cer")


class TokenCapture:
    def __init__(self):
        self.count = 0

    def request(self, flow):
        host = flow.request.pretty_host or ""
        if "epicgames" in host or "epic" in host:
            print(f"[DEBUG] >> {flow.request.method} {host}{flow.request.path[:80]}")

    def response(self, flow):
        host = flow.request.pretty_host or ""
        if "epicgames" in host or "epic" in host:
            print(f"[DEBUG] << {flow.response.status_code} {host}{flow.request.path[:80]}")
        if TARGET_HOST not in host:
            return
        if TARGET_URL not in flow.request.path:
            return
        if flow.response.status_code != 200:
            return

        try:
            body = json.loads(flow.response.content)
        except (json.JSONDecodeError, ValueError):
            return

        if not body.get("refresh_token"):
            return

        self.count += 1
        account_id, display_name, eat = save_token(body)
        short = account_id[:12] if account_id else "?"

        print(f"\n{'='*60}")
        print(f"  TOKEN #{self.count} CAPTURED")
        print(f"  account:  {short}...")
        print(f"  name:     {display_name or '(unknown)'}")
        print(f"  eat:xbl:  {'YES' if eat == 'xbl' else 'NO — token may not work for crossplay'}")
        print(f"  saved to: {OUTPUT_FILE}")
        print(f"{'='*60}")

        print("\n[*] killing Fortnite...")
        kill_fortnite()
        time.sleep(2)

        existing = load_captured()
        print(f"\n[*] {len(existing)} account(s) captured so far:")
        for aid, entry in existing.items():
            print(f"    {aid[:12]}... {entry.get('display_name',''):<20s} eat={entry.get('eat','?')}")

        print(f"\n[*] switch Xbox account and launch Fortnite again, or Ctrl+C to stop")


def main():
    if "--install-cert" in sys.argv:
        install_cert()
        return 0

    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return 0

    existing = load_captured()
    if existing:
        print(f"[*] {len(existing)} account(s) already in {OUTPUT_FILE}")

    from mitmproxy import options
    from mitmproxy.tools.dump import DumpMaster

    print(f"[PROXY] listening on port {LISTEN_PORT}")
    print(f"[PROXY] make sure Windows proxy is set to 127.0.0.1:{LISTEN_PORT}")
    print(f"[PROXY] close Epic Games Launcher fully before starting")
    print(f"[PROXY] then launch Fortnite from Xbox app")
    print(f"[PROXY] Ctrl+C to stop\n")

    async def _run_proxy():
        opts = options.Options(listen_port=LISTEN_PORT)
        m = DumpMaster(opts, with_dumper=False)
        m.addons.add(TokenCapture())
        await m.run()

    try:
        asyncio.run(_run_proxy())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main() or 0)

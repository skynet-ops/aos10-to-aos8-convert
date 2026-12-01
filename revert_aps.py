#!/usr/bin/env python3
"""Convert AOS 10 APs back to a campus AOS 8 controller by SSH.

Runs `convert-aos-ap cap <controller>` on each AP, many APs in parallel.
Dry run by default: logs in and shows the AP version only. Add --apply to convert.

  pip install netmiko
  export AP_USER=admin AP_PASS=...
  ./revert_aps.py --controller 10.1.1.1 --aps-file aps.csv            # dry run
  ./revert_aps.py --controller 10.1.1.1 --aps-file aps.csv --apply

aps.csv: one AP per line: ip[,username,password]  ('#' comments allowed).
Per-AP credentials override AP_USER / AP_PASS.
"""
import argparse
import getpass
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from netmiko import ConnectHandler

CMD = "convert-aos-ap cap {controller}"


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def send(conn, cmd, wait=5):
    """Send a command and answer any y/n or yes/no confirmation."""
    out = conn.send_command_timing(cmd, read_timeout=30, last_read=wait)
    for _ in range(3):
        low = out.lower()
        if "[y/n]" in low or "(y/n)" in low:
            out += conn.send_command_timing("y", read_timeout=30, last_read=wait)
        elif "yes/no" in low:
            out += conn.send_command_timing("yes", read_timeout=30, last_read=wait)
        else:
            break
    return out


def convert(ap, args):
    ip, user, pw = ap
    try:
        conn = ConnectHandler(device_type="generic", host=ip, username=user, password=pw,
                              port=args.port, timeout=30, banner_timeout=30,
                              auth_timeout=30, fast_cli=False)
    except Exception as e:
        return ip, "login-failed", str(e).splitlines()[0][:120]
    try:
        ver = conn.send_command_timing("show version", read_timeout=30, last_read=3)
        info = " | ".join(l.strip() for l in ver.splitlines()
                          if "version" in l.lower() or "ap model" in l.lower())[:160]
        if not args.apply:
            return ip, "dry-run-ok", info
        out = send(conn, CMD.format(controller=args.controller))
        low = out.lower()
        if any(w in low for w in ("invalid", "error", "fail", "not supported")):
            return ip, "command-failed", out.strip().splitlines()[-1][:160] if out.strip() else ""
        return ip, "sent", "AP should reboot and join " + args.controller
    except Exception as e:
        # The AP may drop SSH as it reboots after the command was accepted.
        return ip, ("sent-disconnected" if args.apply else "error"), str(e).splitlines()[0][:120]
    finally:
        try:
            conn.disconnect()
        except Exception:
            pass


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--controller", required=True, help="AOS 8 controller IP or FQDN")
    p.add_argument("--aps-file", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--workers", type=int, default=10)
    p.add_argument("--port", type=int, default=22)
    args = p.parse_args()

    user = os.environ.get("AP_USER")
    pw = os.environ.get("AP_PASS")
    aps = []
    for line in open(args.aps_file):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        f = [x.strip() for x in line.split(",")]
        u = f[1] if len(f) > 1 and f[1] else user
        w = f[2] if len(f) > 2 and f[2] else pw
        aps.append((f[0], u, w))
    if any(a[1] is None for a in aps):
        user = input("AP username: ")
        pw = getpass.getpass("AP password: ")
        aps = [(a[0], a[1] or user, a[2] or pw) for a in aps]

    log(f"{len(aps)} AP(s), controller {args.controller}, {'APPLY' if args.apply else 'dry run'}")
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(convert, a, args): a[0] for a in aps}
        for f in as_completed(futs):
            r = f.result()
            results.append(r)
            log(f"{r[0]:18s} {r[1]:18s} {r[2]}")

    print("\nSummary")
    for ip, status, note in sorted(results):
        print(f"  {ip:18s} {status:18s} {note}")
    ok = ("dry-run-ok", "sent", "sent-disconnected")
    return 0 if all(r[1] in ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())

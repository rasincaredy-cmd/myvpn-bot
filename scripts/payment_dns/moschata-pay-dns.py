#!/usr/bin/python3
import http.client
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.parse
import uuid


def update():
    route = json.loads(subprocess.check_output(
        ["/usr/sbin/ip", "-j", "-4", "route", "get", "1.1.1.1"]
    ))[0]
    ip = ipaddress.IPv4Address(route["prefsrc"])
    if not ip.is_global or ip.is_multicast or route["dev"] != "ens3":
        raise ValueError("unexpected route")
    secret = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "token").read_text().strip()
    token = str(uuid.UUID(secret))
    query = urllib.parse.urlencode(dict(domains="moschata-pay", token=token, ip=str(ip)))
    conn = http.client.HTTPSConnection("www.duckdns.org", timeout=12)
    try:
        conn.request("GET", "/update?" + query)
        response = conn.getresponse()
        if response.status != 200 or response.read(64).strip() != b"OK":
            raise RuntimeError("update rejected")
    finally:
        conn.close()
    print("DuckDNS accepted", ip)


if __name__ == "__main__":
    try:
        update()
    except Exception as error:
        sys.exit("DuckDNS update failed: " + type(error).__name__)

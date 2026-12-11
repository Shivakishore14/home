"""Automatic LAN rediscovery for Klipper/Moonraker printers when DHCP changes IP."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

LOG = logging.getLogger(__name__)

IPV4_RE = re.compile(r"\b((?:\d{1,3}\.){3}\d{1,3})\b")
MAC_RE = re.compile(r"\b([0-9a-fA-F]{1,2}(?::[0-9a-fA-F]{1,2}){5})\b")


def normalize_mac(mac: str) -> str:
    """Normalize MAC addresses (including macOS unpadded hex like aa:bb:cc:0:11:22)."""
    cleaned = mac.strip().lower().replace("-", ":")
    parts = cleaned.split(":")
    if len(parts) != 6:
        return ""
    try:
        return ":".join(f"{int(p, 16):02x}" for p in parts)
    except ValueError:
        return ""


def replace_url_host(url: str, new_host: str) -> str:
    """Replace only the hostname in an HTTP(S) URL, preserving port/path/query."""
    if not url:
        return url
    parsed = urllib.parse.urlsplit(url)
    if not parsed.hostname:
        return url
    netloc = new_host
    if parsed.port is not None:
        netloc = f"{new_host}:{parsed.port}"
    if parsed.username:
        auth = parsed.username
        if parsed.password:
            auth = f"{auth}:{parsed.password}"
        netloc = f"{auth}@{netloc}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def verify_moonraker_host(
    ip: str,
    port: int = 7125,
    expected_hostname: str = "",
    timeout: float = 2.5,
) -> str | None:
    """Verify ip:port serves Moonraker and (if specified) matches expected_hostname.

    Returns the printer's reported hostname on success, or None.
    """
    url = f"http://{ip}:{port}/printer/info"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None

    result = data.get("result")
    if not isinstance(result, dict):
        return None
    hostname = str(result.get("hostname") or "").strip()
    if expected_hostname:
        want = expected_hostname.removesuffix(".local").lower()
        if hostname.lower() != want:
            return None
    return hostname or ip


def resolve_mdns(hostname: str, timeout: float = 2.5) -> str | None:
    """Resolve <hostname>.local via macOS dns-sd (fast, bypasses Tailscale MagicDNS) or getaddrinfo."""
    if not hostname:
        return None
    fqdn = hostname if hostname.endswith(".local") else f"{hostname}.local"

    if sys.platform == "darwin":
        ip = _resolve_via_dns_sd(fqdn, timeout=timeout)
        if ip:
            return ip

    try:
        infos = socket.getaddrinfo(fqdn, None, socket.AF_INET)
        if infos:
            return str(infos[0][4][0])
    except OSError:
        pass
    return None


def _resolve_via_dns_sd(fqdn: str, timeout: float = 2.5) -> str | None:
    """Run macOS `dns-sd -G v4 <fqdn>` briefly and parse the first IPv4 record."""
    try:
        proc = subprocess.Popen(
            ["dns-sd", "-G", "v4", fqdn],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError:
        return None

    try:
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                out, _ = proc.communicate(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, _ = proc.communicate()
    except OSError:
        return None

    return parse_dns_sd_output(out)


def parse_dns_sd_output(output: str) -> str | None:
    for line in output.splitlines():
        if "Add" not in line:
            continue
        for match in IPV4_RE.findall(line):
            if not match.startswith("127.") and match != "0.0.0.0":
                return match
    return None


def lookup_arp_mac(target_mac: str) -> str | None:
    """Find an IPv4 address matching target_mac in the local OS ARP table."""
    want = normalize_mac(target_mac)
    if not want:
        return None
    try:
        out = subprocess.check_output(["arp", "-an"], stderr=subprocess.DEVNULL, text=True, timeout=3.0)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_arp_output(out, want)


def parse_arp_output(output: str, target_mac: str) -> str | None:
    want = normalize_mac(target_mac)
    if not want:
        return None
    for line in output.splitlines():
        mac_match = MAC_RE.search(line)
        ip_match = IPV4_RE.search(line)
        if not mac_match or not ip_match:
            continue
        if normalize_mac(mac_match.group(1)) == want:
            return ip_match.group(1)
    return None


def scan_subnet_moonraker(
    seed_ip: str,
    port: int = 7125,
    expected_hostname: str = "",
    connect_timeout: float = 0.35,
) -> str | None:
    """Scan the /24 subnet of seed_ip for an open Moonraker port matching expected_hostname."""
    try:
        net = ipaddress.ip_network(f"{seed_ip}/24", strict=False)
    except ValueError:
        return None

    candidates: list[str] = []

    def _probe(ip_str: str) -> str | None:
        try:
            with socket.create_connection((ip_str, port), timeout=connect_timeout):
                return ip_str
        except OSError:
            return None

    hosts = [str(h) for h in net.hosts()]
    with ThreadPoolExecutor(max_workers=64) as pool:
        futures = [pool.submit(_probe, h) for h in hosts]
        for fut in as_completed(futures):
            hit = fut.result()
            if hit:
                candidates.append(hit)

    for ip in candidates:
        if verify_moonraker_host(ip, port=port, expected_hostname=expected_hostname):
            return ip
    return None


def discover_printer_ip(
    *,
    current_host: str,
    moonraker_port: int = 7125,
    expected_hostname: str = "",
    printer_mac: str = "",
) -> tuple[str, str] | None:
    """Try mDNS -> ARP MAC lookup -> /24 Moonraker scan to locate the printer.

    Returns (ip, method) if a reachable Moonraker printer is verified, else None.
    """
    if expected_hostname:
        mdns_ip = resolve_mdns(expected_hostname)
        if mdns_ip and verify_moonraker_host(mdns_ip, port=moonraker_port, expected_hostname=expected_hostname):
            return mdns_ip, "mdns"

    if printer_mac:
        arp_ip = lookup_arp_mac(printer_mac)
        if arp_ip and verify_moonraker_host(arp_ip, port=moonraker_port, expected_hostname=expected_hostname):
            return arp_ip, "arp"

    # Resolve seed IP for /24 scan (if current_host is already an IPv4 address).
    seed_ip = ""
    try:
        ipaddress.IPv4Address(current_host)
        seed_ip = current_host
    except ValueError:
        pass

    if seed_ip:
        scanned_ip = scan_subnet_moonraker(
            seed_ip,
            port=moonraker_port,
            expected_hostname=expected_hostname,
        )
        if scanned_ip:
            return scanned_ip, "subnet-scan"

    return None

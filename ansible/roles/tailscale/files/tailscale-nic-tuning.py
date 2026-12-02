#!/usr/bin/env python3
"""Apply Tailscale UDP GRO forwarding and wireless power tuning via SIOCETHTOOL."""

import array
import fcntl
from pathlib import Path
import re
import socket
import struct
import sys

SIOCETHTOOL = 0x8946
ETHTOOL_GSTRINGS = 0x0000001B
ETHTOOL_GSSET_INFO = 0x00000037
ETHTOOL_GFEATURES = 0x0000003A
ETHTOOL_SFEATURES = 0x0000003B
ETH_SS_FEATURES = 4

DESIRED_FEATURES = {
    "rx-udp-gro-forwarding": True,
    "rx-gro-list": False,
}

CANDIDATE_RE = re.compile(r"^(wlan|wl|en|eth)")
EXCLUDED_RE = re.compile(r"^(lo|tailscale|dae|virbr|veth|docker|podman|cni|tun|tap)")


def discover_interfaces():
    net_dir = Path("/sys/class/net")
    if not net_dir.is_dir():
        return []
    found = []
    for entry in sorted(net_dir.iterdir(), key=lambda p: p.name):
        name = entry.name
        if EXCLUDED_RE.match(name):
            continue
        if CANDIDATE_RE.match(name) or (entry / "device").exists():
            found.append(name)
    return found


def tune_ethtool_features(sock, ifname):
    if_bytes = ifname.encode()
    if len(if_bytes) >= 16:
        return False

    sset = array.array("B", struct.pack("IIQI", ETHTOOL_GSSET_INFO, 0, 1 << ETH_SS_FEATURES, 0))
    ifr = bytearray(struct.pack("16sP", if_bytes, sset.buffer_info()[0]))
    fcntl.ioctl(sock, SIOCETHTOOL, ifr)
    _, _, _, n_feat = struct.unpack("IIQI", sset.tobytes())
    if n_feat == 0:
        return False

    gstr = array.array(
        "B",
        struct.pack("III", ETHTOOL_GSTRINGS, ETH_SS_FEATURES, n_feat) + b"\x00" * (n_feat * 32),
    )
    ifr = bytearray(struct.pack("16sP", if_bytes, gstr.buffer_info()[0]))
    fcntl.ioctl(sock, SIOCETHTOOL, ifr)
    raw_names = gstr.tobytes()[12:]
    names = [raw_names[i * 32 : (i + 1) * 32].split(b"\x00", 1)[0].decode("ascii", "ignore") for i in range(n_feat)]

    blocks = (n_feat + 31) // 32
    gfeat = array.array("B", struct.pack("II", ETHTOOL_GFEATURES, blocks) + b"\x00" * (blocks * 16))
    ifr = bytearray(struct.pack("16sP", if_bytes, gfeat.buffer_info()[0]))
    fcntl.ioctl(sock, SIOCETHTOOL, ifr)
    raw_feat = gfeat.tobytes()[8:]

    valid = [0] * blocks
    requested = [0] * blocks
    needs_update = False

    for idx, feat_name in enumerate(names):
        if feat_name not in DESIRED_FEATURES:
            continue
        block_idx, bit_idx = divmod(idx, 32)
        bit_mask = 1 << bit_idx
        avail, _req, active, never_changed = struct.unpack_from("IIII", raw_feat, block_idx * 16)
        changeable = bool(avail & bit_mask) and not bool(never_changed & bit_mask)
        if not changeable:
            continue
        currently_active = bool(active & bit_mask)
        desired = DESIRED_FEATURES[feat_name]
        if currently_active != desired:
            valid[block_idx] |= bit_mask
            if desired:
                requested[block_idx] |= bit_mask
            needs_update = True

    if not needs_update:
        return False

    payload = bytearray(struct.pack("II", ETHTOOL_SFEATURES, blocks))
    for v_mask, r_mask in zip(valid, requested):
        payload.extend(struct.pack("II", v_mask, r_mask))
    sfeat = array.array("B", payload)
    ifr = bytearray(struct.pack("16sP", if_bytes, sfeat.buffer_info()[0]))
    fcntl.ioctl(sock, SIOCETHTOOL, ifr)
    return True


def tune_wireless_power(ifname):
    if_path = Path("/sys/class/net") / ifname
    if not (if_path / "wireless").exists():
        return False
    pwr_control = if_path / "device/power/control"
    if not pwr_control.is_file():
        return False
    current = pwr_control.read_text(encoding="utf-8").strip()
    if current == "on":
        return False
    pwr_control.write_text("on\n", encoding="utf-8")
    return True


def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else discover_interfaces()
    if not targets:
        return 0

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for ifname in targets:
            changed = False
            try:
                if tune_ethtool_features(sock, ifname):
                    changed = True
            except OSError:
                pass
            try:
                if tune_wireless_power(ifname):
                    changed = True
            except OSError:
                pass
            print(f"{'CHANGED' if changed else 'UNCHANGED'}:{ifname}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

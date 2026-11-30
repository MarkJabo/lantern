"""
Signal strength (RSSI) of connected Bluetooth devices, straight from the
controller chip.

BlueZ only reports RSSI while it's scanning, never for a device that's
already connected. The HCI command Read RSSI does, and the kernel lets any
user send it on a raw HCI socket (it's on the read-only allowlist), so no
root is needed. The value is the link's strength as the Pi's radio hears it,
in dBm (-40 is excellent, -90 is about to drop).

Bluetooth LE links (Xbox controllers, most mice) report real dBm. Classic
links (PlayStation controllers, most keyboards) report how far the signal is
from the chip's "golden receive range" instead: 0 means inside it, -8 means
8 dB below its lower edge. The spec puts that edge around -56 dBm, so dBm is
estimated from it and marked as approximate.

Also lists the Bluetooth adapters (built-in or USB) for adapter support.
"""

import array
import os
import select
import socket
import struct
import time

try:
    import fcntl
except ImportError:  # not Linux (mock mode on a dev PC)
    fcntl = None

HCIGETCONNLIST = 0x800448D4   # _IOR('H', 212, int)
HCIGETDEVINFO = 0x800448D3    # _IOR('H', 211, int)
OP_READ_RSSI = (0x05 << 10) | 0x0005
EVT_CMD_COMPLETE = 0x0E
EVT_CMD_STATUS = 0x0F
MAX_CONN = 10
CONN_INFO = struct.Struct("<H6sBBHI")  # handle, bdaddr, type, out, state, link_mode


def _mac(raw):
    return ":".join(f"{b:02X}" for b in reversed(raw))


def _open(dev_id):
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    s.bind((dev_id,))
    return s


def connections(dev_id=0):
    """[(mac, handle, link_type)] for the adapter's open connections.
    link_type: 1 = classic (ACL), 0x80 = Bluetooth LE."""
    if fcntl is None or not hasattr(socket, "AF_BLUETOOTH"):
        raise OSError("no Bluetooth sockets here")
    s = _open(dev_id)
    try:
        buf = array.array("B", struct.pack("<HH", dev_id, MAX_CONN) + b"\0" * (CONN_INFO.size * MAX_CONN))
        fcntl.ioctl(s.fileno(), HCIGETCONNLIST, buf, True)
        raw = buf.tobytes()
        n = struct.unpack_from("<H", raw, 2)[0]
        out = []
        for i in range(min(n, MAX_CONN)):
            handle, bd, ltype, _out, _state, _mode = CONN_INFO.unpack_from(raw, 4 + i * CONN_INFO.size)
            out.append((_mac(bd), handle, ltype))
        return out
    finally:
        s.close()


def _read_rssi(s, handle, timeout=0.5):
    s.send(struct.pack("<BHBH", 0x01, OP_READ_RSSI, 2, handle))
    end = time.monotonic() + timeout
    while True:
        left = end - time.monotonic()
        if left <= 0 or not select.select([s], [], [], left)[0]:
            return None
        pkt = s.recv(260)
        if len(pkt) < 3 or pkt[0] != 0x04:
            continue
        evt = pkt[1]
        if evt == EVT_CMD_STATUS and len(pkt) >= 7 and struct.unpack_from("<H", pkt, 5)[0] == OP_READ_RSSI:
            return None  # refused (status event instead of a result)
        if evt != EVT_CMD_COMPLETE or len(pkt) < 10:
            continue
        opcode = struct.unpack_from("<H", pkt, 4)[0]
        if opcode != OP_READ_RSSI:
            continue
        status, h, rssi = struct.unpack_from("<BHb", pkt, 6)
        if h != handle:
            continue
        return rssi if status == 0 and rssi != 127 else None


LE_LINK = 0x80
GOLDEN_LOW, GOLDEN_HIGH = -56, -36  # typical edges of the classic golden range


def rssi_all(dev_id=0):
    """{MAC: (raw value, link type)} for every connected device on the adapter.
    Empty on any error."""
    try:
        conns = connections(dev_id)
    except OSError:
        return {}
    if not conns:
        return {}
    out = {}
    try:
        s = _open(dev_id)
    except OSError:
        return {}
    try:
        # Only let command results through to this socket.
        flt = struct.pack("<IQHxx", 1 << 0x04, (1 << EVT_CMD_COMPLETE) | (1 << EVT_CMD_STATUS), 0)
        s.setsockopt(socket.SOL_HCI, socket.HCI_FILTER, flt)
        for mac, handle, ltype in conns:
            try:
                v = _read_rssi(s, handle)
            except OSError:
                v = None
            if v is not None:
                out[mac] = (v, ltype)
    finally:
        s.close()
    return out


# Chips that report a classic link's RSSI in plain dBm instead of relative to
# the golden range (Bluetooth SIG company IDs: Intel, MediaTek, Realtek).
# Broadcom/Cypress (the Pi's own radio) report golden-range values.
ABSOLUTE_RSSI = {2, 70, 93}
OP_READ_LOCAL_VERSION = (0x04 << 10) | 0x0001


def manufacturer(dev_id=0):
    """The adapter chip's Bluetooth SIG company ID (HCI Read Local Version
    Information, allowed without root), or None."""
    try:
        s = _cmd_socket(dev_id)
    except OSError:
        return None
    try:
        st, data = _command(s, OP_READ_LOCAL_VERSION, b"")
        if st == 0 and len(data) >= 6:
            return struct.unpack_from("<H", data, 4)[0]  # hci_ver, hci_rev(2), lmp_ver, manufacturer(2)
    except OSError:
        pass
    finally:
        s.close()
    return None


def strength(raw, link_type, absolute=False):
    """{"dbm", "approx", "bars" 0-4, "weak"} for one link's reading.
    absolute: the chip reports classic links in dBm too (see ABSOLUTE_RSSI)."""
    if raw is None:
        return None
    if link_type == LE_LINK or absolute:
        dbm, approx = raw, False
    else:
        dbm = GOLDEN_HIGH + raw if raw > 0 else GOLDEN_LOW + raw
        approx = True
    return {"dbm": dbm, "approx": approx, "bars": bars(dbm), "weak": dbm < -78}


def bars(dbm):
    """0-4 bars for a link's RSSI. Controllers start lagging below about -80."""
    if dbm is None:
        return 0
    for limit, n in ((-60, 4), (-70, 3), (-80, 2), (-88, 1)):
        if dbm >= limit:
            return n
    return 0


def adapters(sys_root="/sys"):
    """[{"name": "hci0", "bus": "usb"|"uart"|..., "usb": {...}|None}] for every
    Bluetooth adapter, built-in (the Pi 5's is on a UART) or USB."""
    from pathlib import Path
    out = []
    for a in sorted(Path(sys_root, "class/bluetooth").glob("hci[0-9]*")):
        if ":" in a.name:
            continue  # a connection, not an adapter
        try:
            dev = (a / "device").resolve()
        except OSError:
            continue
        info = {"name": a.name, "bus": "uart" if "serial" in str(dev) else "other", "usb": None}
        # The USB device is the interface's parent (…/1-1/1-1:1.0 -> …/1-1).
        for node in (dev, dev.parent):
            if (node / "idVendor").exists():
                rd = lambda f: (node / f).read_text().strip() if (node / f).exists() else ""
                info["bus"] = "usb"
                info["usb"] = {"vendor": rd("idVendor"), "product_id": rd("idProduct"),
                               "product": rd("product") or "USB Bluetooth adapter",
                               "manufacturer": rd("manufacturer"), "path": node.name}
                break
        out.append(info)
    return out


# ------------------------------------------------------------------ rfkill
# systemd-rfkill saves each radio's block state per port and restores it when
# the radio appears, so an adapter that was blocked once comes back blocked on
# every plug-in, and BlueZ won't power a blocked adapter. Before Lantern powers
# an adapter on, it clears that adapter's soft block (never a hard block: that's
# a physical switch). logind lets the user at the Pi's screen write /dev/rfkill.
RFKILL_EVENT = struct.Struct("=IBBBB")  # idx, type, op, soft, hard
RFKILL_OP_CHANGE = 2


def rfkill_state(name, sys_root="/sys"):
    """{"index", "soft", "hard"} for an adapter's rfkill switch, or None."""
    from pathlib import Path
    for sw in sorted(Path(sys_root, "class/bluetooth", name).glob("rfkill*")):
        try:
            rd = lambda f: int((sw / f).read_text().strip())  # noqa: E731
            return {"index": rd("index"), "soft": bool(rd("soft")), "hard": bool(rd("hard"))}
        except (OSError, ValueError):
            continue
    return None


def unblock(name, sys_root="/sys", dev="/dev/rfkill"):
    """Clear an adapter's soft block: "unblocked", "not blocked" or "hard blocked".
    Raises OSError when /dev/rfkill can't be written."""
    st = rfkill_state(name, sys_root)
    if not st or not (st["soft"] or st["hard"]):
        return "not blocked"
    if st["hard"]:
        return "hard blocked"
    fd = os.open(dev, os.O_WRONLY)
    try:
        os.write(fd, RFKILL_EVENT.pack(st["index"], 0, RFKILL_OP_CHANGE, 0, 0))
    finally:
        os.close(fd)
    return "unblocked"


# ------------------------------------------------------------------ sniff mode
# A classic Bluetooth link can drop into sniff mode, a power-saving schedule
# where the two radios only meet every N slots (a DualSense asks for 67.5 ms).
# Reports then arrive in bursts, input waits up to one interval, and every
# missed meeting (interference) costs a whole interval more. Lantern keeps
# controllers out of it while they're connected: their link policy allows
# role switches but not sniff, and an ongoing sniff is ended.
LP_RSWITCH, LP_HOLD, LP_SNIFF = 0x01, 0x02, 0x04
OP_EXIT_SNIFF = (0x02 << 10) | 0x0004
OP_READ_LP = (0x02 << 10) | 0x000C
OP_WRITE_LP = (0x02 << 10) | 0x000D


def _command(s, opcode, params, timeout=0.6):
    """Send one HCI command; returns (status, return params) from its Command
    Complete or Command Status event, or (None, b"") on timeout."""
    s.send(struct.pack("<BHB", 0x01, opcode, len(params)) + params)
    end = time.monotonic() + timeout
    while True:
        left = end - time.monotonic()
        if left <= 0 or not select.select([s], [], [], left)[0]:
            return None, b""
        pkt = s.recv(260)
        if len(pkt) < 7 or pkt[0] != 0x04:
            continue
        if pkt[1] == EVT_CMD_COMPLETE and struct.unpack_from("<H", pkt, 4)[0] == opcode:
            return pkt[6], pkt[7:]
        if pkt[1] == EVT_CMD_STATUS and struct.unpack_from("<H", pkt, 5)[0] == opcode:
            return pkt[3], b""


def _cmd_socket(dev_id):
    s = _open(dev_id)
    s.setsockopt(socket.SOL_HCI, socket.HCI_FILTER,
                 struct.pack("<IQHxx", 1 << 0x04, (1 << EVT_CMD_COMPLETE) | (1 << EVT_CMD_STATUS), 0))
    return s


def _classic_handle(mac, dev_id):
    for m, handle, ltype in connections(dev_id):
        if m == mac.upper() and ltype != LE_LINK:
            return handle
    return None


def link_policy(mac, dev_id=0):
    """The connection's link policy bits (no root needed), or None."""
    handle = _classic_handle(mac, dev_id)
    if handle is None:
        return None
    s = _cmd_socket(dev_id)
    try:
        status, ret = _command(s, OP_READ_LP, struct.pack("<H", handle))
        return struct.unpack_from("<H", ret, 2)[0] if status == 0 and len(ret) >= 4 else None
    finally:
        s.close()


def keep_active(mac, dev_id=0):
    """Root only (lantern-priv bt-active): no sniff mode for this connection.
    Returns a short result line."""
    handle = _classic_handle(mac, dev_id)
    if handle is None:
        return "not connected over classic Bluetooth"
    s = _cmd_socket(dev_id)
    try:
        st, _ = _command(s, OP_WRITE_LP, struct.pack("<HH", handle, LP_RSWITCH))
        st2, _ = _command(s, OP_EXIT_SNIFF, struct.pack("<H", handle))
        # 0x0C (command disallowed) from Exit Sniff just means it wasn't in sniff.
        return f"policy {'set' if st == 0 else f'failed ({st})'}, sniff {'ended' if st2 == 0 else 'not active'}"
    finally:
        s.close()


if __name__ == "__main__":
    import re
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "unblock" and re.fullmatch(r"hci[0-9]+", sys.argv[2]):
        print(unblock(sys.argv[2]))
    elif len(sys.argv) == 3 and sys.argv[1] in ("active", "policy") and re.fullmatch(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", sys.argv[2]):
        if sys.argv[1] == "active":
            print(keep_active(sys.argv[2]))
        else:
            print(link_policy(sys.argv[2]))
    else:
        print("usage: lantern_hci.py active|policy AA:BB:CC:DD:EE:FF | unblock hciN", file=sys.stderr)
        sys.exit(2)

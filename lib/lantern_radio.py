"""
Radio interference that makes Bluetooth controllers drop or fail to pair.

The Pi 5's Wi-Fi and Bluetooth share one radio chip and antenna, and USB 3
ports (the blue ones) radiate noise across the 2.4 GHz band, right where
Bluetooth and wireless keyboard/mouse receivers work. Everything here reads
sysfs or asks NetworkManager; nothing needs root.
"""

import subprocess
from pathlib import Path


def wifi_enabled(sys_root="/sys"):
    """True if the Wi-Fi radio is on, False if off, None if there's no Wi-Fi."""
    if not any((n / "wireless").exists() or (n / "phy80211").exists()
               for n in Path(sys_root, "class/net").glob("*")):
        return None
    try:
        out = subprocess.run(["nmcli", "-t", "radio", "wifi"], capture_output=True, text=True, timeout=5).stdout
        if out.strip() in ("enabled", "disabled"):
            return out.strip() == "enabled"
    except Exception:
        pass
    # Without NetworkManager: an interface that's up counts as on.
    for n in Path(sys_root, "class/net").glob("*"):
        if (n / "wireless").exists():
            try:
                return (n / "operstate").read_text().strip() == "up"
            except OSError:
                pass
    return None


def ethernet_up(sys_root="/sys"):
    """A wired network cable is connected (so Wi-Fi isn't needed for the network)."""
    for n in Path(sys_root, "class/net").glob("*"):
        if not (n / "device").exists() or (n / "wireless").exists() or (n / "phy80211").exists():
            continue  # virtual (lo, tailscale0) or wireless
        try:
            if (n / "carrier").read_text().strip() == "1":
                return True
        except OSError:
            pass
    return False


def receivers_in_usb3_ports(sys_root="/sys"):
    """Product names of slow USB devices (wireless receivers are full or low
    speed) plugged into a blue USB 3 port. A USB 2 device in a USB 3 port
    enumerates on the USB 2 bus, on a port that has a USB 3 'peer'."""
    found = []
    for dev in sorted(Path(sys_root, "bus/usb/devices").glob("*-*")):
        name = dev.name
        if ":" in name:
            continue  # an interface, not a device
        bus, _, chain = name.partition("-")
        root_port = chain.split(".")[0]
        port = Path(sys_root, f"bus/usb/devices/usb{bus}/{bus}-0:1.0/usb{bus}-port{root_port}")
        if not (port / "peer").exists():
            continue  # a black USB 2 port
        try:
            speed = float((dev / "speed").read_text().strip())
        except (OSError, ValueError):
            continue
        if speed > 12:
            continue  # high-speed and faster devices aren't 2.4 GHz receivers
        if (dev / "bDeviceClass").exists() and (dev / "bDeviceClass").read_text().strip() == "09":
            continue  # a hub
        try:
            product = (dev / "product").read_text().strip()
        except OSError:
            product = "A USB receiver"
        found.append(product)
    return found


def warnings(sys_root="/sys"):
    """[{kind, text, action?}] for the Controllers page, most useful first."""
    out = []
    for product in receivers_in_usb3_ports(sys_root):
        out.append({"kind": "usb3", "text": f"{product} is in a blue USB 3 port. Blue ports give off radio "
                    "noise that disturbs Bluetooth controllers and wireless receivers. Move it to a black "
                    "USB 2 port."})
    if wifi_enabled(sys_root):
        if ethernet_up(sys_root):
            out.append({"kind": "wifi", "action": "wifi_off",
                        "text": "Wi-Fi is on, and it shares the Pi's radio with Bluetooth. A network cable is "
                        "connected, so Wi-Fi isn't needed: turning it off makes controllers steadier."})
        else:
            out.append({"kind": "wifi", "text": "Wi-Fi shares the Pi's radio with Bluetooth. If controllers "
                        "drop out, connect a network cable and turn Wi-Fi off."})
    return out


def pairing_hint(sys_root="/sys"):
    """One next step for a pairing that timed out, if interference is likely."""
    w = warnings(sys_root)
    if not w:
        return None
    if w[0]["kind"] == "usb3":
        return "Something is interfering with Bluetooth: move USB receivers out of the blue USB 3 ports, " \
               "then try again."
    return "Bluetooth shares its radio with Wi-Fi: turn Wi-Fi off on the Controllers page, then try again."

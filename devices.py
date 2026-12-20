"""Sona Bluetooth Pairing: find and pair headphones, speakers, keyboards,
mice and braille displays.

Copyright (C) 2026 Carol and Josh (jhdrummer3)
License: GNU Affero General Public License, version 3 (AGPL-3.0).

This module talks to BlueZ over the system D-Bus. All calls are
asynchronous, so the window never freezes. Pairing questions (codes and
"yes or no") are answered by the background pairing helper, which is the
default Bluetooth agent; nothing is paired without the person's yes.

For tests, SONA_BT_FAKE_DEVICES may name a JSON file of BlueZ objects
({"/org/bluez/hci0/dev_...": {"org.bluez.Device1": {...}}}); then no
Bluetooth is used at all and pairing always works.
"""
import json
import os
import re
import shutil
import subprocess

from gi.repository import Gio, GLib

BLUEZ = "org.bluez"
DEVICE = "org.bluez.Device1"
ADAPTER = "org.bluez.Adapter1"
PROPS = "org.freedesktop.DBus.Properties"

# The kinds a person can choose, with the words used in the window and in
# speech: (singular, plural).
KINDS = {
    "audio": ("headphones or speaker", "headphones or speakers"),
    "keyboard": ("keyboard", "keyboards"),
    "mouse": ("mouse or trackpad", "mice or trackpads"),
    "braille": ("braille display", "braille displays"),
}

# Names braille displays give themselves over Bluetooth. The same list as
# Sona Manager's (from BRLTTY's Programs/bluetooth_names.c), so a display
# found here is one "sona braille" knows too.
BRAILLE_NAMES = (
    "Actilino", "Activator", "Active Braille", "Active Star", "ALVA BC",
    "APH Chameleon", "APH Mantis", "Basic Braille", "BAUM", "Baum",
    "BrailleConnect", "BrailleEDGE", "BrailleMe", "BMpk", "BMsmart", "BM32",
    "BM-NextTouch", "BrailleNote", "BrailleSense", "Braille Star", "Braillex",
    "Brailliant", "Braillino", "B2G", "Conny", "DotPad", "Easy Braille",
    "Esys", "Focus", "Humanware BrailleOne", "HWG Brailliant", "MB248",
    "NLS eReader", "Orbit Reader", "Pronto!", "Refreshabraille",
    "SmartBeetle", "SuperVario", "TSM", "VarioConnect", "VarioUltra",
    "Mantis", "Chameleon")

ADDRESS = re.compile(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}")
SONA = "/run/current-system/sw/bin/sona"

AUDIO_UUIDS = ("0000110b", "0000111e", "00001108")  # A2DP sink, HFP, HSP


def is_braille_name(name):
    return (name or "").lower().startswith(tuple(n.lower() for n in BRAILLE_NAMES))


def kind_of(props):
    """Which kind a BlueZ device is: one of KINDS, "phone", "computer",
    "other", or "unknown" (it says nothing about itself)."""
    name = props.get("Alias") or props.get("Name") or ""
    if is_braille_name(name):
        return "braille"
    icon = props.get("Icon") or ""
    if icon.startswith("audio-"):
        return "audio"
    if icon == "input-keyboard":
        return "keyboard"
    if icon in ("input-mouse", "input-tablet"):
        return "mouse"
    if icon == "phone":
        return "phone"
    if icon == "computer":
        return "computer"
    cls = props.get("Class") or 0
    major = (cls >> 8) & 0x1F
    if major == 0x04:
        return "audio"
    if major == 0x05:
        minor = (cls >> 6) & 0x03
        if minor in (1, 3):
            return "keyboard"
        if minor == 2:
            return "mouse"
    if major == 0x02:
        return "phone"
    if major == 0x01:
        return "computer"
    uuids = [u[:8].lower() for u in props.get("UUIDs") or []]
    if any(u in AUDIO_UUIDS for u in uuids):
        return "audio"
    if icon or cls:
        return "other"
    return "unknown"


class Device:
    """One Bluetooth device, as BlueZ last described it."""

    def __init__(self, path, props):
        self.path = path
        self.props = props

    @property
    def address(self):
        return self.props.get("Address", "")

    @property
    def name(self):
        return (self.props.get("Alias") or self.props.get("Name")
                or self.address or "A Bluetooth device")

    @property
    def has_name(self):
        """False when BlueZ only knows the address (it shows that as Alias)."""
        name = self.props.get("Name")
        alias = self.props.get("Alias") or ""
        return bool(name) or (alias and alias.replace("-", ":").upper()
                              != self.address.upper())

    @property
    def kind(self):
        return kind_of(self.props)

    @property
    def paired(self):
        return bool(self.props.get("Paired") or self.props.get("Bonded"))

    @property
    def connected(self):
        return bool(self.props.get("Connected"))

    @property
    def signal(self):
        return self.props.get("RSSI")

    def describe(self, wanted):
        """The words for this device in the list."""
        parts = [self.name]
        if self.kind != wanted:
            parts.append("kind not known" if self.kind == "unknown"
                         else f"looks like a {KINDS.get(self.kind, (self.kind,))[0]}")
        if self.connected:
            parts.append("connected")
        elif self.paired:
            parts.append("paired")
        # No signal strength here: it changes all the time, and a line that
        # keeps changing makes the screen reader say it again and again.
        return ", ".join(parts)


def choose(devices, wanted):
    """The devices to list for the chosen kind: that kind first (connected,
    then paired, then the strongest signal), then named devices that say
    nothing about their kind. Phones, computers and other kinds are left
    out."""
    def order(d):
        return (not d.connected, not d.paired,
                -(d.signal if d.signal is not None else -200), d.name.lower())
    match = sorted((d for d in devices if d.kind == wanted), key=order)
    unknown = sorted((d for d in devices
                      if d.kind == "unknown" and d.has_name and wanted != "braille"),
                     key=order)
    return match + unknown


def _unpack_objects(variant):
    return variant.unpack()[0]


class Finder:
    """Finds Bluetooth devices and pairs, connects and forgets them."""

    def __init__(self, bus):
        self.bus = bus
        self.adapter = None
        self.fake = None
        fake = os.environ.get("SONA_BT_FAKE_DEVICES")
        if fake:
            with open(fake) as f:
                self.fake = json.load(f)
            self.adapter = "/org/bluez/hci0"

    # ---------- small helpers ----------
    def _call(self, path, iface, method, args, reply, done, timeout=10000):
        """Call BlueZ; done(result, error_text) runs in the main loop."""
        def finished(bus, res):
            try:
                out = bus.call_finish(res)
                done(out, None)
            except GLib.Error as e:
                done(None, e)
        self.bus.call(BLUEZ, path, iface, method, args,
                      GLib.VariantType(reply) if reply else None,
                      Gio.DBusCallFlags.NONE, timeout, None, finished)

    def _fake_done(self, done, result=None, err=None, delay=300):
        GLib.timeout_add(delay, lambda: done(result, err) and False)

    # ---------- reading ----------
    def refresh(self, done):
        """done(list of Device, error_text or None)."""
        if self.fake is not None:
            devs = [Device(p, i[DEVICE]) for p, i in self.fake.items()
                    if DEVICE in i]
            self._fake_done(lambda r, e: done(devs, None), delay=10)
            return

        def got(out, err):
            if err:
                done([], "Bluetooth is not available: " + err.message)
                return
            objects = _unpack_objects(out)
            devs = []
            adapters = []
            for path, ifaces in objects.items():
                if ADAPTER in ifaces:
                    adapters.append(path)
                if DEVICE in ifaces:
                    devs.append(Device(path, ifaces[DEVICE]))
            self.adapter = sorted(adapters)[0] if adapters else None
            if not self.adapter:
                done([], "No Bluetooth adapter was found. It may be switched "
                         "off or missing.")
                return
            done(devs, None)
        self._call("/", "org.freedesktop.DBus.ObjectManager",
                   "GetManagedObjects", None, "(a{oa{sa{sv}}})", got)

    # ---------- searching ----------
    def start_search(self, done):
        """Turn Bluetooth on and start looking. done(error_text or None)."""
        if self.fake is not None:
            self._fake_done(lambda r, e: done(None), delay=10)
            return
        subprocess.run(["rfkill", "unblock", "bluetooth"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def have_adapter(_devs, err):
            if err:
                done(err)
                return
            self._call(self.adapter, PROPS, "Set",
                       GLib.Variant("(ssv)", (ADAPTER, "Powered",
                                              GLib.Variant("b", True))),
                       None, powered)

        def powered(_out, err):
            if err:
                done("Bluetooth could not be turned on: " + err.message)
                return
            self._call(self.adapter, ADAPTER, "SetDiscoveryFilter",
                       GLib.Variant("(a{sv})", ({"Transport": GLib.Variant(
                           "s", "auto")},)), None, filtered)

        def filtered(_out, _err):
            self._call(self.adapter, ADAPTER, "StartDiscovery", None, None,
                       started)

        def started(_out, err):
            if err and "InProgress" not in (err.message or ""):
                done("The search could not start: " + err.message)
                return
            done(None)

        self.refresh(have_adapter)

    def stop_search(self):
        if self.fake is not None or not self.adapter:
            return
        self._call(self.adapter, ADAPTER, "StopDiscovery", None, None,
                   lambda *_: None)

    # ---------- pairing ----------
    def set_trusted(self, dev, done):
        if self.fake is not None:
            self._fake_done(done)
            return
        self._call(dev.path, PROPS, "Set",
                   GLib.Variant("(ssv)", (DEVICE, "Trusted",
                                          GLib.Variant("b", True))),
                   None, done)

    def pair(self, dev, done):
        """Pair (the helper asks the person any questions). done(error) with
        None when the device is paired, also if it already was."""
        if self.fake is not None:
            dev.props["Paired"] = True
            self._fake_done(lambda r, e: done(None), delay=500)
            return

        def paired(_out, err):
            if err and "AlreadyExists" not in (err.message or ""):
                done(explain(err))
                return
            done(None)
        self._call(dev.path, DEVICE, "Pair", None, None, paired,
                   timeout=120000)

    def connect(self, dev, done):
        if self.fake is not None:
            dev.props["Connected"] = True
            self._fake_done(lambda r, e: done(None), delay=300)
            return

        def connected(_out, err):
            msg = err.message if err else ""
            if err and "AlreadyConnected" not in msg and "InProgress" not in msg:
                done(explain(err))
                return
            done(None)
        self._call(dev.path, DEVICE, "Connect", None, None, connected,
                   timeout=40000)

    def forget(self, dev, done):
        if self.fake is not None:
            self.fake.pop(dev.path, None)
            self._fake_done(lambda r, e: done(None))
            return
        adapter = dev.path.rsplit("/", 1)[0]
        self._call(adapter, ADAPTER, "RemoveDevice",
                   GLib.Variant("(o)", (dev.path,)), None,
                   lambda _o, err: done(explain(err) if err else None))


def explain(err):
    """Plain words for BlueZ's errors."""
    msg = err.message or ""
    if "AuthenticationCanceled" in msg or "Canceled" in msg:
        return "Pairing was cancelled."
    if "AuthenticationRejected" in msg or "Rejected" in msg:
        return "Pairing was refused."
    if "AuthenticationFailed" in msg:
        return ("Pairing failed. The code may have been wrong. Put the device "
                "in pairing mode and try again.")
    if "AuthenticationTimeout" in msg or "Timeout" in msg or "timed out" in msg:
        return ("The device did not answer in time. Put it in pairing mode, "
                "bring it closer, and try again.")
    if "ConnectionAttemptFailed" in msg or "Page Timeout" in msg or \
            "Host is down" in msg:
        return ("The device could not be reached. Make sure it is switched on "
                "and in pairing mode, then try again.")
    if "UnknownObject" in msg or "DoesNotExist" in msg:
        return "The device has gone. Search again."
    if "profile-unavailable" in msg or "NotAvailable" in msg:
        return ("This computer could not connect to it. The device may not be "
                "in pairing mode.")
    return "Bluetooth said: " + msg


# ---------- sound ----------

def _pactl(*args):
    try:
        r = subprocess.run(["pactl", *args], capture_output=True, text=True,
                           timeout=10)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def sinks():
    """[(name, description)] of the sound outputs."""
    out = _pactl("-f", "json", "list", "sinks")
    if out:
        try:
            return [(s.get("name", ""), s.get("description") or s.get("name", ""))
                    for s in json.loads(out)]
        except ValueError:
            pass
    out = _pactl("list", "short", "sinks") or ""
    return [(line.split("\t")[1], line.split("\t")[1])
            for line in out.splitlines() if "\t" in line]


def bluetooth_sink(address):
    """The sound output of a Bluetooth device, or None (yet)."""
    key = address.upper().replace(":", "_")
    for name, desc in sinks():
        if name.startswith("bluez_output.") and key in name.upper():
            return name, desc
    return None


def default_sink():
    out = _pactl("get-default-sink")
    return out.strip() if out else None


def send_sound_to(name):
    """Make name the sound output and move every playing sound there.
    True if it worked."""
    if _pactl("set-default-sink", name) is None:
        return False
    for line in (_pactl("list", "short", "sink-inputs") or "").splitlines():
        stream = line.split("\t")[0]
        if stream.isdigit():
            _pactl("move-sink-input", stream, name)
    return True


def computer_sink(previous):
    """The output to go back to: the one used before, if it is still there,
    otherwise the first that is not Bluetooth."""
    outs = sinks()
    for name, desc in outs:
        if name == previous:
            return name, desc
    for name, desc in outs:
        if not name.startswith("bluez_output."):
            return name, desc
    return None


# ---------- braille ----------

def braille_setup_command(address, name):
    """The command that makes BRLTTY (and so the screen reader) use this
    display, or None when Sona Manager is not on this computer."""
    if not ADDRESS.fullmatch(address) or not os.path.exists(SONA):
        return None
    pkexec = shutil.which("pkexec") or "/run/wrappers/bin/pkexec"
    return [pkexec, SONA, "braille", "bluetooth", address.upper(),
            re.sub(r"[\x00-\x1f]", " ", name).strip() or address]

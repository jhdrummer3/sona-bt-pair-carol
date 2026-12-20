#!/usr/bin/env python3
"""Sona Bluetooth Pairing: an accessible Bluetooth pairing helper.

It registers itself with BlueZ as the pairing agent. When a device asks to
pair, it says the device name and code aloud (speech-dispatcher) and opens an
ordinary GTK window with Yes and No buttons, which screen readers can read.
Nothing is paired unless the person chooses Yes. Devices that were accepted
are marked as trusted, so they can reconnect by themselves later.

It also has a window (sona-bt-pair --window) with three sections:
"Pair a new device", "Pair headphones, keyboards, mice and braille
displays" (devices.py), and "Your phone on this computer", which shows the
phone screen here and lets this keyboard control the phone, for iPhone and
Android (phone_link.py).

Test mode (no Bluetooth involved):  sona-bt-pair --test-dialog
"""
import json
import os
import subprocess
import sys
import threading

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
for _lib in (os.path.join(HERE, "..", "lib", "sona-bt-pair"), HERE):
    if os.path.exists(os.path.join(_lib, "phone_link.py")):
        sys.path.insert(0, _lib)
        break
import phone_link  # noqa: E402
import devices  # noqa: E402

AGENT_PATH = "/org/sona/btpair"
CAPABILITY = "KeyboardDisplay"

AGENT_XML = """
<node>
  <interface name="org.bluez.Agent1">
    <method name="Release"/>
    <method name="RequestPinCode">
      <arg type="o" direction="in"/><arg type="s" direction="out"/>
    </method>
    <method name="DisplayPinCode">
      <arg type="o" direction="in"/><arg type="s" direction="in"/>
    </method>
    <method name="RequestPasskey">
      <arg type="o" direction="in"/><arg type="u" direction="out"/>
    </method>
    <method name="DisplayPasskey">
      <arg type="o" direction="in"/><arg type="u" direction="in"/>
      <arg type="q" direction="in"/>
    </method>
    <method name="RequestConfirmation">
      <arg type="o" direction="in"/><arg type="u" direction="in"/>
    </method>
    <method name="RequestAuthorization">
      <arg type="o" direction="in"/>
    </method>
    <method name="AuthorizeService">
      <arg type="o" direction="in"/><arg type="s" direction="in"/>
    </method>
    <method name="Cancel"/>
  </interface>
</node>
"""


def say(text, priority="important"):
    """Speak text aloud without waiting. Works even if the screen reader is busy.
    "message" waits for what is being said to finish instead of cutting in."""
    try:
        subprocess.Popen(["spd-say", "-P", priority, text],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def spaced(code):
    """'123456' -> '1 2 3 4 5 6' so speech reads digit by digit."""
    return " ".join(str(code))


class Asker:
    """Shows one accessible question window at a time."""

    def __init__(self):
        self.dialog = None

    def close(self):
        if self.dialog is not None:
            self.dialog.destroy()
            self.dialog = None

    def _present(self, dialog):
        dialog.set_keep_above(True)
        dialog.set_urgency_hint(True)
        dialog.set_position(Gtk.WindowPosition.CENTER)
        dialog.show_all()
        win = dialog.get_window()
        ts = Gdk.CURRENT_TIME
        try:
            gi.require_version("GdkX11", "3.0")
            from gi.repository import GdkX11
            if isinstance(win, GdkX11.X11Window):
                ts = GdkX11.x11_get_server_time(win)
        except (ValueError, ImportError):
            pass
        dialog.present_with_time(ts)

    def yes_no(self, title, text, spoken, on_answer):
        self.close()
        d = Gtk.MessageDialog(message_type=Gtk.MessageType.QUESTION,
                              buttons=Gtk.ButtonsType.NONE, text=title)
        d.set_title(title)
        d.format_secondary_text(text)
        no = d.add_button("_No, refuse", Gtk.ResponseType.NO)
        yes = d.add_button("_Yes, pair", Gtk.ResponseType.YES)
        d.set_default_response(Gtk.ResponseType.YES)
        yes.grab_focus()
        no.get_accessible().set_description("Refuse this device")
        yes.get_accessible().set_description("Allow this device")

        def done(dlg, resp):
            if self.dialog is dlg:
                self.dialog = None
            dlg.destroy()
            on_answer(resp == Gtk.ResponseType.YES)

        d.connect("response", done)
        self.dialog = d
        say(spoken)
        self._present(d)

    def ask_text(self, title, text, spoken, default, digits_only, on_answer):
        self.close()
        d = Gtk.MessageDialog(message_type=Gtk.MessageType.QUESTION,
                              buttons=Gtk.ButtonsType.NONE, text=title)
        d.set_title(title)
        d.format_secondary_text(text)
        entry = Gtk.Entry()
        entry.set_text(default)
        entry.set_activates_default(True)
        if digits_only:
            entry.set_input_purpose(Gtk.InputPurpose.DIGITS)
        label = Gtk.Label(label="_Code:", use_underline=True, xalign=0)
        label.set_mnemonic_widget(entry)
        box = d.get_message_area()
        box.pack_start(label, False, False, 0)
        box.pack_start(entry, False, False, 0)
        d.add_button("_Cancel", Gtk.ResponseType.CANCEL)
        d.add_button("_Pair", Gtk.ResponseType.OK)
        d.set_default_response(Gtk.ResponseType.OK)

        def done(dlg, resp):
            value = entry.get_text().strip()
            if self.dialog is dlg:
                self.dialog = None
            dlg.destroy()
            on_answer(value if resp == Gtk.ResponseType.OK and value else None)

        d.connect("response", done)
        self.dialog = d
        say(spoken)
        self._present(d)
        entry.grab_focus()

    def info(self, title, text, spoken):
        self.close()
        d = Gtk.MessageDialog(message_type=Gtk.MessageType.INFO,
                              buttons=Gtk.ButtonsType.NONE, text=title)
        d.set_title(title)
        d.format_secondary_text(text)
        d.add_button("_OK", Gtk.ResponseType.OK)

        def done(dlg, _resp):
            if self.dialog is dlg:
                self.dialog = None
            dlg.destroy()

        d.connect("response", done)
        self.dialog = d
        say(spoken)
        self._present(d)


class Agent:
    def __init__(self, bus):
        self.bus = bus
        self.asker = Asker()
        self.reg_id = None
        self.pending = None  # Gio.DBusMethodInvocation waiting for an answer
        self.accepted = set()  # device paths the person said yes to

    # ---------- BlueZ helpers ----------
    def device_name(self, path):
        try:
            res = self.bus.call_sync(
                "org.bluez", path, "org.freedesktop.DBus.Properties", "GetAll",
                GLib.Variant("(s)", ("org.bluez.Device1",)),
                GLib.VariantType("(a{sv})"), Gio.DBusCallFlags.NONE, 3000, None)
            props = res.unpack()[0]
            return props.get("Alias") or props.get("Name") or "A Bluetooth device"
        except GLib.Error:
            return "A Bluetooth device"

    def device_prop(self, path, name):
        try:
            res = self.bus.call_sync(
                "org.bluez", path, "org.freedesktop.DBus.Properties", "Get",
                GLib.Variant("(ss)", ("org.bluez.Device1", name)),
                GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 3000, None)
            return res.unpack()[0]
        except GLib.Error:
            return None

    def trust(self, path):
        try:
            self.bus.call_sync(
                "org.bluez", path, "org.freedesktop.DBus.Properties", "Set",
                GLib.Variant("(ssv)", ("org.bluez.Device1", "Trusted",
                                       GLib.Variant("b", True))),
                None, Gio.DBusCallFlags.NONE, 3000, None)
        except GLib.Error as e:
            print("could not trust", path, e.message, file=sys.stderr)

    def on_props_changed(self, _bus, _sender, path, _iface, _signal, params):
        iface, changed, _inv = params.unpack()
        if iface != "org.bluez.Device1" or path not in self.accepted:
            return
        if changed.get("Paired") is True:
            self.accepted.discard(path)
            self.trust(path)
            name = self.device_name(path)
            self.asker.close()
            say(f"Paired with {name}. It will reconnect by itself from now on.")

    # ---------- registration ----------
    def register(self):
        try:
            mgr = ("org.bluez", "/org/bluez", "org.bluez.AgentManager1")
            self.bus.call_sync(*mgr, "RegisterAgent",
                               GLib.Variant("(os)", (AGENT_PATH, CAPABILITY)),
                               None, Gio.DBusCallFlags.NONE, 5000, None)
            self.bus.call_sync(*mgr, "RequestDefaultAgent",
                               GLib.Variant("(o)", (AGENT_PATH,)),
                               None, Gio.DBusCallFlags.NONE, 5000, None)
            print("registered as default Bluetooth agent", file=sys.stderr)
        except GLib.Error as e:
            if "AlreadyExists" in e.message:
                # Already registered; just make sure we are the default.
                try:
                    self.bus.call_sync("org.bluez", "/org/bluez",
                                       "org.bluez.AgentManager1",
                                       "RequestDefaultAgent",
                                       GLib.Variant("(o)", (AGENT_PATH,)),
                                       None, Gio.DBusCallFlags.NONE, 5000, None)
                except GLib.Error:
                    pass
            else:
                print("could not register:", e.message, file=sys.stderr)

    def start(self):
        info = Gio.DBusNodeInfo.new_for_xml(AGENT_XML)
        self.reg_id = self.bus.register_object(
            AGENT_PATH, info.interfaces[0], self.on_call, None, None)
        self.bus.signal_subscribe(
            "org.bluez", "org.freedesktop.DBus.Properties", "PropertiesChanged",
            None, None, Gio.DBusSignalFlags.NONE, self.on_props_changed)
        # Register now, and again whenever bluetoothd restarts.
        Gio.bus_watch_name_on_connection(
            self.bus, "org.bluez", Gio.BusNameWatcherFlags.NONE,
            lambda *_: self.register(), None)
        # Blueman may start after us and grab the default; take it back.
        GLib.timeout_add_seconds(15, lambda: self.register() and False)

    # ---------- answering ----------
    def reject(self, inv, why="Rejected by user"):
        inv.return_dbus_error("org.bluez.Error.Rejected", why)

    def on_call(self, _bus, _sender, _path, _iface, method, params, inv):
        args = params.unpack()
        if method == "Release":
            inv.return_value(None)
        elif method == "Cancel":
            self.asker.close()
            self.pending = None
            say("Bluetooth pairing was cancelled.")
            inv.return_value(None)
        elif method == "RequestConfirmation":
            path, passkey = args
            code = f"{passkey:06d}"
            name = self.device_name(path)

            def answer(ok):
                if ok:
                    self.accepted.add(path)
                    inv.return_value(None)
                else:
                    say("Pairing refused.")
                    self.reject(inv)

            self.asker.yes_no(
                f"Pair with {name}?",
                f"{name} wants to pair with this computer.\n"
                f"Code: {code}\n"
                "Choose Yes only if the device shows the same code.",
                f"Bluetooth. {name} wants to pair. The code is {spaced(code)}. "
                "If your device shows the same code, press Enter for yes. "
                "Press Escape for no.",
                answer)
        elif method == "RequestAuthorization":
            path, = args
            name = self.device_name(path)

            def answer(ok):
                if ok:
                    self.accepted.add(path)
                    inv.return_value(None)
                else:
                    say("Pairing refused.")
                    self.reject(inv)

            self.asker.yes_no(
                f"Pair with {name}?",
                f"{name} wants to pair with this computer.",
                f"Bluetooth. {name} wants to pair. Press Enter for yes, "
                "Escape for no.", answer)
        elif method == "AuthorizeService":
            path, _uuid = args
            if self.device_prop(path, "Trusted") or self.device_prop(path, "Paired"):
                inv.return_value(None)
                return
            name = self.device_name(path)

            def answer(ok):
                if ok:
                    self.trust(path)
                    inv.return_value(None)
                else:
                    self.reject(inv)

            self.asker.yes_no(
                f"Allow {name}?",
                f"{name} wants to connect to this computer.",
                f"Bluetooth. {name} wants to connect. Press Enter for yes, "
                "Escape for no.", answer)
        elif method in ("RequestPinCode", "RequestPasskey"):
            path, = args
            name = self.device_name(path)
            digits = method == "RequestPasskey"

            def answer(value):
                if value is None:
                    say("Pairing cancelled.")
                    self.reject(inv, "Canceled")
                    return
                self.accepted.add(path)
                if digits:
                    try:
                        inv.return_value(GLib.Variant("(u)", (int(value),)))
                    except ValueError:
                        self.reject(inv, "Not a number")
                else:
                    inv.return_value(GLib.Variant("(s)", (value,)))

            self.asker.ask_text(
                f"Code for {name}",
                f"{name} needs a pairing code. Most headphones and speakers "
                "use 0000. Type the code from the device, then press Enter.",
                f"Bluetooth. {name} needs a pairing code. The box says 0 0 0 0. "
                "Press Enter to use it, or type another code.",
                "0000", digits, answer)
        elif method in ("DisplayPinCode", "DisplayPasskey"):
            path, code = args[0], args[1]
            code = str(code) if method == "DisplayPinCode" else f"{code:06d}"
            name = self.device_name(path)
            if method == "DisplayPasskey" and len(args) > 2 and args[2] > 0:
                inv.return_value(None)  # progress update while typing
                return
            self.accepted.add(path)
            self.asker.info(
                f"Type this code on {name}",
                f"Type {code} on {name}, then press Enter on that device.",
                f"Bluetooth. Type this code on {name}: {spaced(code)}. "
                "Then press Enter on that device.")
            inv.return_value(None)
        else:
            inv.return_dbus_error("org.bluez.Error.NotSupported", method)


AGENT_PATTERN = r"sona-bt-pair(-wrapped|\.py)?$"


def ensure_agent():
    """Start the background pairing helper if it is not running."""
    if os.environ.get("SONA_BT_TEST"):
        return
    uid = str(os.getuid())
    if subprocess.run(["pgrep", "-u", uid, "-f", AGENT_PATTERN],
                      stdout=subprocess.DEVNULL).returncode == 0:
        return
    wrapper = os.path.join(HERE, "sona-bt-pair")
    if os.path.exists(wrapper) and os.path.realpath(wrapper) != \
            os.path.realpath(__file__):
        cmd = [wrapper]
    else:
        cmd = [sys.executable, os.path.realpath(__file__)]
    subprocess.Popen(["setsid", "-f"] + cmd, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


_KEYS_HELP = """Keys in the phone keyboard area:
Everything you type goes to the phone. {modkeys} Escape goes back.
F1: hear this list of keys.
F2: previous item. F3: next item.
F4: activate, like a double tap.
F5: Home screen. F6: {f6}.
F7: read from the top. F8: read from here.
F9: volume down. F10: volume up. F11: play or pause.
F12: leave the phone keyboard area.
"""

PHONE_HELP = {
    "iphone": """How to use your iPhone on this computer

Phone keyboard: control your phone from this keyboard
1. Choose "Start phone keyboard".
2. On your iPhone, open Settings, then Bluetooth. Under Other Devices, choose "Sona Keyboard".
3. You will hear a code. If your phone shows the same code, press Enter here to say yes, and allow it on your phone too.
4. Move to the "Phone keyboard" button and press keys. They go to your phone.
After the first time, the phone connects by itself when you start the phone keyboard.

""" + _KEYS_HELP.format(
        modkeys="Alt is the phone's Option key. The Windows key is its "
                "Command key. VoiceOver keys are Control plus Alt.",
        f6="app switcher") + """
Phone screen and sound
1. Choose "Start phone screen and sound". Your phone and this computer must be on the same Wi-Fi.
2. On your iPhone, open Control Center, choose Screen Mirroring, then choose "Sona Computer".
3. The phone screen shows in a window here, and the phone sound, including VoiceOver, plays through this computer.
To stop, choose "Stop phone screen and sound", or stop Screen Mirroring on the phone.
""",
    "android": """How to use your Android phone on this computer

Phone screen, sound and control
This shows the phone screen in a window called "Android phone", plays the phone sound here (Android 11 and newer), and sends everything you type in that window to the phone.

First time only: turn on USB debugging.
1. On the phone, open Settings, then About phone. Find Build number and activate it 7 times, until the phone says you are now a developer.
2. Go back to Settings, then System, then Developer options. Turn on USB debugging. To use Wi-Fi, also turn on Wireless debugging.

With a USB cable:
1. Connect the phone to this computer.
2. Choose "Start phone screen, sound and control".
3. The first time, the phone asks "Allow USB debugging?". Choose "Always allow from this computer", then Allow. Then choose Start again.

Over Wi-Fi (Android 11 and newer). The phone and this computer must be on the same Wi-Fi.
1. On the phone, in Developer options, open Wireless debugging. Choose "Pair device with pairing code". The phone shows a Wi-Fi pairing code, and an IP address and port.
2. Here, choose "Connect Android over Wi-Fi". Type that IP address and port, and the pairing code.
3. The main Wireless debugging screen on the phone shows another IP address and port. Type it in the last box, then choose Connect.
4. Choose "Start phone screen, sound and control".

In the Android phone window, TalkBack works with its own keys. The TalkBack key is Alt. Alt plus Right arrow: next item. Alt plus Left arrow: previous item. Alt plus Enter: activate. Alt plus Backspace: back. Alt plus Control plus H: Home screen. Press Alt plus Tab to come back to this window.

Phone keyboard over Bluetooth (also works without a cable)
1. Choose "Start phone keyboard".
2. On the phone, open Settings, then Connected devices, then Pair new device. Choose "Sona Keyboard".
3. You will hear a code. If your phone shows the same code, press Enter here to say yes, and pair on your phone too.
4. Move to the "Phone keyboard" button and press keys. They go to your phone.

""" + _KEYS_HELP.format(modkeys="The TalkBack key is Alt.",
                        f6="recent apps"),
}

DEVICE_HELP = """How to pair headphones, keyboards, mice and braille displays

1. Choose the kind of device: Headphones or speakers, Keyboard, Mouse or trackpad, or Braille display.
2. Put the device in pairing mode. Most devices do this when you hold the power button or a Bluetooth button for a few seconds, until they beep, speak or flash. The device's own guide says how.
3. Choose "Search for devices". The search takes 20 seconds. You hear the name of each device that is found.
4. Go to the list "Devices found" and use the Up and Down arrows to choose your device.
5. Choose "Pair and connect".
If you hear a code, follow what it says. For a keyboard, type the code on that keyboard, then press Enter on it. For headphones, the code box usually says 0000; press Enter. If a window asks whether to pair, press Enter for yes.
After pairing, the device is trusted, so it connects by itself next time you switch it on.

Headphones and speakers
After they connect, you are asked whether all sound should play through them, including the screen reader. Choose Yes to hear everything there.
"Play sound on this computer again" sends the sound back to the computer's own speakers. If the headphones are switched off or go out of range, the sound comes back to the computer by itself.

Braille displays
Switch the display on and turn on its Bluetooth first. Some displays need Bluetooth chosen in their own menu.
After pairing, you are asked whether the screen reader should use the display. Choose Yes, and Sona Manager sets up BRLTTY, which drives the display for Linda. You may be asked for your password. The display is found again by itself every time the computer starts.

Forget this device
Removes the chosen device from this computer. To use it again, pair it again.

Already paired devices are in the list too. Choose one and "Pair and connect" to connect it again.
"""

SETTINGS_FILE = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
    "sona-bt-pair", "settings.json")


def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, SETTINGS_FILE)
    except OSError:
        pass


class MainWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title="Sona Bluetooth Pairing")
        self.set_default_size(600, 720)
        self.set_border_width(12)
        self.settings = load_settings()
        self.phone = self.settings.get("phone")
        if self.phone not in phone_link.PHONES:
            self.phone = "iphone"
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.keyboard = phone_link.PhoneKeyboard(self.bus, self.status)
        self.keyboard.phone = self.phone
        self.mirror = phone_link.ScreenMirror(self.on_screen_status)
        self.android = phone_link.AndroidMirror(self.on_screen_status)
        self.connect("destroy", self.on_destroy)
        self.connect("key-press-event", self.on_key, True)
        self.connect("key-release-event", self.on_key, False)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.add(outer)
        self.add(scroller)

        # ----- Section 1: pairing -----
        pair_frame = Gtk.Frame(label="Pair a new device")
        pair_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        pair_box.set_border_width(8)
        pair_frame.add(pair_box)
        self.pair_button = Gtk.Button.new_with_mnemonic("Get _ready to pair")
        self.pair_button.get_accessible().set_description(
            "Turns Bluetooth on and makes this computer visible for 3 minutes")
        self.pair_button.connect("clicked", self.on_pair)
        pair_box.pack_start(self.pair_button, False, False, 0)
        outer.pack_start(pair_frame, False, False, 0)

        # ----- Section 2: headphones, keyboards, mice, braille -----
        outer.pack_start(self.build_devices(), False, False, 0)

        # ----- Section 3: phone on computer -----
        phone_frame = Gtk.Frame(label="Your phone on this computer")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(8)
        phone_frame.add(box)
        self.iphone_radio = Gtk.RadioButton.new_with_mnemonic(
            None, "My phone is an _iPhone")
        self.android_radio = Gtk.RadioButton.new_with_mnemonic_from_widget(
            self.iphone_radio, "My phone is an _Android phone")
        (self.android_radio if self.phone == "android"
         else self.iphone_radio).set_active(True)
        self.iphone_radio.connect("toggled", self.on_phone_type)
        self.screen_button = Gtk.Button.new_with_mnemonic("x")
        self.screen_button.connect("clicked", self.on_screen)
        self.wifi_button = Gtk.Button.new_with_mnemonic(
            "Connect Android over _Wi-Fi")
        self.wifi_button.get_accessible().set_description(
            "Pair with the phone's Wireless debugging, so no cable is needed")
        self.wifi_button.connect("clicked", self.on_wifi)
        self.wifi_button.set_no_show_all(True)
        self.kbd_button = Gtk.Button.new_with_mnemonic("Start phone _keyboard")
        self.kbd_button.get_accessible().set_description(
            "Makes this computer a Bluetooth keyboard for your phone")
        self.kbd_button.connect("clicked", self.on_keyboard)
        self.area = Gtk.Button(
            label="Phone keyboard. Keys you press here go to your phone. "
                  "F1 for help, F12 to leave.")
        self.area.get_accessible().set_name(
            "Phone keyboard. Keys you press here go to your phone. "
            "F1 for help, F12 to leave.")
        self.area.set_sensitive(False)
        self.area.connect("focus-out-event", lambda *_: self.keyboard.release_all())
        help_button = Gtk.Button.new_with_mnemonic("_How to use this")
        help_button.connect("clicked", self.on_help)
        self.status_label = Gtk.Label(xalign=0)
        self.status_label.set_line_wrap(True)
        self.status_label.set_selectable(True)
        for w in (self.iphone_radio, self.android_radio, self.screen_button,
                  self.wifi_button, self.kbd_button, self.area, help_button,
                  self.status_label):
            box.pack_start(w, False, False, 0)
        outer.pack_start(phone_frame, True, True, 0)

        close = Gtk.Button.new_with_mnemonic("_Close")
        close.connect("clicked", lambda *_: self.destroy())
        outer.pack_end(close, False, False, 0)

        self.update_phone_widgets()
        self.status("Phone screen and phone keyboard are off.", False)
        self.show_all()
        self.pair_button.grab_focus()

    # ---------- headphones, keyboards, mice and braille displays ----------
    SEARCH_SECONDS = 20
    MAX_FOUND_SPOKEN = 6

    def build_devices(self):
        self.finder = devices.Finder(self.bus)
        self.kind = self.settings.get("device_kind")
        if self.kind not in devices.KINDS:
            self.kind = "audio"
        self.dev_rows = {}       # address -> Gtk.ListBoxRow
        self.dev_seq = 0
        self.searching = False
        self.search_ticks = 0
        self.spoken_found = set()
        self.dev_busy = False
        self.dev_action = 0      # goes up with every new action

        frame = Gtk.Frame(label="Pair headphones, keyboards, mice and "
                                "braille displays")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(8)
        frame.add(box)

        kind_label = Gtk.Label(label="Kind of device:", xalign=0)
        box.pack_start(kind_label, False, False, 0)
        self.kind_radios = {}
        group = None
        for key, text in (("audio", "Head_phones or speakers"),
                          ("keyboard", "Key_board"),
                          ("mouse", "_Mouse or trackpad"),
                          ("braille", "Braille _display")):
            radio = Gtk.RadioButton.new_with_mnemonic_from_widget(group, text)
            group = group or radio
            radio.set_active(key == self.kind)
            radio.connect("toggled", self.on_kind, key)
            self.kind_radios[key] = radio
            box.pack_start(radio, False, False, 0)

        self.search_button = Gtk.Button.new_with_mnemonic(
            "S_earch for devices")
        self.search_button.get_accessible().set_description(
            "Turns Bluetooth on and looks for devices in pairing mode for "
            f"{self.SEARCH_SECONDS} seconds")
        self.search_button.connect("clicked", self.on_search)
        box.pack_start(self.search_button, False, False, 0)

        list_label = Gtk.Label(label="Devices fo_und:", use_underline=True,
                               xalign=0)
        self.device_list = Gtk.ListBox()
        self.device_list.set_selection_mode(Gtk.SelectionMode.BROWSE)
        self.device_list.set_sort_func(self._row_order)
        self.device_list.connect("row-activated",
                                 lambda *_: self.on_pair_device(None))
        self.device_list.get_accessible().set_name("Devices found")
        placeholder = Gtk.Label(label="No devices yet. Choose Search for "
                                      "devices.")
        placeholder.show()
        self.device_list.set_placeholder(placeholder)
        list_label.set_mnemonic_widget(self.device_list)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(150)
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        scroll.add(self.device_list)
        box.pack_start(list_label, False, False, 0)
        box.pack_start(scroll, True, True, 0)

        self.pair_dev_button = Gtk.Button.new_with_mnemonic(
            "Pair and co_nnect")
        self.pair_dev_button.get_accessible().set_description(
            "Pairs the device chosen in the list and connects it. "
            "Enter in the list does the same.")
        self.pair_dev_button.connect("clicked", self.on_pair_device)
        self.forget_button = Gtk.Button.new_with_mnemonic(
            "_Forget this device")
        self.forget_button.get_accessible().set_description(
            "Removes the device chosen in the list from this computer")
        self.forget_button.connect("clicked", self.on_forget)
        self.sound_back_button = Gtk.Button.new_with_mnemonic(
            "Play sound on this compu_ter again")
        self.sound_back_button.get_accessible().set_description(
            "Sends all sound, including the screen reader, back to this "
            "computer's own speakers")
        self.sound_back_button.connect("clicked", self.on_sound_back)
        dev_help = Gtk.Button.new_with_mnemonic("How to pair de_vices")
        dev_help.connect("clicked", lambda *_: self.show_help(
            "How to pair devices", DEVICE_HELP))
        self.dev_status = Gtk.Label(xalign=0)
        self.dev_status.set_line_wrap(True)
        self.dev_status.set_selectable(True)
        for w in (self.pair_dev_button, self.forget_button,
                  self.sound_back_button, dev_help, self.dev_status):
            box.pack_start(w, False, False, 0)
        self.dev_say("Choose the kind of device, put it in pairing mode, "
                     "then choose Search for devices.", False)
        self.refresh_devices()
        return frame

    def dev_say(self, text, speak=True, priority="important"):
        self.dev_status.set_text(text)
        if speak:
            say(text, priority)

    def kind_words(self, plural=False):
        return devices.KINDS[self.kind][1 if plural else 0]

    def _row_order(self, a, b):
        return (a.group, a.seq) > (b.group, b.seq)

    def selected_device(self):
        row = self.device_list.get_selected_row()
        return getattr(row, "dev", None)

    def on_kind(self, radio, key):
        if not radio.get_active() or key == self.kind:
            return
        self.kind = key
        self.dev_action += 1
        self.settings["device_kind"] = key
        save_settings(self.settings)
        for row in list(self.dev_rows.values()):
            row.destroy()
        self.dev_rows.clear()
        self.refresh_devices()

    def refresh_devices(self, announce=False, then=None):
        def got(devs, err):
            if err and not announce:
                self.dev_say(err, False)
            shown = devices.choose(devs, self.kind)
            self.fill_devices(shown)
            if announce:
                for d in shown:
                    if (d.kind == self.kind and not d.paired
                            and d.address not in self.spoken_found
                            and len(self.spoken_found) < self.MAX_FOUND_SPOKEN):
                        self.spoken_found.add(d.address)
                        say(f"Found {d.name}.", "message")
            if then:
                then(shown)
        self.finder.refresh(got)

    def fill_devices(self, shown):
        """Update the list in place, so the line the person is on stays."""
        seen = set()
        for d in shown:
            seen.add(d.address)
            text = d.describe(self.kind)
            row = self.dev_rows.get(d.address)
            if row is None:
                row = Gtk.ListBoxRow()
                row.label = Gtk.Label(label=text, xalign=0)
                row.label.set_line_wrap(True)
                row.label.set_margin_start(6)
                row.label.set_margin_top(4)
                row.label.set_margin_bottom(4)
                row.add(row.label)
                row.seq = self.dev_seq
                self.dev_seq += 1
                row.dev = d
                row.group = 0 if d.kind == self.kind else 1
                self.dev_rows[d.address] = row
                self.device_list.add(row)
                row.show_all()
            elif row.label.get_text() != text:
                row.label.set_text(text)
            row.get_accessible().set_name(text)
            row.dev = d
            row.group = 0 if d.kind == self.kind else 1
        for address in [a for a in self.dev_rows if a not in seen]:
            self.dev_rows.pop(address).destroy()
        self.device_list.invalidate_sort()
        if self.device_list.get_selected_row() is None:
            first = self.device_list.get_row_at_index(0)
            if first is not None:
                self.device_list.select_row(first)

    def set_dev_busy(self, busy):
        self.dev_busy = busy
        for w in (self.pair_dev_button, self.forget_button,
                  self.search_button):
            w.set_sensitive(not busy)

    def on_search(self, _btn):
        if self.searching:
            self.stop_search("Search stopped.")
            return
        self.search_button.set_sensitive(False)

        def started(err):
            self.search_button.set_sensitive(True)
            if err:
                self.dev_say(err)
                return
            self.searching = True
            self.search_ticks = 0
            self.spoken_found = set()
            self.search_button.set_label("Stop s_earching")
            self.dev_say(f"Searching for {self.kind_words(True)} for "
                         f"{self.SEARCH_SECONDS} seconds. Put your device in "
                         "pairing mode now.")
            GLib.timeout_add_seconds(2, self.search_tick)

        self.finder.start_search(started)

    def search_tick(self):
        if not self.searching:
            return False
        self.search_ticks += 2
        if self.search_ticks >= self.SEARCH_SECONDS:
            self.stop_search(None)
            return False
        self.refresh_devices(announce=True)
        return True

    def stop_search(self, words):
        self.searching = False
        self.finder.stop_search()
        self.search_button.set_label("S_earch for devices")

        def summary(shown):
            if words:
                self.dev_say(words)
                return
            n = sum(1 for d in shown if d.kind == self.kind)
            if n == 0 and not shown:
                self.dev_say(f"Search finished. No {self.kind_words(True)} "
                             "were found. Make sure the device is on and in "
                             "pairing mode, then search again.", True, "message")
                return
            found = (f"1 {self.kind_words()}" if n == 1
                     else f"{n} {self.kind_words(True)}")
            others = len(shown) - n
            extra = (f", and {others} other device{'s' if others != 1 else ''}"
                     " that did not say what kind it is" if others else "")
            self.dev_say(f"Search finished. Found {found}{extra}. Go to the "
                         "list Devices found, choose one, and choose Pair "
                         "and connect.", True, "message")
            if self.get_focus() is self.search_button and shown:
                self.device_list.get_selected_row().grab_focus()

        self.refresh_devices(then=summary)

    # ----- pairing -----
    def on_pair_device(self, _btn):
        dev = self.selected_device()
        if dev is None:
            self.dev_say("Choose a device in the list first. Search for "
                         "devices if the list is empty.")
            return
        if self.dev_busy:
            return
        if self.searching:
            self.searching = False
            self.finder.stop_search()
            self.search_button.set_label("S_earch for devices")
        kind = dev.kind if dev.kind in devices.KINDS else self.kind
        self.dev_action += 1
        action = self.dev_action
        self.set_dev_busy(True)
        ensure_agent()

        def paired(err):
            if err:
                self.set_dev_busy(False)
                self.dev_say(err)
                self.refresh_devices()
                return
            self.finder.set_trusted(dev, trusted)

        def trusted(*_):
            if kind == "braille":
                # Most braille displays have no connection of their own here:
                # BRLTTY opens one when it uses the display.
                self.set_dev_busy(False)
                self.refresh_devices()
                self.offer_braille(dev)
                return
            if dev.connected:
                connected(None)
                return
            self.dev_say(f"Connecting {dev.name}.")
            self.finder.connect(dev, connected)

        def connected(err):
            self.set_dev_busy(False)
            self.refresh_devices()
            if err:
                self.dev_say(f"{dev.name} is paired, but it did not connect. "
                             f"{err}")
                return
            if kind == "audio":
                self.dev_say(f"{dev.name} is connected. Getting its sound "
                             "ready.")
                self.wait_for_sound(dev, 10, action)
            elif kind == "keyboard":
                self.dev_say(f"{dev.name} is connected. You can type on it "
                             "now.")
            else:
                self.dev_say(f"{dev.name} is connected and ready.")

        if dev.paired:
            trusted()
            return
        if kind == "keyboard":
            hint = ("If you hear a code, type it on the keyboard, then press "
                    "Enter on that keyboard.")
        else:
            hint = "If you hear a code or a question, follow what it says."
        self.dev_say(f"Pairing with {dev.name}. {hint}")
        self.finder.pair(dev, paired)

    def ask(self, question, detail):
        """A yes or no question in this window. The screen reader reads it."""
        d = Gtk.MessageDialog(transient_for=self, modal=True,
                              message_type=Gtk.MessageType.QUESTION,
                              buttons=Gtk.ButtonsType.NONE, text=question)
        d.set_title(question)
        d.format_secondary_text(detail)
        d.add_button("_No", Gtk.ResponseType.NO)
        yes = d.add_button("_Yes", Gtk.ResponseType.YES)
        d.set_default_response(Gtk.ResponseType.YES)
        yes.grab_focus()
        resp = d.run()
        d.destroy()
        return resp == Gtk.ResponseType.YES

    # ----- sound -----
    def wait_for_sound(self, dev, tries, action):
        if action != self.dev_action:
            return    # the person has done something else since
        found = devices.bluetooth_sink(dev.address)
        if found:
            self.offer_sound(dev, *found)
            return
        if tries <= 0:
            self.dev_say(f"{dev.name} is connected, but it has no sound "
                         "output yet. Switch it off and on again if you hear "
                         "nothing.")
            return
        GLib.timeout_add_seconds(1, lambda: self.wait_for_sound(
            dev, tries - 1, action) and False)

    def offer_sound(self, dev, sink, _desc):
        if devices.default_sink() == sink:
            self.dev_say(f"{dev.name} is connected. All sound plays through "
                         "it now.")
            return
        if not self.ask(f"Play sound through {dev.name}?",
                        f"{dev.name} is connected. Choose Yes to hear all "
                        "sound there, including the screen reader. Choose No "
                        "to keep sound on this computer."):
            self.dev_say(f"{dev.name} is connected. Sound stays on this "
                         "computer.")
            return
        before = devices.default_sink()
        if before and not before.startswith("bluez_output."):
            self.settings["computer_sink"] = before
            save_settings(self.settings)
        if devices.send_sound_to(sink):
            self.dev_say(f"Sound now plays through {dev.name}. To change "
                         "back, choose Play sound on this computer again.")
        else:
            self.dev_say(f"Sorry, the sound could not be moved to {dev.name}.")

    def on_sound_back(self, _btn):
        target = devices.computer_sink(self.settings.get("computer_sink"))
        if target is None:
            self.dev_say("No sound output was found on this computer.")
            return
        name, desc = target
        if devices.send_sound_to(name):
            self.dev_say(f"Sound plays on this computer again, through {desc}.")
        else:
            self.dev_say("Sorry, the sound could not be moved.")

    # ----- braille -----
    def offer_braille(self, dev):
        cmd = devices.braille_setup_command(dev.address, dev.name)
        if cmd is None:
            self.dev_say(f"{dev.name} is paired. To use it with a screen "
                         "reader, set BRLTTY's braille device to bluetooth:"
                         f"{dev.address}.")
            return
        if not self.ask(f"Use {dev.name} with the screen reader?",
                        f"{dev.name} is paired. Choose Yes, and Sona Manager "
                        "sets up BRLTTY, so the screen reader shows braille "
                        "on it. You may be asked for your password."):
            self.dev_say(f"{dev.name} is paired. You can set it up later in "
                         "Sona Manager, Devices, Braille Display.")
            return
        self.dev_say(f"Setting up {dev.name} for braille. You may be asked "
                     "for your password.")
        self.set_dev_busy(True)

        def work():
            try:
                r = subprocess.run(cmd, capture_output=True, text=True,
                                   timeout=300)
                code = r.returncode
                lines = [x for x in (r.stdout + "\n" + r.stderr).splitlines()
                         if x.strip()]
                said = lines[-1] if lines else ""
            except (OSError, subprocess.TimeoutExpired) as e:
                code, said = 1, str(e)

            def done():
                self.set_dev_busy(False)
                if code == 0:
                    self.dev_say(said or f"Done. Switch {dev.name} on; it is "
                                 "found within a few seconds.")
                elif code in (126, 127) and not said.startswith("Braille"):
                    self.dev_say("Setting up braille was cancelled.")
                else:
                    self.dev_say("Braille could not be set up. " + said)
                return False

            GLib.idle_add(done)

        threading.Thread(target=work, daemon=True).start()

    def on_forget(self, _btn):
        dev = self.selected_device()
        if dev is None:
            self.dev_say("Choose a device in the list first.")
            return
        if self.dev_busy or not self.ask(
                f"Forget {dev.name}?",
                "It is removed from this computer. To use it again, pair it "
                "again."):
            return
        self.dev_action += 1
        self.set_dev_busy(True)

        def gone(err):
            self.set_dev_busy(False)
            self.dev_say(err or f"{dev.name} was forgotten.")
            self.refresh_devices()

        self.finder.forget(dev, gone)

    # ---------- helpers ----------
    def status(self, text, speak):
        self.status_label.set_text(text)
        if speak:
            say(text)

    def screen_running(self):
        return self.mirror.running or self.android.running

    def update_phone_widgets(self):
        on = self.screen_running()
        if self.phone == "android":
            self.screen_button.set_label(
                ("Stop" if on else "Start")
                + " phone _screen, sound and control")
            self.screen_button.get_accessible().set_description(
                "Shows your Android phone's screen in a window, plays its "
                "sound here, and lets you control it with this keyboard. "
                "Uses a USB cable or Wi-Fi.")
            self.wifi_button.show()
        else:
            self.screen_button.set_label(
                ("Stop" if on else "Start") + " phone _screen and sound")
            self.screen_button.get_accessible().set_description(
                "Lets your iPhone show its screen and play its sound on this "
                "computer, with Screen Mirroring")
            self.wifi_button.hide()

    # ---------- buttons ----------
    def on_pair(self, _btn):
        now = os.path.join(HERE, "sona-bt-pair-now")
        if os.path.exists(now):
            subprocess.Popen([now], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        else:
            say("The pair now command is missing.")

    def on_phone_type(self, _radio):
        phone = "iphone" if self.iphone_radio.get_active() else "android"
        if phone == self.phone:
            return
        # The screen programs are different for each phone; stop the old one.
        self.mirror.stop()
        self.android.stop()
        self.phone = phone
        self.keyboard.phone = phone
        self.settings["phone"] = phone
        save_settings(self.settings)
        self.update_phone_widgets()

    def on_screen_status(self, text, speak):
        self.status(text, speak)
        self.update_phone_widgets()

    def on_screen(self, _btn):
        if self.phone == "android":
            self.on_android_screen()
            return
        if self.mirror.running:
            self.mirror.stop()
            self.update_phone_widgets()
            return
        err = self.mirror.start()
        if err:
            self.status(err, True)
            return
        self.update_phone_widgets()
        self.status("Phone screen and sound are on. On your iPhone, open "
                    "Control Center, choose Screen Mirroring, then Sona "
                    "Computer.", True)

    def on_android_screen(self):
        if self.android.running:
            self.android.stop()
            return
        self.status("Looking for your Android phone.", True)
        self.screen_button.set_sensitive(False)

        def work():
            err = self.android.start()

            def done():
                self.screen_button.set_sensitive(True)
                if err:
                    self.status(err, True)
                else:
                    self.status("Starting the Android screen. Unlock your "
                                "phone if it is locked.", True)
                self.update_phone_widgets()
                return False

            GLib.idle_add(done)

        threading.Thread(target=work, daemon=True).start()

    def on_wifi(self, _btn):
        d = Gtk.Dialog(title="Connect Android over Wi-Fi", transient_for=self,
                       modal=True)
        d.add_button("_Cancel", Gtk.ResponseType.CANCEL)
        d.add_button("C_onnect", Gtk.ResponseType.OK)
        d.set_default_response(Gtk.ResponseType.OK)
        area = d.get_content_area()
        area.set_spacing(6)
        area.set_border_width(10)
        intro = Gtk.Label(
            label="On the phone, open Developer options, then Wireless "
                  "debugging, then Pair device with pairing code.",
            xalign=0)
        intro.set_line_wrap(True)
        area.pack_start(intro, False, False, 0)
        entries = []
        saved = self.settings.get("android_wifi", {})
        for text, key, hint in (
                ("_Pairing IP address and port, like 192.168.1.5:37000",
                 "pair", ""),
                ("Wi-Fi pairing _code, 6 digits", "code", ""),
                ("IP address and port from the main _Wireless debugging "
                 "screen", "connect", saved.get("connect", ""))):
            label = Gtk.Label(label=text, use_underline=True, xalign=0)
            label.set_line_wrap(True)
            entry = Gtk.Entry()
            entry.set_text(hint)
            entry.set_activates_default(True)
            label.set_mnemonic_widget(entry)
            area.pack_start(label, False, False, 0)
            area.pack_start(entry, False, False, 0)
            entries.append(entry)
        d.show_all()
        entries[0].grab_focus()
        say("Connect Android over Wi-Fi. Type the pairing IP address and "
            "port shown on the phone.")
        resp = d.run()
        pair, code, conn = (e.get_text().strip() for e in entries)
        d.destroy()
        if resp != Gtk.ResponseType.OK:
            return
        if not (pair and code and conn):
            self.status("Please fill in all three boxes.", True)
            return
        self.settings["android_wifi"] = {"connect": conn}
        save_settings(self.settings)
        self.status("Pairing with your phone over Wi-Fi.", True)
        self.wifi_button.set_sensitive(False)

        def work():
            err = phone_link.wifi_pair(pair, code, conn)

            def done():
                self.wifi_button.set_sensitive(True)
                self.status(err or "Your Android phone is connected over "
                            "Wi-Fi. Now choose Start phone screen, sound and "
                            "control.", True)
                return False

            GLib.idle_add(done)

        threading.Thread(target=work, daemon=True).start()

    def on_keyboard(self, _btn):
        if self.keyboard.running:
            self.keyboard.stop()
            self.kbd_button.set_label("Start phone _keyboard")
            self.area.set_sensitive(False)
            self.status("Phone keyboard is off.", True)
            return
        self.kbd_button.set_sensitive(False)

        def started(err):
            self.kbd_button.set_sensitive(True)
            if err:
                self.status(err, True)
                return
            self.kbd_button.set_label("Stop phone _keyboard")
            self.area.set_sensitive(True)
            self.status("Phone keyboard is on. If this is the first time, "
                        "open Bluetooth settings on your phone and choose "
                        "Sona Keyboard. Otherwise wait for the phone to "
                        "connect.", True)

        self.keyboard.start(started)

    def on_help(self, _btn):
        self.show_help("How to use your phone on this computer",
                       PHONE_HELP[self.phone])

    def show_help(self, title, text):
        d = Gtk.Dialog(title=title, transient_for=self, modal=True)
        d.set_default_size(560, 560)
        d.add_button("_Close", Gtk.ResponseType.CLOSE)
        view = Gtk.TextView(editable=False, wrap_mode=Gtk.WrapMode.WORD)
        view.set_cursor_visible(True)
        view.get_buffer().set_text(text)
        view.get_accessible().set_name("Help")
        scroll = Gtk.ScrolledWindow()
        scroll.add(view)
        d.get_content_area().pack_start(scroll, True, True, 0)
        d.show_all()
        view.grab_focus()
        d.run()
        d.destroy()

    # ---------- the phone keyboard area ----------
    def on_key(self, _win, event, down):
        if self.get_focus() is not self.area or not self.keyboard.running:
            return False
        name = Gdk.keyval_name(event.keyval) or ""
        code = event.hardware_keycode - 8   # X key code -> Linux key code
        shortcuts = phone_link.SHORTCUTS_BY_PHONE[self.phone]
        if name == "F12":
            if down:
                self.keyboard.release_all()
                self.kbd_button.grab_focus()
            return True
        if name == "F1":
            if down:
                say(phone_link.HELP_BY_PHONE[self.phone])
            return True
        if name in shortcuts:
            if down:
                if self.keyboard.shortcut(name):
                    say(shortcuts[name][0])
                else:
                    say("The phone is not connected yet.")
            return True
        if not self.keyboard.connected:
            if down and not event.is_modifier:
                say("The phone is not connected yet.")
            return True
        if down:
            self.keyboard.key_down(code)
        else:
            self.keyboard.key_up(code)
        return True

    def on_destroy(self, _win):
        if self.searching:
            self.finder.stop_search()
        self.keyboard.stop()
        self.mirror.stop()
        self.android.stop()
        Gtk.main_quit()


def run_window():
    ensure_agent()
    MainWindow()
    Gtk.main()


def test_keyboard(seconds):
    """Register the phone keyboard with BlueZ for a few seconds, then stop."""
    bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
    kb = phone_link.PhoneKeyboard(bus, lambda t, _s: print("STATUS", t))
    loop = GLib.MainLoop()
    kb.start(lambda err: print("START", err or "ok", flush=True))

    def finish():
        kb.stop()
        print("STOPPED", flush=True)
        loop.quit()
        return False

    GLib.timeout_add_seconds(seconds, finish)
    loop.run()


def test_dialog():
    """Show the question window once, without Bluetooth, and print the answer."""
    a = Asker()

    def answered(ok):
        print("ANSWER", "yes" if ok else "no", flush=True)
        Gtk.main_quit()

    a.yes_no("Pair with Test Phone?",
             "Test Phone wants to pair with this computer.\nCode: 123456\n"
             "Choose Yes only if the device shows the same code.",
             "This is a test of the Bluetooth pairing window.", answered)
    Gtk.main()


def main():
    if "--test-dialog" in sys.argv:
        test_dialog()
        return
    if "--window" in sys.argv:
        run_window()
        return
    if "--test-keyboard" in sys.argv:
        test_keyboard(5)
        return
    bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
    agent = Agent(bus)
    agent.start()
    Gtk.main()


if __name__ == "__main__":
    main()

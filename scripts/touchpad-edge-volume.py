#!/usr/bin/env python3
"""Touchpad edge gestures + anti-accidental-touch tuning (Synaptics TM3289-021):
- Top-right strip (X >= 1150, Y <= 135): horizontal swipe -> screen brightness
- Right strip below top-right (X >= 1720, Y > 135): vertical swipe -> PipeWire volume
- Deadzone (14px) + 45ms dwell before edge gesture locks, so normal cursor/palm touches never misfire
- Typing lock: pauses edge gestures for 450ms after keyboard activity
- Auto-mute touchpad when external mouse (e.g. YICHIP 2.4G) is connected
"""

import selectors
import subprocess
import sys
import time
import evdev
from evdev import UInput, ecodes as e

DEVICE_MATCH = "Synaptics TM3289-021"
KEYBOARD_MATCH = ("AT Translated Set 2 keyboard", "keyd virtual keyboard")
EXT_MOUSE_HINTS = ("yichip", "mouse", "receiver", "logitech", "razer", "steelseries")
IGNORE_MICE = ("synaptics", "trackpoint", "keyd virtual pointer")

# Tuned tighter edges (less accidental hits)
VOL_EDGE_X = 1720       # Rightmost ~11% (max X=1936)
BRIGHT_X_MIN = 1150     # Top-right ~40%
BRIGHT_Y_MAX = 135      # Top ~6.7mm strip (max Y=1057)

# Anti-accidental-touch guards
EDGE_DEADZONE = 14      # px movement required before activating edge action
DWELL_SEC = 0.045       # 45ms hold in edge before locking
TYPING_LOCK_SEC = 0.45  # Ignore edge gestures while typing
EXT_MOUSE_POLL_SEC = 2.0

# Action sensitivity
STEP_Y = 38             # Volume ~1.9mm/step
VOL_STEP = 0.02         # 2%
MAX_VOL = 1.50          # 150%
STEP_X = 36             # Brightness ~1.8mm/step
BRIGHT_PCT_STEP = 2     # 2%
BRIGHT_MIN_PCT = 5      # Never 0% black


def find_devices():
    tp = None
    kbds = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except Exception:
            continue
        if tp is None and DEVICE_MATCH in dev.name and dev.phys != "py-evdev-uinput":
            tp = dev
        elif any(k in dev.name for k in KEYBOARD_MATCH):
            kbds.append(dev)
    if tp is None:
        raise RuntimeError(f"Touchpad '{DEVICE_MATCH}' not found")
    return tp, kbds


def has_external_mouse():
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except Exception:
            continue
        lname = dev.name.lower()
        if any(ig in lname for ig in IGNORE_MICE):
            continue
        caps = dev.capabilities()
        if e.EV_REL in caps and e.EV_KEY in caps and e.BTN_LEFT in caps.get(e.EV_KEY, []):
            return True
        if any(h in lname for h in EXT_MOUSE_HINTS):
            return True
    return False


def clone_touchpad_uinput(dev):
    caps = {}
    for etype, items in dev.capabilities(absinfo=True).items():
        if etype != e.EV_SYN:
            caps[etype] = items
    # Keep exact dev.name so KWin matches kcminputrc (NaturalScroll, PointerAcceleration, etc.)
    return UInput(
        events=caps,
        name=dev.name,
        vendor=dev.info.vendor,
        product=dev.info.product,
        version=dev.info.version,
        bustype=dev.info.bustype,
        input_props=dev.input_props(),
    )


def adjust_volume(delta_steps):
    if delta_steps == 0:
        return
    pct = abs(delta_steps) * int(VOL_STEP * 100)
    op = "+" if delta_steps > 0 else "-"
    subprocess.Popen(
        ["wpctl", "set-volume", "-l", str(MAX_VOL), "@DEFAULT_AUDIO_SINK@", f"{pct}%{op}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _busctl_brightness(method, *args):
    out = subprocess.check_output(
        [
            "busctl", "--user", "call",
            "org.kde.Solid.PowerManagement",
            "/org/kde/Solid/PowerManagement/Actions/BrightnessControl",
            "org.kde.Solid.PowerManagement.Actions.BrightnessControl",
            method, *args,
        ],
        text=True,
    )
    return int(out.strip().split()[-1]) if not args else None


def adjust_brightness(delta_steps, state):
    if delta_steps == 0:
        return
    now = time.monotonic()
    # ponytail: cache D-Bus brightness for 0.8s to avoid rapid read lag during fast swipes
    if state["cur"] is None or (now - state["ts"]) > 0.8:
        state["max"] = _busctl_brightness("brightnessMax")
        state["cur"] = _busctl_brightness("brightness")
    bmax = state["max"] or 10000
    bmin = max(1, int(bmax * BRIGHT_MIN_PCT / 100))
    step_val = max(1, int(bmax * BRIGHT_PCT_STEP / 100))
    new_val = max(bmin, min(bmax, state["cur"] + delta_steps * step_val))
    state["cur"] = new_val
    state["ts"] = now
    subprocess.Popen(
        [
            "busctl", "--user", "call",
            "org.kde.Solid.PowerManagement",
            "/org/kde/Solid/PowerManagement/Actions/BrightnessControl",
            "org.kde.Solid.PowerManagement.Actions.BrightnessControl",
            "setBrightness", "i", str(new_val),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main():
    dev, kbds = find_devices()
    ui = clone_touchpad_uinput(dev)
    dev.grab()

    sel = selectors.DefaultSelector()
    sel.register(dev, selectors.EVENT_READ, data="tp")
    for k in kbds:
        sel.register(k, selectors.EVENT_READ, data="kbd")

    slots = {}
    cur_slot = 0
    candidate = None  # {"zone": str, "x0": int, "y0": int, "t0": float}
    mode = None       # None | "volume" | "brightness"
    anchor = None
    last_key_ts = 0.0
    last_mouse_check = 0.0
    ext_mouse = has_external_mouse()
    bright_state = {"cur": None, "max": 10000, "ts": 0.0}
    frame = []

    try:
        while True:
            events = sel.select(timeout=EXT_MOUSE_POLL_SEC)
            now = time.monotonic()
            if (now - last_mouse_check) >= EXT_MOUSE_POLL_SEC:
                ext_mouse = has_external_mouse()
                last_mouse_check = now

            for key, _ in events:
                if key.data == "kbd":
                    for kev in key.fileobj.read():
                        if kev.type == e.EV_KEY and kev.value in (1, 2):
                            last_key_ts = now
                    continue

                for ev in dev.read():
                    if ev.type == e.EV_ABS:
                        if ev.code == e.ABS_MT_SLOT:
                            cur_slot = ev.value
                        elif ev.code == e.ABS_MT_TRACKING_ID:
                            if ev.value == -1:
                                slots.pop(cur_slot, None)
                            else:
                                slots.setdefault(cur_slot, {"x": 0, "y": 0, "id": ev.value})
                                slots[cur_slot]["id"] = ev.value
                        elif ev.code == e.ABS_MT_POSITION_X:
                            slots.setdefault(cur_slot, {"x": 0, "y": 0, "id": 0})
                            slots[cur_slot]["x"] = ev.value
                        elif ev.code == e.ABS_MT_POSITION_Y:
                            slots.setdefault(cur_slot, {"x": 0, "y": 0, "id": 0})
                            slots[cur_slot]["y"] = ev.value

                    if ev.type != e.EV_SYN or ev.code != e.SYN_REPORT:
                        frame.append(ev)
                        continue

                    if ext_mouse:
                        # Auto-disable touchpad while external mouse is attached
                        mode = None
                        candidate = None
                        frame.clear()
                        continue

                    active = [s for s in slots.values() if s["id"] >= 0]
                    typing_blocked = (now - last_key_ts) < TYPING_LOCK_SEC

                    if len(active) == 1 and mode is None and not typing_blocked:
                        touch_down = any(
                            fe.type == e.EV_KEY and fe.code == e.BTN_TOUCH and fe.value == 1
                            for fe in frame
                        )
                        x, y = active[0]["x"], active[0]["y"]
                        if touch_down:
                            if x >= BRIGHT_X_MIN and y <= BRIGHT_Y_MAX:
                                candidate = {"zone": "brightness", "x0": x, "y0": y, "t0": now}
                            elif x >= VOL_EDGE_X and y > BRIGHT_Y_MAX:
                                candidate = {"zone": "volume", "x0": x, "y0": y, "t0": now}
                        elif candidate is not None and (now - candidate["t0"]) >= DWELL_SEC:
                            dx = abs(x - candidate["x0"])
                            dy = abs(y - candidate["y0"])
                            if candidate["zone"] == "brightness" and dx >= EDGE_DEADZONE and dx > dy:
                                mode = "brightness"
                                anchor = x
                                candidate = None
                            elif candidate["zone"] == "volume" and dy >= EDGE_DEADZONE and dy > dx:
                                mode = "volume"
                                anchor = y
                                candidate = None
                            elif dx >= EDGE_DEADZONE or dy >= EDGE_DEADZONE:
                                # Moved out of intended axis -> treat as normal pointer
                                candidate = None
                    elif len(active) != 1:
                        candidate = None

                    if mode is not None:
                        if len(active) != 1:
                            mode = None
                            anchor = None
                        elif mode == "volume":
                            cur_y = active[0]["y"]
                            dy = anchor - cur_y
                            steps = int(dy / STEP_Y)
                            if steps != 0:
                                adjust_volume(steps)
                                anchor -= steps * STEP_Y
                        elif mode == "brightness":
                            cur_x = active[0]["x"]
                            dx = cur_x - anchor
                            steps = int(dx / STEP_X)
                            if steps != 0:
                                adjust_brightness(steps, bright_state)
                                anchor += steps * STEP_X
                        frame.clear()
                        continue

                    for fe in frame:
                        ui.write_event(fe)
                    ui.syn()
                    frame.clear()
    finally:
        sel.close()
        try:
            dev.ungrab()
        except Exception:
            pass
        ui.close()


if __name__ == "__main__":
    if "--check" in sys.argv:
        d, kbds = find_devices()
        ui = clone_touchpad_uinput(d)
        ui.close()
        print(
            f"CHECK_OK: tp={d.path}, kbds={[k.path for k in kbds]}, "
            f"ext_mouse={has_external_mouse()}, vol_x>={VOL_EDGE_X}, bright=({BRIGHT_X_MIN}..1936, 0..{BRIGHT_Y_MAX})"
        )
        sys.exit(0)
    while True:
        try:
            main()
        except Exception as exc:
            print(f"Restarting after error: {exc}", file=sys.stderr)
            time.sleep(2)

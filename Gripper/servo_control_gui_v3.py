"""
ESP32 Hiwonder BLE Servo Control — UNT
Smooth gamepad/button/keyboard control version.

Features in this version:
- Named slots: support / thumb / pointer
- Per-slot angle limits
- Pair dropdowns show slot names
- Pair sliders dynamically update to match selected slot ranges
- Kill Switch button to stop motion and block further motion
- Soft Reset Kill button to clear kill state
- Learn function uses raw pygame events so it can learn:
    - joystick buttons
    - D-pad / hats
    - axis directions (triggers / sticks)
"""

import asyncio
import json
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from bleak import BleakClient, BleakScanner

try:
    import pygame
    PYGAME_AVAILABLE = True
except Exception:
    PYGAME_AVAILABLE = False

try:
    from PIL import Image, ImageTk
    PIL_AVAILABLE = True
except Exception:
    PIL_AVAILABLE = False


SERVICE_UUID = "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
RX_CHAR_UUID = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"
TX_CHAR_UUID = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"

UNT_GREEN      = "#00853E"
UNT_GREEN_DARK = "#00612D"
UNT_GREEN_LITE = "#E8F5EE"
BG_MAIN        = "#F2F2F2"
BG_HEADER      = "#171717"
BG_CARD        = "#FFFFFF"
TEXT_LABEL     = "#333333"
TEXT_SUBTLE    = "#777777"
BORDER         = "#D0D0D0"

KILL_RED          = "#C62828"
KILL_RED_DARK     = "#8E0000"
RESET_ORANGE      = "#EF6C00"
RESET_ORANGE_DARK = "#C43E00"

SLOT_NAMES = {
    1: "support",
    2: "thumb",
    3: "pointer"
}

SLOT_NAME_TO_NUM = {
    "support": 1,
    "thumb": 2,
    "pointer": 3
}

SLOT_DROPDOWN_VALUES = ["support", "thumb", "pointer"]

SLOT_LIMITS = {
    1: {"name": "support", "open": 90, "closed": 185},
    2: {"name": "thumb",   "open": 120.0, "closed": 35.0},
    3: {"name": "pointer", "open": 240.0, "closed": 155.0},
}

CONTROL_LOOP_MS       = 50
JOG_ANGLE_THRESHOLD   = 0.4
JOG_BLE_MIN_INTERVAL  = 0.06
JOG_MOVE_MS           = 80

DEFAULT_BTN_SPEED_DPS  = 30.0
DEFAULT_AXIS_SPEED_DPS = 60.0
DEFAULT_ACCEL_DPS2     = 120.0

AXIS_EVENT_THRESHOLD   = 0.6


class BleBridge:
    """
    All BLE I/O runs on a private asyncio loop in a daemon thread.
    send_line() is fire-and-forget so it never blocks Tk.
    """

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()

        self.client = None
        self.msg_queue = queue.Queue()
        self.status_queue = queue.Queue()
        self.rx_buffer = ""

        self._send_queue: asyncio.Queue = None
        asyncio.run_coroutine_threadsafe(
            self._start_send_queue(), self.loop
        ).result(timeout=2)

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    async def _start_send_queue(self):
        self._send_queue = asyncio.Queue()
        asyncio.ensure_future(self._send_worker())

    async def _send_worker(self):
        while True:
            line = await self._send_queue.get()
            if self.client and self.client.is_connected:
                try:
                    payload = (line.strip() + "\n").encode("utf-8")
                    await self.client.write_gatt_char(RX_CHAR_UUID, payload, response=False)
                except Exception:
                    pass
            self._send_queue.task_done()

    async def _scan(self):
        devices = await BleakScanner.discover(timeout=4.0)
        return [(d.name or "Unknown", d.address) for d in devices]

    def scan(self):
        return asyncio.run_coroutine_threadsafe(self._scan(), self.loop).result(timeout=10)

    async def _connect(self, address):
        if self.client and self.client.is_connected:
            await self.client.disconnect()
        self.client = BleakClient(address)
        await self.client.connect()
        await self.client.start_notify(TX_CHAR_UUID, self._notif)
        self.status_queue.put(("connected", address))

    def connect(self, address):
        return asyncio.run_coroutine_threadsafe(
            self._connect(address), self.loop
        ).result(timeout=12)

    async def _disconnect(self):
        if self.client:
            try:
                if self.client.is_connected:
                    await self.client.stop_notify(TX_CHAR_UUID)
                    await self.client.disconnect()
            finally:
                self.status_queue.put(("disconnected", ""))
        self.client = None

    def disconnect(self):
        return asyncio.run_coroutine_threadsafe(
            self._disconnect(), self.loop
        ).result(timeout=8)

    def send_line(self, line):
        if self._send_queue is not None:
            asyncio.run_coroutine_threadsafe(self._send_queue.put(line), self.loop)

    def _notif(self, sender, data: bytearray):
        try:
            text = data.decode("utf-8", errors="ignore")
        except Exception:
            return

        for ch in text:
            if ch in "\r\n":
                if self.rx_buffer.strip():
                    self.msg_queue.put(self.rx_buffer.strip())
                self.rx_buffer = ""
            else:
                self.rx_buffer += ch

    def is_connected(self):
        return self.client is not None and self.client.is_connected


class LearnButtonRow(tk.Frame):
    def __init__(self, master, title, variable, start_learn_cb):
        super().__init__(master, bg=BG_CARD)
        self.variable = variable

        tk.Label(self, text=title, bg=BG_CARD, fg=TEXT_LABEL,
                 font=("Segoe UI", 8)).pack(side="left", padx=(0, 6))

        tk.Label(self, textvariable=variable, width=14, bg="white",
                 fg=TEXT_LABEL, relief="solid", bd=1,
                 font=("Segoe UI", 8)).pack(side="left", padx=(0, 6))

        tk.Button(self, text="Learn", command=lambda: start_learn_cb(variable),
                  bg=UNT_GREEN, fg="white", relief="flat",
                  font=("Segoe UI", 8, "bold"),
                  activebackground=UNT_GREEN_DARK, activeforeground="white",
                  cursor="hand2", padx=8, pady=2).pack(side="left", padx=(0, 4))

        tk.Button(self, text="Clear", command=lambda: variable.set("None"),
                  bg="#E3E3E3", fg=TEXT_LABEL, relief="flat",
                  font=("Segoe UI", 8), activebackground="#CFCFCF",
                  cursor="hand2", padx=8, pady=2).pack(side="left")


class MotorPanel(tk.Frame):
    def __init__(self, master, slot_number, start_learn_cb):
        super().__init__(master, bg=BG_CARD, bd=0,
                         highlightbackground=BORDER, highlightthickness=1)
        self.slot = slot_number

        self.servo_id_var    = tk.IntVar(value=slot_number)
        self.angle_var       = tk.DoubleVar(value=SLOT_LIMITS[slot_number]["open"])
        self.move_ms_var     = tk.IntVar(value=300)
        self.jog_rate_var    = tk.DoubleVar(value=40.0)
        self.key_up_var      = tk.StringVar(value="")
        self.key_down_var    = tk.StringVar(value="")
        self.axis_map_var    = tk.StringVar(value="None")
        self.button_up_var   = tk.StringVar(value="None")
        self.button_down_var = tk.StringVar(value="None")
        self.deadband_var    = tk.DoubleVar(value=0.15)
        self.axis_speed_var  = tk.DoubleVar(value=DEFAULT_AXIS_SPEED_DPS)
        self.btn_speed_var   = tk.DoubleVar(value=DEFAULT_BTN_SPEED_DPS)

        self._start_learn_cb = start_learn_cb
        self._move_cb = None
        self._build()

    def get_open_angle(self):
        return SLOT_LIMITS[self.slot]["open"]

    def get_closed_angle(self):
        return SLOT_LIMITS[self.slot]["closed"]

    def clamp_angle(self, angle):
        low = min(self.get_open_angle(), self.get_closed_angle())
        high = max(self.get_open_angle(), self.get_closed_angle())
        return max(low, min(high, angle))

    def _lbl(self, parent, text, **kw):
        return tk.Label(parent, text=text, bg=BG_CARD, fg=TEXT_LABEL,
                        font=("Segoe UI", 8), **kw)

    def _ent(self, parent, var, w=8):
        return tk.Entry(parent, textvariable=var, width=w, relief="solid", bd=1,
                        bg="white", highlightbackground=BORDER,
                        highlightthickness=1, font=("Segoe UI", 8), fg=TEXT_LABEL)

    def _gbtn(self, parent, text, cmd, w=8):
        return tk.Button(parent, text=text, command=cmd, bg=UNT_GREEN, fg="white",
                         relief="flat", font=("Segoe UI", 8, "bold"),
                         activebackground=UNT_GREEN_DARK, activeforeground="white",
                         cursor="hand2", width=w, pady=2)

    def _build(self):
        tb = tk.Frame(self, bg=UNT_GREEN, height=24)
        tb.pack(fill="x")
        tb.pack_propagate(False)

        display_name = SLOT_NAMES.get(self.slot, f"slot {self.slot}")
        tk.Label(tb, text=f"  {display_name}", bg=UNT_GREEN, fg="white",
                 font=("Segoe UI", 9, "bold")).pack(side="left", pady=3)

        body = tk.Frame(self, bg=BG_CARD, padx=10, pady=8)
        body.pack(fill="x")

        self._lbl(body, "Servo ID").grid(row=0, column=0, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.servo_id_var).grid(row=0, column=1, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Angle (°)").grid(row=0, column=2, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.angle_var).grid(row=0, column=3, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Move ms").grid(row=0, column=4, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.move_ms_var).grid(row=0, column=5, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "KB jog °/s").grid(row=0, column=6, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.jog_rate_var).grid(row=0, column=7, sticky="w", padx=(0, 12), pady=2)

        self._lbl(body, "Key +").grid(row=1, column=0, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.key_up_var).grid(row=1, column=1, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Key −").grid(row=1, column=2, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.key_down_var).grid(row=1, column=3, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Deadband").grid(row=1, column=4, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.deadband_var).grid(row=1, column=5, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Axis").grid(row=1, column=6, sticky="w", padx=(0, 4), pady=2)
        ttk.Combobox(
            body, textvariable=self.axis_map_var, width=6, state="readonly",
            values=["None", "0", "1", "2", "3", "4", "5"]
        ).grid(row=1, column=7, sticky="w", padx=(0, 12), pady=2)

        self._lbl(body, "Axis °/s").grid(row=2, column=0, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.axis_speed_var).grid(row=2, column=1, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Btn °/s").grid(row=2, column=2, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.btn_speed_var).grid(row=2, column=3, sticky="w", padx=(0, 12), pady=2)

        bf = tk.Frame(body, bg=BG_CARD)
        bf.grid(row=2, column=4, columnspan=4, sticky="w", pady=2)
        LearnButtonRow(bf, "Btn +", self.button_up_var, self._start_learn_cb).pack(side="left", padx=(0, 12))
        LearnButtonRow(bf, "Btn −", self.button_down_var, self._start_learn_cb).pack(side="left")

        self._lbl(body, "Angle").grid(row=3, column=0, sticky="w", padx=(0, 4), pady=(6, 2))
        tk.Scale(
            body,
            from_=self.get_closed_angle(),
            to=self.get_open_angle(),
            variable=self.angle_var,
            orient="horizontal",
            length=300,
            bg=BG_CARD,
            troughcolor=UNT_GREEN_LITE,
            sliderrelief="flat",
            highlightthickness=0,
            activebackground=UNT_GREEN,
            fg=TEXT_LABEL,
            font=("Segoe UI", 7),
            resolution=0.1
        ).grid(row=3, column=1, columnspan=4, sticky="w", pady=(6, 2))

        self._gbtn(body, "Move", self.on_move, 8).grid(row=3, column=6, sticky="w", padx=4, pady=(6, 2))
        self._gbtn(body, "Open", self.on_center, 8).grid(row=3, column=7, sticky="w", padx=4, pady=(6, 2))

    def set_move_callback(self, cb):
        self._move_cb = cb

    def on_move(self):
        if self._move_cb:
            self._move_cb(self.slot)

    def on_center(self):
        self.angle_var.set(self.get_open_angle())
        if self._move_cb:
            self._move_cb(self.slot)

    def to_config(self):
        return {
            "slot": self.slot,
            "servo_id": self.servo_id_var.get(),
            "angle": self.angle_var.get(),
            "move_ms": self.move_ms_var.get(),
            "jog_rate": self.jog_rate_var.get(),
            "key_up": self.key_up_var.get(),
            "key_down": self.key_down_var.get(),
            "axis_map": self.axis_map_var.get(),
            "button_up": self.button_up_var.get(),
            "button_down": self.button_down_var.get(),
            "deadband": self.deadband_var.get(),
            "axis_speed": self.axis_speed_var.get(),
            "btn_speed": self.btn_speed_var.get()
        }

    def load_config(self, cfg):
        self.servo_id_var.set(cfg.get("servo_id", self.slot))
        self.angle_var.set(self.clamp_angle(cfg.get("angle", self.get_open_angle())))
        self.move_ms_var.set(cfg.get("move_ms", 300))
        self.jog_rate_var.set(cfg.get("jog_rate", 40.0))
        self.key_up_var.set(cfg.get("key_up", ""))
        self.key_down_var.set(cfg.get("key_down", ""))
        self.axis_map_var.set(cfg.get("axis_map", "None"))
        self.button_up_var.set(cfg.get("button_up", "None"))
        self.button_down_var.set(cfg.get("button_down", "None"))
        self.deadband_var.set(cfg.get("deadband", 0.15))
        self.axis_speed_var.set(cfg.get("axis_speed", DEFAULT_AXIS_SPEED_DPS))
        self.btn_speed_var.set(cfg.get("btn_speed", DEFAULT_BTN_SPEED_DPS))


class PairPanel(tk.Frame):
    def __init__(self, master, start_learn_cb):
        super().__init__(master, bg=BG_CARD, bd=0,
                         highlightbackground=BORDER, highlightthickness=1)

        self.slot1_var       = tk.StringVar(value="support")
        self.angle1_var      = tk.DoubleVar(value=SLOT_LIMITS[1]["open"])
        self.slot2_var       = tk.StringVar(value="thumb")
        self.angle2_var      = tk.DoubleVar(value=SLOT_LIMITS[2]["open"])
        self.move_ms_var     = tk.IntVar(value=300)
        self.jog_rate_var    = tk.DoubleVar(value=40.0)
        self.key_up_var      = tk.StringVar(value="")
        self.key_down_var    = tk.StringVar(value="")
        self.axis_map_var    = tk.StringVar(value="None")
        self.button_up_var   = tk.StringVar(value="None")
        self.button_down_var = tk.StringVar(value="None")
        self.deadband_var    = tk.DoubleVar(value=0.15)
        self.axis_speed_var  = tk.DoubleVar(value=DEFAULT_AXIS_SPEED_DPS)
        self.btn_speed_var   = tk.DoubleVar(value=DEFAULT_BTN_SPEED_DPS)

        self._start_learn_cb = start_learn_cb
        self._cb = None
        self.angle1_scale = None
        self.angle2_scale = None

        self._build()

        self.slot1_var.trace_add("write", self._on_slot1_changed)
        self.slot2_var.trace_add("write", self._on_slot2_changed)
        self._update_pair_slider_ranges()

    def _lbl(self, parent, text, **kw):
        return tk.Label(parent, text=text, bg=BG_CARD, fg=TEXT_LABEL,
                        font=("Segoe UI", 8), **kw)

    def _ent(self, parent, var, w=8):
        return tk.Entry(
            parent, textvariable=var, width=w, relief="solid", bd=1,
            bg="white", highlightbackground=BORDER, highlightthickness=1,
            font=("Segoe UI", 8), fg=TEXT_LABEL
        )

    def _gbtn(self, parent, text, cmd, w=8):
        return tk.Button(
            parent, text=text, command=cmd, bg=UNT_GREEN, fg="white",
            relief="flat", font=("Segoe UI", 8, "bold"),
            activebackground=UNT_GREEN_DARK, activeforeground="white",
            cursor="hand2", width=w, pady=2
        )

    def _slot_name_to_num_safe(self, slot_name, default_num):
        return SLOT_NAME_TO_NUM.get(slot_name, default_num)

    def _clamp_for_slot_name(self, slot_name, angle, default_num):
        slot_num = self._slot_name_to_num_safe(slot_name, default_num)
        low = min(SLOT_LIMITS[slot_num]["open"], SLOT_LIMITS[slot_num]["closed"])
        high = max(SLOT_LIMITS[slot_num]["open"], SLOT_LIMITS[slot_num]["closed"])
        return max(low, min(high, angle))

    def _update_slider_for_slot(self, scale_widget, angle_var, slot_name, default_num):
        slot_num = self._slot_name_to_num_safe(slot_name, default_num)
        open_angle = SLOT_LIMITS[slot_num]["open"]
        closed_angle = SLOT_LIMITS[slot_num]["closed"]

        if scale_widget is not None:
            scale_widget.config(from_=closed_angle, to=open_angle)

        try:
            current = float(angle_var.get())
        except Exception:
            current = open_angle

        angle_var.set(self._clamp_for_slot_name(slot_name, current, default_num))

    def _update_pair_slider_ranges(self):
        self._update_slider_for_slot(self.angle1_scale, self.angle1_var, self.slot1_var.get(), 1)
        self._update_slider_for_slot(self.angle2_scale, self.angle2_var, self.slot2_var.get(), 2)

    def _on_slot1_changed(self, *args):
        self._update_slider_for_slot(self.angle1_scale, self.angle1_var, self.slot1_var.get(), 1)

    def _on_slot2_changed(self, *args):
        self._update_slider_for_slot(self.angle2_scale, self.angle2_var, self.slot2_var.get(), 2)

    def _build(self):
        tb = tk.Frame(self, bg=UNT_GREEN, height=24)
        tb.pack(fill="x")
        tb.pack_propagate(False)
        tk.Label(tb, text="  Move Two Servos Together", bg=UNT_GREEN, fg="white",
                 font=("Segoe UI", 9, "bold")).pack(side="left", pady=3)

        body = tk.Frame(self, bg=BG_CARD, padx=10, pady=8)
        body.pack(fill="x")

        self._lbl(body, "Slot 1").grid(row=0, column=0, sticky="w", padx=(0, 4), pady=2)
        ttk.Combobox(
            body,
            textvariable=self.slot1_var,
            width=10,
            state="readonly",
            values=SLOT_DROPDOWN_VALUES
        ).grid(row=0, column=1, sticky="w", padx=(0, 12), pady=2)

        self._lbl(body, "Angle 1").grid(row=0, column=2, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.angle1_var).grid(row=0, column=3, sticky="w", padx=(0, 12), pady=2)

        self._lbl(body, "Slot 2").grid(row=0, column=4, sticky="w", padx=(0, 4), pady=2)
        ttk.Combobox(
            body,
            textvariable=self.slot2_var,
            width=10,
            state="readonly",
            values=SLOT_DROPDOWN_VALUES
        ).grid(row=0, column=5, sticky="w", padx=(0, 12), pady=2)

        self._lbl(body, "Angle 2").grid(row=0, column=6, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.angle2_var).grid(row=0, column=7, sticky="w", padx=(0, 12), pady=2)

        self._lbl(body, "Move ms").grid(row=1, column=0, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.move_ms_var).grid(row=1, column=1, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "KB jog °/s").grid(row=1, column=2, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.jog_rate_var).grid(row=1, column=3, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Key +").grid(row=1, column=4, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.key_up_var).grid(row=1, column=5, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Key −").grid(row=1, column=6, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.key_down_var).grid(row=1, column=7, sticky="w", padx=(0, 12), pady=2)

        self._lbl(body, "Deadband").grid(row=2, column=0, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.deadband_var).grid(row=2, column=1, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Axis").grid(row=2, column=2, sticky="w", padx=(0, 4), pady=2)
        ttk.Combobox(
            body, textvariable=self.axis_map_var, width=6, state="readonly",
            values=["None", "0", "1", "2", "3", "4", "5"]
        ).grid(row=2, column=3, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Axis °/s").grid(row=2, column=4, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.axis_speed_var).grid(row=2, column=5, sticky="w", padx=(0, 12), pady=2)
        self._lbl(body, "Btn °/s").grid(row=2, column=6, sticky="w", padx=(0, 4), pady=2)
        self._ent(body, self.btn_speed_var).grid(row=2, column=7, sticky="w", padx=(0, 12), pady=2)

        lf = tk.Frame(body, bg=BG_CARD)
        lf.grid(row=3, column=0, columnspan=8, sticky="w", pady=2)
        LearnButtonRow(lf, "Pair Btn +", self.button_up_var, self._start_learn_cb).pack(side="left", padx=(0, 12))
        LearnButtonRow(lf, "Pair Btn −", self.button_down_var, self._start_learn_cb).pack(side="left")

        self._lbl(body, "Angle 1").grid(row=4, column=0, sticky="w", padx=(0, 4), pady=(6, 2))
        self.angle1_scale = tk.Scale(
            body,
            from_=SLOT_LIMITS[1]["closed"],
            to=SLOT_LIMITS[1]["open"],
            variable=self.angle1_var,
            orient="horizontal",
            length=250,
            bg=BG_CARD,
            troughcolor=UNT_GREEN_LITE,
            sliderrelief="flat",
            highlightthickness=0,
            activebackground=UNT_GREEN,
            fg=TEXT_LABEL,
            font=("Segoe UI", 7),
            resolution=0.1
        )
        self.angle1_scale.grid(row=4, column=1, columnspan=3, sticky="w", pady=(6, 2))

        self._lbl(body, "Angle 2").grid(row=4, column=4, sticky="w", padx=(0, 4), pady=(6, 2))
        self.angle2_scale = tk.Scale(
            body,
            from_=SLOT_LIMITS[2]["closed"],
            to=SLOT_LIMITS[2]["open"],
            variable=self.angle2_var,
            orient="horizontal",
            length=250,
            bg=BG_CARD,
            troughcolor=UNT_GREEN_LITE,
            sliderrelief="flat",
            highlightthickness=0,
            activebackground=UNT_GREEN,
            fg=TEXT_LABEL,
            font=("Segoe UI", 7),
            resolution=0.1
        )
        self.angle2_scale.grid(row=4, column=5, columnspan=3, sticky="w", pady=(6, 2))

        self._gbtn(body, "Move Pair", self.on_move_pair, 10).grid(row=5, column=6, sticky="w", padx=4, pady=(6, 2))
        self._gbtn(body, "Open Pair", self.on_center_pair, 10).grid(row=5, column=7, sticky="w", padx=4, pady=(6, 2))

    def set_move_pair_callback(self, cb):
        self._cb = cb

    def on_move_pair(self):
        if self._cb:
            self._cb()

    def on_center_pair(self):
        s1 = self._slot_name_to_num_safe(self.slot1_var.get(), 1)
        s2 = self._slot_name_to_num_safe(self.slot2_var.get(), 2)

        self.angle1_var.set(SLOT_LIMITS[s1]["open"])
        self.angle2_var.set(SLOT_LIMITS[s2]["open"])

        if self._cb:
            self._cb()

    def to_config(self):
        return {
            "slot1": self.slot1_var.get(),
            "angle1": self.angle1_var.get(),
            "slot2": self.slot2_var.get(),
            "angle2": self.angle2_var.get(),
            "move_ms": self.move_ms_var.get(),
            "jog_rate": self.jog_rate_var.get(),
            "key_up": self.key_up_var.get(),
            "key_down": self.key_down_var.get(),
            "axis_map": self.axis_map_var.get(),
            "button_up": self.button_up_var.get(),
            "button_down": self.button_down_var.get(),
            "deadband": self.deadband_var.get(),
            "axis_speed": self.axis_speed_var.get(),
            "btn_speed": self.btn_speed_var.get()
        }

    def load_config(self, cfg):
        slot1 = cfg.get("slot1", "support")
        slot2 = cfg.get("slot2", "thumb")

        if isinstance(slot1, int):
            slot1 = SLOT_NAMES.get(slot1, "support")
        if isinstance(slot2, int):
            slot2 = SLOT_NAMES.get(slot2, "thumb")

        self.slot1_var.set(slot1)
        self.slot2_var.set(slot2)

        self._update_pair_slider_ranges()

        self.angle1_var.set(self._clamp_for_slot_name(
            self.slot1_var.get(),
            cfg.get("angle1", SLOT_LIMITS[1]["open"]),
            1
        ))
        self.angle2_var.set(self._clamp_for_slot_name(
            self.slot2_var.get(),
            cfg.get("angle2", SLOT_LIMITS[2]["open"]),
            2
        ))

        self.move_ms_var.set(cfg.get("move_ms", 300))
        self.jog_rate_var.set(cfg.get("jog_rate", 40.0))
        self.key_up_var.set(cfg.get("key_up", ""))
        self.key_down_var.set(cfg.get("key_down", ""))
        self.axis_map_var.set(cfg.get("axis_map", "None"))
        self.button_up_var.set(cfg.get("button_up", "None"))
        self.button_down_var.set(cfg.get("button_down", "None"))
        self.deadband_var.set(cfg.get("deadband", 0.15))
        self.axis_speed_var.set(cfg.get("axis_speed", DEFAULT_AXIS_SPEED_DPS))
        self.btn_speed_var.set(cfg.get("btn_speed", DEFAULT_BTN_SPEED_DPS))


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("ESP32 Hiwonder BLE Servo Control — UNT")
        self.geometry("1460x960")
        self.minsize(1220, 800)
        self.configure(bg=BG_MAIN)

        self.bridge = BleBridge()
        self.device_var = tk.StringVar()
        self.connection_var = tk.StringVar(value="Disconnected")
        self.gamepad_var = tk.StringVar(value="Not initialized")
        self.auto_status_var = tk.BooleanVar(value=True)
        self.learn_status_var = tk.StringVar(value="Learn mode idle")
        self.kill_status_var = tk.StringVar(value="Kill switch: OFF")

        self.kill_switch_active = False

        self.key_states: dict[str, bool] = {}
        self.velocity: dict = {1: 0.0, 2: 0.0, 3: 0.0, "pair": 0.0}
        self.last_sent: dict[int, float] = {}
        self.last_send_time: dict = {1: 0.0, 2: 0.0, 3: 0.0, "pair": 0.0}
        self.gp_was_active: dict = {1: False, 2: False, 3: False, "pair": False}

        self.learning_var = None
        self.last_loop_time = time.time()

        self._apply_style()
        self._build_gui()
        self._init_gamepad()

        self.bind_all("<KeyPress>", self.on_key_press)
        self.bind_all("<KeyRelease>", self.on_key_release)

        self.after(100, self._process_bridge_messages)
        self.after(CONTROL_LOOP_MS, self._control_loop)

    def _apply_style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure("TCombobox", fieldbackground="white", background="white",
                    relief="solid", borderwidth=1)
        s.configure("TNotebook", background=BG_MAIN)
        s.configure("TNotebook.Tab", background=BG_MAIN, foreground=TEXT_SUBTLE,
                    font=("Segoe UI", 9), padding=[12, 5])
        s.map("TNotebook.Tab", background=[("selected", BG_CARD)],
              foreground=[("selected", UNT_GREEN)])

    def _make_logo_image(self, path, size=(110, 34)):
        if not PIL_AVAILABLE or not os.path.exists(path):
            return None
        try:
            img = Image.open(path).convert("RGBA")
            img = img.resize(size, Image.LANCZOS)
            img.putdata([
                (255, 255, 255, 0) if r > 235 and g > 235 and b > 235 else (r, g, b, a)
                for r, g, b, a in img.getdata()
            ])
            return ImageTk.PhotoImage(img)
        except Exception:
            return None

    def _build_gui(self):
        self._build_header()
        self._build_toolbar()
        self._build_tabs()
        self._build_statusbar()

    def _build_header(self):
        header = tk.Frame(self, bg=BG_HEADER, height=46)
        header.pack(fill="x")
        header.pack_propagate(False)

        lf = tk.Frame(header, bg=BG_HEADER)
        lf.pack(side="left", fill="y", padx=10)

        logo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "UNTLogo.png")
        self._logo_img = self._make_logo_image(logo)

        if self._logo_img:
            tk.Label(lf, image=self._logo_img, bg=BG_HEADER).pack(side="left", pady=6)
        else:
            tk.Label(lf, text="UNT", bg=BG_HEADER, fg=UNT_GREEN,
                     font=("Segoe UI", 18, "bold")).pack(side="left", pady=6)

        tk.Label(lf, text="  ESP32 Hiwonder Servo Control", bg=BG_HEADER, fg="white",
                 font=("Segoe UI", 11, "bold")).pack(side="left", pady=8)

        rf = tk.Frame(header, bg=BG_HEADER)
        rf.pack(side="right", fill="y", padx=10)

        tk.Button(
            rf, text="Soft Reset Kill", command=self.reset_kill_switch,
            bg=RESET_ORANGE, fg="white", relief="flat",
            font=("Segoe UI", 9, "bold"),
            activebackground=RESET_ORANGE_DARK, activeforeground="white",
            cursor="hand2", padx=12, pady=4
        ).pack(side="right", padx=(6, 0), pady=8)

        tk.Button(
            rf, text="KILL SWITCH", command=self.activate_kill_switch,
            bg=KILL_RED, fg="white", relief="flat",
            font=("Segoe UI", 9, "bold"),
            activebackground=KILL_RED_DARK, activeforeground="white",
            cursor="hand2", padx=12, pady=4
        ).pack(side="right", padx=(6, 0), pady=8)

        tk.Button(
            rf, text="Home All", command=self.home_all,
            bg=UNT_GREEN, fg="white", relief="flat",
            font=("Segoe UI", 9, "bold"),
            activebackground=UNT_GREEN_DARK, activeforeground="white",
            cursor="hand2", padx=12, pady=4
        ).pack(side="right", padx=(6, 0), pady=8)

        tk.Button(
            rf, text="Stop", command=lambda: self.send_cmd("STOP"),
            bg="#666666", fg="white", relief="flat",
            font=("Segoe UI", 9, "bold"),
            activebackground="#333333", activeforeground="white",
            cursor="hand2", padx=12, pady=4
        ).pack(side="right", padx=(6, 0), pady=8)

        tk.Frame(self, bg=UNT_GREEN, height=2).pack(fill="x")

    def _build_toolbar(self):
        bar = tk.Frame(self, bg=BG_MAIN, pady=4)
        bar.pack(fill="x", padx=10)

        def sb(text, cmd, accent=False):
            bg = UNT_GREEN if accent else "#E3E3E3"
            fg = "white" if accent else TEXT_LABEL
            abg = UNT_GREEN_DARK if accent else "#CFCFCF"
            tk.Button(bar, text=text, command=cmd, bg=bg, fg=fg, relief="flat",
                      font=("Segoe UI", 8), activebackground=abg, activeforeground=fg,
                      cursor="hand2", padx=8, pady=3).pack(side="left", padx=3)

        sb("Scan BLE", self.scan_ble, accent=True)
        self.device_combo = ttk.Combobox(bar, textvariable=self.device_var,
                                         width=34, state="readonly", font=("Segoe UI", 8))
        self.device_combo.pack(side="left", padx=6)
        sb("Connect", self.connect_ble, accent=True)
        sb("Disconnect", self.disconnect_ble)
        sb("Ping", lambda: self.send_cmd("PING"))
        sb("Status", lambda: self.send_cmd("STATUS"))

        self.conn_badge = tk.Label(bar, textvariable=self.connection_var,
                                   bg="#CC3333", fg="white",
                                   font=("Segoe UI", 8, "bold"),
                                   padx=8, pady=3)
        self.conn_badge.pack(side="left", padx=8)

    def _build_tabs(self):
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=(2, 0))

        motor_tab = tk.Frame(nb, bg=BG_MAIN)
        nb.add(motor_tab, text=" Motor Control ")
        self._build_motor_tab(motor_tab)

        settings_tab = tk.Frame(nb, bg=BG_MAIN)
        nb.add(settings_tab, text=" System / Settings ")
        self._build_system_tab(settings_tab)

        log_tab = tk.Frame(nb, bg=BG_MAIN)
        nb.add(log_tab, text=" Log ")
        self._build_log_tab(log_tab)

    def _build_motor_tab(self, parent):
        outer = tk.Frame(parent, bg=BG_MAIN, padx=8, pady=6)
        outer.pack(fill="both", expand=True)

        self.pair_panel = PairPanel(outer, self.start_button_learning)
        self.pair_panel.pack(fill="x", pady=4)
        self.pair_panel.set_move_pair_callback(self.move_pair)

        self.panels = []
        for slot in (1, 2, 3):
            panel = MotorPanel(outer, slot, self.start_button_learning)
            panel.pack(fill="x", pady=4)
            panel.set_move_callback(self.move_slot)
            self.panels.append(panel)

    def _card(self, parent, title):
        card = tk.Frame(parent, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
        tb = tk.Frame(card, bg=UNT_GREEN_LITE, height=26)
        tb.pack(fill="x")
        tb.pack_propagate(False)
        tk.Label(tb, text=f"  {title}", bg=UNT_GREEN_LITE, fg=UNT_GREEN_DARK,
                 font=("Segoe UI", 8, "bold")).pack(side="left", pady=4)
        return card

    def _sbtn(self, parent, text, cmd):
        tk.Button(parent, text=text, command=cmd, bg=UNT_GREEN, fg="white",
                  relief="flat", font=("Segoe UI", 8, "bold"),
                  activebackground=UNT_GREEN_DARK, activeforeground="white",
                  cursor="hand2", padx=10, pady=4).pack(anchor="w", padx=12, pady=4)

    def _build_system_tab(self, parent):
        outer = tk.Frame(parent, bg=BG_MAIN, padx=18, pady=14)
        outer.pack(fill="both", expand=True)

        c = self._card(outer, "BLE Controls")
        c.pack(fill="x", pady=(0, 10))
        tk.Checkbutton(c, text="Auto request STATUS after move", variable=self.auto_status_var,
                       bg=BG_CARD, fg=TEXT_LABEL, activebackground=BG_CARD,
                       selectcolor=BG_CARD, font=("Segoe UI", 8)
                       ).pack(anchor="w", padx=12, pady=6)
        self._sbtn(c, "Push Servo IDs to ESP32", self.push_ids)
        self._sbtn(c, "Send PING", lambda: self.send_cmd("PING"))
        self._sbtn(c, "Send STATUS", lambda: self.send_cmd("STATUS"))

        cfg = self._card(outer, "Configuration")
        cfg.pack(fill="x", pady=(0, 10))
        self._sbtn(cfg, "Save Config", self.save_config)
        self._sbtn(cfg, "Load Config", self.load_config)

        gp = self._card(outer, "Gamepad / BT Controller")
        gp.pack(fill="x", pady=(0, 10))
        tk.Label(gp, textvariable=self.gamepad_var, bg=BG_CARD, fg=TEXT_LABEL,
                 font=("Segoe UI", 8), wraplength=760, justify="left"
                 ).pack(anchor="w", padx=12, pady=(8, 2))
        tk.Label(gp, textvariable=self.learn_status_var, bg=BG_CARD, fg=UNT_GREEN_DARK,
                 font=("Segoe UI", 8, "bold"), wraplength=760, justify="left"
                 ).pack(anchor="w", padx=12, pady=(0, 4))
        tk.Label(gp, textvariable=self.kill_status_var, bg=BG_CARD,
                 fg=KILL_RED, font=("Segoe UI", 8, "bold"),
                 wraplength=760, justify="left"
                 ).pack(anchor="w", padx=12, pady=(0, 4))
        self._sbtn(gp, "Re-scan Gamepad", self._rescan_gamepad)

        tips = self._card(outer, "Control Tips")
        tips.pack(fill="x")
        tk.Label(
            tips, justify="left", bg=BG_CARD, fg=TEXT_SUBTLE, font=("Segoe UI", 8),
            text=(
                "Click Learn next to Btn +/− then press any controller input.\n"
                "Learn supports buttons, D-pad directions, and trigger/stick directions.\n"
                "Axis °/s = max speed for analog stick. Btn °/s = speed while button held.\n"
                "Kill Switch blocks all motion until Soft Reset Kill is pressed."
            )
        ).pack(anchor="w", padx=12, pady=8)

    def _build_log_tab(self, parent):
        f = tk.Frame(parent, bg=BG_MAIN, padx=10, pady=10)
        f.pack(fill="both", expand=True)

        tk.Button(f, text="Clear Log", command=lambda: self.log_text.delete("1.0", "end"),
                  bg="#E0E0E0", fg=TEXT_LABEL, relief="flat", font=("Segoe UI", 8),
                  padx=10, pady=4).pack(anchor="w", pady=(0, 6))

        self.log_text = tk.Text(
            f, wrap="word", bg="#1A1A1A", fg="#C8FAD6",
            font=("Consolas", 8), relief="flat",
            insertbackground="white", selectbackground=UNT_GREEN
        )
        sb = ttk.Scrollbar(f, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(fill="both", expand=True)

    def _build_statusbar(self):
        bar = tk.Frame(self, bg="#DDDDDD", height=20)
        bar.pack(fill="x", side="bottom")
        bar.pack_propagate(False)
        tk.Frame(bar, bg=UNT_GREEN, width=4).pack(side="left", fill="y")
        self.status_label = tk.Label(bar, text="System ready", bg="#DDDDDD",
                                     fg=TEXT_SUBTLE, font=("Segoe UI", 8))
        self.status_label.pack(side="left", padx=8)

    def log(self, text):
        ts = time.strftime("%H:%M:%S")
        self.log_text.insert("end", f"[{ts}] {text}\n")
        self.log_text.see("end")
        self.status_label.configure(text=f"[{ts}]  {text[:120]}")

    def _zero_motion_state(self):
        for key in self.velocity:
            self.velocity[key] = 0.0
        for key in self.gp_was_active:
            self.gp_was_active[key] = False
        for key in self.last_send_time:
            self.last_send_time[key] = 0.0

    def activate_kill_switch(self):
        self.kill_switch_active = True
        self.kill_status_var.set("Kill switch: ON")
        self._zero_motion_state()
        if self.bridge.is_connected():
            self.bridge.send_line("STOP")
        self.log("KILL SWITCH ACTIVATED — motion blocked until reset.")

    def reset_kill_switch(self):
        self.kill_switch_active = False
        self.kill_status_var.set("Kill switch: OFF")
        self._zero_motion_state()
        self.log("Kill switch cleared with soft reset.")

    def scan_ble(self):
        try:
            devs = self.bridge.scan()
            if not devs:
                messagebox.showinfo("Scan", "No BLE devices found.")
                return
            vals = [f"{n} | {a}" for n, a in devs]
            self.device_combo["values"] = vals
            self.device_var.set(next((v for v in vals if v.startswith("ESP32_Servo_BLE")), vals[0]))
            self.log(f"Found {len(vals)} BLE device(s)")
        except Exception as e:
            messagebox.showerror("BLE Scan Error", str(e))

    def connect_ble(self):
        sel = self.device_var.get().strip()
        if not sel or "|" not in sel:
            messagebox.showwarning("Connect", "Select a BLE device first.")
            return
        try:
            self.bridge.connect(sel.split("|", 1)[1].strip())
            self._set_connected(True)
            self.log(f"Connected to {sel}")
            self.send_cmd("STATUS")
        except Exception as e:
            messagebox.showerror("BLE Connect Error", str(e))

    def disconnect_ble(self):
        try:
            self.bridge.disconnect()
            self._set_connected(False)
            self.log("Disconnected")
        except Exception as e:
            messagebox.showerror("BLE Disconnect Error", str(e))

    def _set_connected(self, v):
        if v:
            self.connection_var.set("Connected")
            self.conn_badge.configure(bg=UNT_GREEN)
        else:
            self.connection_var.set("Disconnected")
            self.conn_badge.configure(bg="#CC3333")

    def send_cmd(self, line):
        if not self.bridge.is_connected():
            self.log("Not connected")
            return
        self.bridge.send_line(line)
        self.log(f"> {line}")

    def _jog(self, line):
        if self.kill_switch_active:
            return
        if self.bridge.is_connected():
            self.bridge.send_line(line)

    def _process_bridge_messages(self):
        try:
            while True:
                line = self.bridge.msg_queue.get_nowait()
                self._handle_msg(line)
        except queue.Empty:
            pass

        try:
            while True:
                status, _ = self.bridge.status_queue.get_nowait()
                self._set_connected(status == "connected")
        except queue.Empty:
            pass

        self.after(100, self._process_bridge_messages)

    def _handle_msg(self, line):
        self.log(line)
        if line.startswith("READY"):
            self._set_connected(True)

    def home_all(self):
        if self.kill_switch_active:
            self.log("Kill switch is active — Home All blocked.")
            return

        for p in self.panels:
            open_angle = SLOT_LIMITS[p.slot]["open"]
            p.angle_var.set(open_angle)

        s1 = SLOT_NAME_TO_NUM.get(self.pair_panel.slot1_var.get(), 1)
        s2 = SLOT_NAME_TO_NUM.get(self.pair_panel.slot2_var.get(), 2)
        self.pair_panel.angle1_var.set(SLOT_LIMITS[s1]["open"])
        self.pair_panel.angle2_var.set(SLOT_LIMITS[s2]["open"])

        self.send_cmd("HOME")

        for s in (1, 2, 3):
            self.last_sent[s] = SLOT_LIMITS[s]["open"]
            self.velocity[s] = 0.0

        self.velocity["pair"] = 0.0
        if self.auto_status_var.get():
            self.send_cmd("STATUS")

    def move_slot(self, slot, jog=False):
        if self.kill_switch_active:
            if not jog:
                self.log("Kill switch is active — slot move blocked.")
            return

        p = next((x for x in self.panels if x.slot == slot), None)
        if not p:
            return

        try:
            angle = float(p.angle_var.get())
        except Exception:
            angle = p.get_open_angle()

        angle = p.clamp_angle(angle)
        p.angle_var.set(angle)

        try:
            ms = int(p.move_ms_var.get())
        except Exception:
            ms = 300
            p.move_ms_var.set(ms)

        if jog:
            self._jog(f"JOG {slot} {angle:.1f} {JOG_MOVE_MS}")
            self.last_sent[slot] = angle
        else:
            try:
                sid = int(p.servo_id_var.get())
            except Exception:
                sid = slot
                p.servo_id_var.set(sid)
            self.send_cmd(f"ID {slot} {sid}")
            self.send_cmd(f"SPEED {slot} {ms}")
            self.send_cmd(f"SET {slot} {angle:.1f} {ms}")
            self.last_sent[slot] = angle
            if self.auto_status_var.get():
                self.send_cmd("STATUS")

    def move_pair(self, jog=False):
        if self.kill_switch_active:
            if not jog:
                self.log("Kill switch is active — pair move blocked.")
            return

        try:
            s1_name = self.pair_panel.slot1_var.get()
            s2_name = self.pair_panel.slot2_var.get()
            s1 = SLOT_NAME_TO_NUM[s1_name]
            s2 = SLOT_NAME_TO_NUM[s2_name]
            a1 = float(self.pair_panel.angle1_var.get())
            a2 = float(self.pair_panel.angle2_var.get())
            ms = int(self.pair_panel.move_ms_var.get())
        except Exception:
            if not jog:
                self.log("Invalid pair move values")
            return

        if s1 == s2 or ms <= 0:
            if not jog:
                self.log("Pair move error")
            return

        p1 = next((x for x in self.panels if x.slot == s1), None)
        p2 = next((x for x in self.panels if x.slot == s2), None)
        if not p1 or not p2:
            return

        a1 = p1.clamp_angle(a1)
        a2 = p2.clamp_angle(a2)
        self.pair_panel.angle1_var.set(a1)
        self.pair_panel.angle2_var.set(a2)

        if jog:
            self._jog(f"SET2 {s1} {a1:.1f} {s2} {a2:.1f} {JOG_MOVE_MS}")
            self.last_sent[s1] = a1
            self.last_sent[s2] = a2
        else:
            try:
                sid1 = int(p1.servo_id_var.get())
            except Exception:
                sid1 = s1
                p1.servo_id_var.set(sid1)

            try:
                sid2 = int(p2.servo_id_var.get())
            except Exception:
                sid2 = s2
                p2.servo_id_var.set(sid2)

            self.send_cmd(f"ID {s1} {sid1}")
            self.send_cmd(f"ID {s2} {sid2}")
            self.send_cmd(f"SET2 {s1} {a1:.1f} {s2} {a2:.1f} {ms}")

            p1.angle_var.set(a1)
            p1.move_ms_var.set(ms)
            p2.angle_var.set(a2)
            p2.move_ms_var.set(ms)

            self.last_sent[s1] = a1
            self.last_sent[s2] = a2
            if self.auto_status_var.get():
                self.send_cmd("STATUS")

    def push_ids(self):
        for p in self.panels:
            try:
                sid = int(p.servo_id_var.get())
            except Exception:
                sid = p.slot
                p.servo_id_var.set(sid)

            try:
                ms = int(p.move_ms_var.get())
            except Exception:
                ms = 300
                p.move_ms_var.set(ms)

            self.send_cmd(f"ID {p.slot} {sid}")
            self.send_cmd(f"SPEED {p.slot} {ms}")

        self.send_cmd("STATUS")

    def on_key_press(self, event):
        self.key_states[(event.keysym or "").lower()] = True

    def on_key_release(self, event):
        key = (event.keysym or "").lower()
        was = self.key_states.get(key, False)
        self.key_states[key] = False
        if not was:
            return

        if self.kill_switch_active:
            return

        for p in self.panels:
            if key in (p.key_up_var.get().strip().lower(),
                       p.key_down_var.get().strip().lower()):
                self.velocity[p.slot] = 0.0
                self.move_slot(p.slot, jog=False)
                return

        pp = self.pair_panel
        if key in (pp.key_up_var.get().strip().lower(),
                   pp.key_down_var.get().strip().lower()):
            self.velocity["pair"] = 0.0
            self.move_pair(jog=False)

    def start_button_learning(self, target_var):
        if not PYGAME_AVAILABLE:
            self.learn_status_var.set("pygame not available — cannot learn controller inputs.")
            return

        if not hasattr(self, "joystick"):
            self.learn_status_var.set(
                "No gamepad detected. Plug in controller and click Re-scan Gamepad."
            )
            return

        try:
            pygame.event.pump()
            pygame.event.clear()
        except Exception as e:
            self.learn_status_var.set(f"Could not start learn mode: {e}")
            return

        self.learning_var = target_var
        self.learn_status_var.set(
            "✓ Learn mode active — press any controller button, D-pad direction, or trigger/stick direction now."
        )

        if not getattr(self, "_learn_poll_running", False):
            self._learn_poll_running = True
            self.after(20, self._learn_poll)

    def _learn_poll(self):
        if self.learning_var is None:
            self._learn_poll_running = False
            return

        if not hasattr(self, "joystick"):
            self.learn_status_var.set("Gamepad lost during learn. Try again.")
            self.learning_var = None
            self._learn_poll_running = False
            return

        try:
            events = pygame.event.get()
        except Exception as e:
            self.learn_status_var.set(f"Gamepad read error during learn: {e}")
            self.learning_var = None
            self._learn_poll_running = False
            return

        for event in events:
            if event.type == pygame.JOYBUTTONDOWN:
                learned = f"BTN:{event.button}"
                self.learning_var.set(learned)
                self.learn_status_var.set(f"✅ Learned {learned}")
                self.log(f"Learned controller input {learned}")
                self.learning_var = None
                self._learn_poll_running = False
                return

            if event.type == pygame.JOYHATMOTION:
                hx, hy = event.value
                learned = None

                if (hx, hy) == (0, 1):
                    learned = f"HAT:{event.hat}:UP"
                elif (hx, hy) == (0, -1):
                    learned = f"HAT:{event.hat}:DOWN"
                elif (hx, hy) == (-1, 0):
                    learned = f"HAT:{event.hat}:LEFT"
                elif (hx, hy) == (1, 0):
                    learned = f"HAT:{event.hat}:RIGHT"

                if learned is not None:
                    self.learning_var.set(learned)
                    self.learn_status_var.set(f"✅ Learned {learned}")
                    self.log(f"Learned controller input {learned}")
                    self.learning_var = None
                    self._learn_poll_running = False
                    return

            if event.type == pygame.JOYAXISMOTION:
                learned = None
                if event.value > AXIS_EVENT_THRESHOLD:
                    learned = f"AXIS:{event.axis}:+"
                elif event.value < -AXIS_EVENT_THRESHOLD:
                    learned = f"AXIS:{event.axis}:-"

                if learned is not None:
                    self.learning_var.set(learned)
                    self.learn_status_var.set(f"✅ Learned {learned}")
                    self.log(f"Learned controller input {learned}")
                    self.learning_var = None
                    self._learn_poll_running = False
                    return

        self.after(20, self._learn_poll)

    def _process_button_learning(self):
        pass

    def _init_gamepad(self):
        if not PYGAME_AVAILABLE:
            self.gamepad_var.set("pygame not installed — gamepad unavailable")
            return
        try:
            pygame.init()
            pygame.joystick.init()
            if pygame.joystick.get_count() == 0:
                self.gamepad_var.set("No gamepad detected")
                return

            self.joystick = pygame.joystick.Joystick(0)
            self.joystick.init()
            pygame.event.pump()
            pygame.event.clear()

            self.gamepad_var.set(
                f"Active: {self.joystick.get_name()} | "
                f"buttons={self.joystick.get_numbuttons()} | "
                f"axes={self.joystick.get_numaxes()} | "
                f"hats={self.joystick.get_numhats()}"
            )

        except Exception as e:
            self.gamepad_var.set(f"Gamepad init failed: {e}")

    def _rescan_gamepad(self):
        if not PYGAME_AVAILABLE:
            self.gamepad_var.set("pygame not installed — gamepad unavailable")
            return
        try:
            pygame.joystick.quit()
            pygame.joystick.init()
            count = pygame.joystick.get_count()
            if count == 0:
                self.gamepad_var.set("No gamepad detected — plug in controller and try again")
                if hasattr(self, "joystick"):
                    del self.joystick
                return

            self.joystick = pygame.joystick.Joystick(0)
            self.joystick.init()
            pygame.event.pump()
            pygame.event.clear()

            self.gamepad_var.set(
                f"Active: {self.joystick.get_name()} | "
                f"buttons={self.joystick.get_numbuttons()} | "
                f"axes={self.joystick.get_numaxes()} | "
                f"hats={self.joystick.get_numhats()}"
            )
            self.learn_status_var.set("Gamepad ready. Click Learn to assign inputs.")
            self.log(f"Gamepad re-scanned: {self.joystick.get_name()}")

        except Exception as e:
            self.gamepad_var.set(f"Gamepad re-scan failed: {e}")

    def _control_active_from_binding(self, binding):
        """
        Supports:
          BTN:0
          HAT:0:UP / DOWN / LEFT / RIGHT
          AXIS:2:+ / AXIS:2:-
        """
        if not hasattr(self, "joystick") or not binding or binding == "None":
            return False

        try:
            pygame.event.pump()

            if binding.startswith("BTN:"):
                idx = int(binding.split(":")[1])
                return 0 <= idx < self.joystick.get_numbuttons() and bool(self.joystick.get_button(idx))

            if binding.startswith("HAT:"):
                _, hat_idx, direction = binding.split(":")
                hat_idx = int(hat_idx)
                if not (0 <= hat_idx < self.joystick.get_numhats()):
                    return False

                hx, hy = self.joystick.get_hat(hat_idx)
                if direction == "UP":
                    return hy == 1
                if direction == "DOWN":
                    return hy == -1
                if direction == "LEFT":
                    return hx == -1
                if direction == "RIGHT":
                    return hx == 1
                return False

            if binding.startswith("AXIS:"):
                _, axis_idx, sign = binding.split(":")
                axis_idx = int(axis_idx)
                if not (0 <= axis_idx < self.joystick.get_numaxes()):
                    return False

                val = float(self.joystick.get_axis(axis_idx))
                if sign == "+":
                    return val > AXIS_EVENT_THRESHOLD
                if sign == "-":
                    return val < -AXIS_EVENT_THRESHOLD
                return False

        except Exception:
            return False

        return False

    def _read_button(self, var_val):
        return self._control_active_from_binding(var_val)

    def _read_axis(self, var_val):
        if not hasattr(self, "joystick") or var_val in ("", "None", None):
            return None
        try:
            i = int(var_val)
            if 0 <= i < self.joystick.get_numaxes():
                return float(self.joystick.get_axis(i))
            return None
        except ValueError:
            return None

    def _control_loop(self):
        now = time.time()
        dt = max(0.001, now - self.last_loop_time)
        self.last_loop_time = now

        if PYGAME_AVAILABLE and hasattr(self, "joystick"):
            try:
                pygame.event.pump()
            except Exception:
                pass
            self._process_button_learning()

        if self.kill_switch_active:
            self._zero_motion_state()
            self.after(CONTROL_LOOP_MS, self._control_loop)
            return

        for p in self.panels:
            try:
                cur = float(p.angle_var.get())
            except Exception:
                cur = p.get_open_angle()
                p.angle_var.set(cur)

            try:
                deadband = float(p.deadband_var.get())
            except Exception:
                deadband = 0.15

            try:
                axis_spd = float(p.axis_speed_var.get())
            except Exception:
                axis_spd = DEFAULT_AXIS_SPEED_DPS

            try:
                btn_spd = float(p.btn_speed_var.get())
            except Exception:
                btn_spd = DEFAULT_BTN_SPEED_DPS

            try:
                kb_rate = float(p.jog_rate_var.get())
            except Exception:
                kb_rate = 40.0

            target_vel = 0.0
            gp_active = False

            ku = p.key_up_var.get().strip().lower()
            kd = p.key_down_var.get().strip().lower()
            if ku and self.key_states.get(ku, False):
                target_vel += kb_rate
            if kd and self.key_states.get(kd, False):
                target_vel -= kb_rate

            raw = self._read_axis(p.axis_map_var.get())
            if raw is not None and abs(raw) >= deadband:
                target_vel = raw * axis_spd
                gp_active = True

            bu = self._read_button(p.button_up_var.get())
            bd_ = self._read_button(p.button_down_var.get())
            if bu and not bd_:
                target_vel = btn_spd
                gp_active = True
            elif bd_ and not bu:
                target_vel = -btn_spd
                gp_active = True

            max_dv = DEFAULT_ACCEL_DPS2 * dt
            dv = target_vel - self.velocity[p.slot]
            self.velocity[p.slot] += max(-max_dv, min(max_dv, dv))

            if abs(self.velocity[p.slot]) > 0.05:
                new = p.clamp_angle(cur + self.velocity[p.slot] * dt)
                p.angle_var.set(round(new, 1))
                ls = self.last_sent.get(p.slot)
                lt = self.last_send_time[p.slot]
                if (ls is None or abs(new - ls) >= JOG_ANGLE_THRESHOLD) and (now - lt) >= JOG_BLE_MIN_INTERVAL:
                    self.move_slot(p.slot, jog=True)
                    self.last_send_time[p.slot] = now

            if self.gp_was_active[p.slot] and not gp_active and abs(self.velocity[p.slot]) < 0.5:
                self.move_slot(p.slot, jog=False)
            self.gp_was_active[p.slot] = gp_active

        pp = self.pair_panel
        try:
            a1 = float(pp.angle1_var.get())
            a2 = float(pp.angle2_var.get())
        except Exception:
            s1 = SLOT_NAME_TO_NUM.get(pp.slot1_var.get(), 1)
            s2 = SLOT_NAME_TO_NUM.get(pp.slot2_var.get(), 2)
            a1 = SLOT_LIMITS[s1]["open"]
            a2 = SLOT_LIMITS[s2]["open"]
            pp.angle1_var.set(a1)
            pp.angle2_var.set(a2)

        try:
            deadband = float(pp.deadband_var.get())
        except Exception:
            deadband = 0.15

        try:
            axis_spd = float(pp.axis_speed_var.get())
        except Exception:
            axis_spd = DEFAULT_AXIS_SPEED_DPS

        try:
            btn_spd = float(pp.btn_speed_var.get())
        except Exception:
            btn_spd = DEFAULT_BTN_SPEED_DPS

        try:
            kb_rate = float(pp.jog_rate_var.get())
        except Exception:
            kb_rate = 40.0

        target_vel = 0.0
        gp_active = False

        ku = pp.key_up_var.get().strip().lower()
        kd = pp.key_down_var.get().strip().lower()
        if ku and self.key_states.get(ku, False):
            target_vel += kb_rate
        if kd and self.key_states.get(kd, False):
            target_vel -= kb_rate

        raw = self._read_axis(pp.axis_map_var.get())
        if raw is not None and abs(raw) >= deadband:
            target_vel = raw * axis_spd
            gp_active = True

        bu = self._read_button(pp.button_up_var.get())
        bd_ = self._read_button(pp.button_down_var.get())
        if bu and not bd_:
            target_vel = btn_spd
            gp_active = True
        elif bd_ and not bu:
            target_vel = -btn_spd
            gp_active = True

        max_dv = DEFAULT_ACCEL_DPS2 * dt
        dv = target_vel - self.velocity["pair"]
        self.velocity["pair"] += max(-max_dv, min(max_dv, dv))

        if abs(self.velocity["pair"]) > 0.05:
            s1 = SLOT_NAME_TO_NUM.get(pp.slot1_var.get(), 1)
            s2 = SLOT_NAME_TO_NUM.get(pp.slot2_var.get(), 2)

            low1 = min(SLOT_LIMITS[s1]["open"], SLOT_LIMITS[s1]["closed"])
            high1 = max(SLOT_LIMITS[s1]["open"], SLOT_LIMITS[s1]["closed"])
            low2 = min(SLOT_LIMITS[s2]["open"], SLOT_LIMITS[s2]["closed"])
            high2 = max(SLOT_LIMITS[s2]["open"], SLOT_LIMITS[s2]["closed"])

            na1 = max(low1, min(high1, a1 + self.velocity["pair"] * dt))
            na2 = max(low2, min(high2, a2 + self.velocity["pair"] * dt))

            pp.angle1_var.set(round(na1, 1))
            pp.angle2_var.set(round(na2, 1))

            lt = self.last_send_time["pair"]
            if (now - lt) >= JOG_BLE_MIN_INTERVAL:
                self.move_pair(jog=True)
                self.last_send_time["pair"] = now

        if self.gp_was_active["pair"] and not gp_active and abs(self.velocity["pair"]) < 0.5:
            self.move_pair(jog=False)
        self.gp_was_active["pair"] = gp_active

        self.after(CONTROL_LOOP_MS, self._control_loop)

    def save_config(self):
        path = filedialog.asksaveasfilename(
            title="Save Config",
            defaultextension=".json",
            filetypes=[("JSON files", "*.json")]
        )
        if not path:
            return

        with open(path, "w", encoding="utf-8") as f:
            json.dump({
                "motors": [p.to_config() for p in self.panels],
                "pair": self.pair_panel.to_config()
            }, f, indent=2)

        self.log(f"Saved config → {path}")

    def load_config(self):
        path = filedialog.askopenfilename(
            title="Load Config",
            filetypes=[("JSON files", "*.json")]
        )
        if not path:
            return

        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        for item in cfg.get("motors", []):
            p = next((x for x in self.panels if x.slot == item.get("slot")), None)
            if p:
                p.load_config(item)

        if "pair" in cfg:
            self.pair_panel.load_config(cfg["pair"])

        self.log(f"Loaded config ← {path}")


if __name__ == "__main__":
    app = App()
    app.mainloop()

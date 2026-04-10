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

UNT_GREEN = "#00853E"
UNT_GREEN_DARK = "#00612D"
UNT_GREEN_LITE = "#E8F5EE"
BG_MAIN = "#F2F2F2"
BG_HEADER = "#171717"
BG_CARD = "#FFFFFF"
TEXT_LABEL = "#333333"
TEXT_SUBTLE = "#777777"
BORDER = "#D0D0D0"

# -----------------------------
# Smoother control tuning
# -----------------------------
JOG_INTERVAL_MS = 60
JOG_ANGLE_THRESHOLD = 1.0
JOG_BLE_MIN_INTERVAL = 0.08
GAMEPAD_POLL_MS = 50

DEFAULT_BUTTON_SPEED_DPS = 25.0
DEFAULT_AXIS_MAX_SPEED_DPS = 50.0
DEFAULT_ACCEL_DPS2 = 180.0

MAX_GAMEPAD_BUTTON_INDEX = 15


class BleBridge:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()

        self.client = None
        self.msg_queue = queue.Queue()
        self.status_queue = queue.Queue()
        self.rx_buffer = ""

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    async def _scan(self):
        devices = await BleakScanner.discover(timeout=4.0)
        return [(d.name or "Unknown", d.address) for d in devices]

    def scan(self):
        fut = asyncio.run_coroutine_threadsafe(self._scan(), self.loop)
        return fut.result(timeout=10)

    async def _connect(self, address):
        if self.client and self.client.is_connected:
            await self.client.disconnect()

        self.client = BleakClient(address)
        await self.client.connect()
        await self.client.start_notify(TX_CHAR_UUID, self._notification_handler)
        self.status_queue.put(("connected", address))
        return True

    def connect(self, address):
        fut = asyncio.run_coroutine_threadsafe(self._connect(address), self.loop)
        return fut.result(timeout=12)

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
        fut = asyncio.run_coroutine_threadsafe(self._disconnect(), self.loop)
        return fut.result(timeout=8)

    async def _send_line(self, line):
        if not self.client or not self.client.is_connected:
            raise RuntimeError("BLE not connected")
        payload = (line.strip() + "\n").encode("utf-8")
        await self.client.write_gatt_char(RX_CHAR_UUID, payload, response=False)

    def send_line(self, line):
        fut = asyncio.run_coroutine_threadsafe(self._send_line(line), self.loop)
        return fut.result(timeout=5)

    def _notification_handler(self, sender, data: bytearray):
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
    def __init__(self, master, title, variable, start_learn_callback):
        super().__init__(master, bg=BG_CARD)
        self.variable = variable
        self.start_learn_callback = start_learn_callback

        tk.Label(
            self,
            text=title,
            bg=BG_CARD,
            fg=TEXT_LABEL,
            font=("Segoe UI", 8)
        ).pack(side="left", padx=(0, 6))

        self.value_label = tk.Label(
            self,
            textvariable=self.variable,
            width=8,
            bg="white",
            fg=TEXT_LABEL,
            relief="solid",
            bd=1,
            font=("Segoe UI", 8)
        )
        self.value_label.pack(side="left", padx=(0, 6))

        tk.Button(
            self,
            text="Learn",
            command=self._on_learn,
            bg=UNT_GREEN,
            fg="white",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            activebackground=UNT_GREEN_DARK,
            activeforeground="white",
            cursor="hand2",
            padx=8,
            pady=2
        ).pack(side="left", padx=(0, 4))

        tk.Button(
            self,
            text="Clear",
            command=lambda: self.variable.set("None"),
            bg="#E3E3E3",
            fg=TEXT_LABEL,
            relief="flat",
            font=("Segoe UI", 8),
            activebackground="#CFCFCF",
            activeforeground=TEXT_LABEL,
            cursor="hand2",
            padx=8,
            pady=2
        ).pack(side="left")

    def _on_learn(self):
        self.start_learn_callback(self.variable)


class MotorPanel(tk.Frame):
    def __init__(self, master, slot_number, start_learn_callback):
        super().__init__(
            master,
            bg=BG_CARD,
            bd=0,
            highlightbackground=BORDER,
            highlightthickness=1
        )

        self.slot = slot_number
        self.start_learn_callback = start_learn_callback

        self.servo_id_var = tk.IntVar(value=slot_number)
        self.angle_var = tk.DoubleVar(value=120.0)
        self.move_ms_var = tk.IntVar(value=300)
        self.jog_rate_var = tk.DoubleVar(value=40.0)
        self.key_up_var = tk.StringVar(value="")
        self.key_down_var = tk.StringVar(value="")
        self.axis_map_var = tk.StringVar(value="None")
        self.button_up_var = tk.StringVar(value="None")
        self.button_down_var = tk.StringVar(value="None")
        self.deadband_var = tk.DoubleVar(value=0.15)
        self.axis_speed_var = tk.DoubleVar(value=DEFAULT_AXIS_MAX_SPEED_DPS)
        self.button_speed_var = tk.DoubleVar(value=DEFAULT_BUTTON_SPEED_DPS)

        self._build()

    def _label(self, parent, text, **kw):
        return tk.Label(
            parent,
            text=text,
            bg=BG_CARD,
            fg=TEXT_LABEL,
            font=("Segoe UI", 8),
            **kw
        )

    def _entry(self, parent, var, width=8):
        return tk.Entry(
            parent,
            textvariable=var,
            width=width,
            relief="solid",
            bd=1,
            bg="white",
            highlightbackground=BORDER,
            highlightthickness=1,
            font=("Segoe UI", 8),
            fg=TEXT_LABEL
        )

    def _green_btn(self, parent, text, cmd, width=8):
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=UNT_GREEN,
            fg="white",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            activebackground=UNT_GREEN_DARK,
            activeforeground="white",
            cursor="hand2",
            width=width,
            pady=2
        )

    def _build(self):
        title_bar = tk.Frame(self, bg=UNT_GREEN, height=24)
        title_bar.pack(fill="x")
        title_bar.pack_propagate(False)

        tk.Label(
            title_bar,
            text=f"  Motor Slot {self.slot}",
            bg=UNT_GREEN,
            fg="white",
            font=("Segoe UI", 9, "bold")
        ).pack(side="left", pady=3)

        body = tk.Frame(self, bg=BG_CARD, padx=10, pady=8)
        body.pack(fill="x")

        self._label(body, "Servo ID").grid(row=0, column=0, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.servo_id_var).grid(row=0, column=1, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Angle (°)").grid(row=0, column=2, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.angle_var).grid(row=0, column=3, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Move ms").grid(row=0, column=4, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.move_ms_var).grid(row=0, column=5, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Jog rate").grid(row=0, column=6, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.jog_rate_var).grid(row=0, column=7, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Key +").grid(row=1, column=0, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.key_up_var).grid(row=1, column=1, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Key −").grid(row=1, column=2, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.key_down_var).grid(row=1, column=3, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Deadband").grid(row=1, column=4, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.deadband_var).grid(row=1, column=5, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Gamepad axis").grid(row=1, column=6, sticky="w", padx=(0, 4), pady=2)
        ttk.Combobox(
            body,
            textvariable=self.axis_map_var,
            width=8,
            state="readonly",
            values=["None", "0", "1", "2", "3", "4", "5"]
        ).grid(row=1, column=7, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Axis speed").grid(row=2, column=0, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.axis_speed_var).grid(row=2, column=1, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Btn speed").grid(row=2, column=2, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.button_speed_var).grid(row=2, column=3, sticky="w", padx=(0, 12), pady=2)

        button_frame = tk.Frame(body, bg=BG_CARD)
        button_frame.grid(row=2, column=4, columnspan=4, sticky="w", padx=(0, 12), pady=2)

        LearnButtonRow(button_frame, "Btn +", self.button_up_var, self.start_learn_callback).pack(side="left", padx=(0, 12))
        LearnButtonRow(button_frame, "Btn −", self.button_down_var, self.start_learn_callback).pack(side="left", padx=(0, 12))

        self._label(body, "Angle").grid(row=3, column=0, sticky="w", padx=(0, 4), pady=(6, 2))

        self.angle_scale = tk.Scale(
            body,
            from_=0,
            to=240,
            variable=self.angle_var,
            orient="horizontal",
            length=300,
            bg=BG_CARD,
            troughcolor=UNT_GREEN_LITE,
            sliderrelief="flat",
            highlightthickness=0,
            activebackground=UNT_GREEN,
            fg=TEXT_LABEL,
            font=("Segoe UI", 7)
        )
        self.angle_scale.grid(row=3, column=1, columnspan=4, sticky="w", pady=(6, 2))

        self._green_btn(body, "Move", self.on_move, width=8).grid(row=3, column=6, sticky="w", padx=4, pady=(6, 2))
        self._green_btn(body, "Center", self.on_center, width=8).grid(row=3, column=7, sticky="w", padx=4, pady=(6, 2))

    def set_move_callback(self, cb):
        self._move_cb = cb

    def on_move(self):
        if hasattr(self, "_move_cb"):
            self._move_cb(self.slot)

    def on_center(self):
        self.angle_var.set(120.0)
        if hasattr(self, "_move_cb"):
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
            "button_speed": self.button_speed_var.get(),
        }

    def load_config(self, cfg):
        self.servo_id_var.set(cfg.get("servo_id", self.slot))
        self.angle_var.set(cfg.get("angle", 120.0))
        self.move_ms_var.set(cfg.get("move_ms", 300))
        self.jog_rate_var.set(cfg.get("jog_rate", 40.0))
        self.key_up_var.set(cfg.get("key_up", ""))
        self.key_down_var.set(cfg.get("key_down", ""))
        self.axis_map_var.set(cfg.get("axis_map", "None"))
        self.button_up_var.set(cfg.get("button_up", "None"))
        self.button_down_var.set(cfg.get("button_down", "None"))
        self.deadband_var.set(cfg.get("deadband", 0.15))
        self.axis_speed_var.set(cfg.get("axis_speed", DEFAULT_AXIS_MAX_SPEED_DPS))
        self.button_speed_var.set(cfg.get("button_speed", DEFAULT_BUTTON_SPEED_DPS))


class PairPanel(tk.Frame):
    def __init__(self, master, start_learn_callback):
        super().__init__(
            master,
            bg=BG_CARD,
            bd=0,
            highlightbackground=BORDER,
            highlightthickness=1
        )

        self.start_learn_callback = start_learn_callback

        self.slot1_var = tk.IntVar(value=1)
        self.angle1_var = tk.DoubleVar(value=120.0)
        self.slot2_var = tk.IntVar(value=2)
        self.angle2_var = tk.DoubleVar(value=120.0)
        self.move_ms_var = tk.IntVar(value=300)
        self.jog_rate_var = tk.DoubleVar(value=40.0)
        self.key_up_var = tk.StringVar(value="")
        self.key_down_var = tk.StringVar(value="")
        self.axis_map_var = tk.StringVar(value="None")
        self.button_up_var = tk.StringVar(value="None")
        self.button_down_var = tk.StringVar(value="None")
        self.deadband_var = tk.DoubleVar(value=0.15)
        self.axis_speed_var = tk.DoubleVar(value=DEFAULT_AXIS_MAX_SPEED_DPS)
        self.button_speed_var = tk.DoubleVar(value=DEFAULT_BUTTON_SPEED_DPS)

        self._build()

    def _label(self, parent, text, **kw):
        return tk.Label(
            parent,
            text=text,
            bg=BG_CARD,
            fg=TEXT_LABEL,
            font=("Segoe UI", 8),
            **kw
        )

    def _entry(self, parent, var, width=8):
        return tk.Entry(
            parent,
            textvariable=var,
            width=width,
            relief="solid",
            bd=1,
            bg="white",
            highlightbackground=BORDER,
            highlightthickness=1,
            font=("Segoe UI", 8),
            fg=TEXT_LABEL
        )

    def _green_btn(self, parent, text, cmd, width=8):
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=UNT_GREEN,
            fg="white",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            activebackground=UNT_GREEN_DARK,
            activeforeground="white",
            cursor="hand2",
            width=width,
            pady=2
        )

    def _build(self):
        title_bar = tk.Frame(self, bg=UNT_GREEN, height=24)
        title_bar.pack(fill="x")
        title_bar.pack_propagate(False)

        tk.Label(
            title_bar,
            text="  Move Two Servos Together",
            bg=UNT_GREEN,
            fg="white",
            font=("Segoe UI", 9, "bold")
        ).pack(side="left", pady=3)

        body = tk.Frame(self, bg=BG_CARD, padx=10, pady=8)
        body.pack(fill="x")

        self._label(body, "Slot 1").grid(row=0, column=0, sticky="w", padx=(0, 4), pady=2)
        ttk.Combobox(body, textvariable=self.slot1_var, width=6, state="readonly", values=[1, 2, 3]).grid(
            row=0, column=1, sticky="w", padx=(0, 12), pady=2
        )

        self._label(body, "Angle 1").grid(row=0, column=2, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.angle1_var).grid(row=0, column=3, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Slot 2").grid(row=0, column=4, sticky="w", padx=(0, 4), pady=2)
        ttk.Combobox(body, textvariable=self.slot2_var, width=6, state="readonly", values=[1, 2, 3]).grid(
            row=0, column=5, sticky="w", padx=(0, 12), pady=2
        )

        self._label(body, "Angle 2").grid(row=0, column=6, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.angle2_var).grid(row=0, column=7, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Move ms").grid(row=1, column=0, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.move_ms_var).grid(row=1, column=1, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Jog rate").grid(row=1, column=2, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.jog_rate_var).grid(row=1, column=3, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Key +").grid(row=1, column=4, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.key_up_var).grid(row=1, column=5, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Key −").grid(row=1, column=6, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.key_down_var).grid(row=1, column=7, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Deadband").grid(row=2, column=0, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.deadband_var).grid(row=2, column=1, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Gamepad axis").grid(row=2, column=2, sticky="w", padx=(0, 4), pady=2)
        ttk.Combobox(
            body,
            textvariable=self.axis_map_var,
            width=8,
            state="readonly",
            values=["None", "0", "1", "2", "3", "4", "5"]
        ).grid(row=2, column=3, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Axis speed").grid(row=2, column=4, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.axis_speed_var).grid(row=2, column=5, sticky="w", padx=(0, 12), pady=2)

        self._label(body, "Btn speed").grid(row=2, column=6, sticky="w", padx=(0, 4), pady=2)
        self._entry(body, self.button_speed_var).grid(row=2, column=7, sticky="w", padx=(0, 12), pady=2)

        learn_frame = tk.Frame(body, bg=BG_CARD)
        learn_frame.grid(row=3, column=0, columnspan=8, sticky="w", pady=2)

        LearnButtonRow(learn_frame, "Pair Btn +", self.button_up_var, self.start_learn_callback).pack(side="left", padx=(0, 12))
        LearnButtonRow(learn_frame, "Pair Btn −", self.button_down_var, self.start_learn_callback).pack(side="left", padx=(0, 12))

        self._label(body, "Angle 1").grid(row=4, column=0, sticky="w", padx=(0, 4), pady=(6, 2))
        self.scale1 = tk.Scale(
            body,
            from_=0,
            to=240,
            variable=self.angle1_var,
            orient="horizontal",
            length=250,
            bg=BG_CARD,
            troughcolor=UNT_GREEN_LITE,
            sliderrelief="flat",
            highlightthickness=0,
            activebackground=UNT_GREEN,
            fg=TEXT_LABEL,
            font=("Segoe UI", 7)
        )
        self.scale1.grid(row=4, column=1, columnspan=3, sticky="w", pady=(6, 2))

        self._label(body, "Angle 2").grid(row=4, column=4, sticky="w", padx=(0, 4), pady=(6, 2))
        self.scale2 = tk.Scale(
            body,
            from_=0,
            to=240,
            variable=self.angle2_var,
            orient="horizontal",
            length=250,
            bg=BG_CARD,
            troughcolor=UNT_GREEN_LITE,
            sliderrelief="flat",
            highlightthickness=0,
            activebackground=UNT_GREEN,
            fg=TEXT_LABEL,
            font=("Segoe UI", 7)
        )
        self.scale2.grid(row=4, column=5, columnspan=3, sticky="w", pady=(6, 2))

        self._green_btn(body, "Move Pair", self.on_move_pair, width=10).grid(row=5, column=6, sticky="w", padx=4, pady=(6, 2))
        self._green_btn(body, "Center Pair", self.on_center_pair, width=10).grid(row=5, column=7, sticky="w", padx=4, pady=(6, 2))

    def set_move_pair_callback(self, cb):
        self._move_pair_cb = cb

    def on_move_pair(self):
        if hasattr(self, "_move_pair_cb"):
            self._move_pair_cb()

    def on_center_pair(self):
        self.angle1_var.set(120.0)
        self.angle2_var.set(120.0)
        if hasattr(self, "_move_pair_cb"):
            self._move_pair_cb()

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
            "button_speed": self.button_speed_var.get(),
        }

    def load_config(self, cfg):
        self.slot1_var.set(cfg.get("slot1", 1))
        self.angle1_var.set(cfg.get("angle1", 120.0))
        self.slot2_var.set(cfg.get("slot2", 2))
        self.angle2_var.set(cfg.get("angle2", 120.0))
        self.move_ms_var.set(cfg.get("move_ms", 300))
        self.jog_rate_var.set(cfg.get("jog_rate", 40.0))
        self.key_up_var.set(cfg.get("key_up", ""))
        self.key_down_var.set(cfg.get("key_down", ""))
        self.axis_map_var.set(cfg.get("axis_map", "None"))
        self.button_up_var.set(cfg.get("button_up", "None"))
        self.button_down_var.set(cfg.get("button_down", "None"))
        self.deadband_var.set(cfg.get("deadband", 0.15))
        self.axis_speed_var.set(cfg.get("axis_speed", DEFAULT_AXIS_MAX_SPEED_DPS))
        self.button_speed_var.set(cfg.get("button_speed", DEFAULT_BUTTON_SPEED_DPS))


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("ESP32 Hiwonder BLE Servo Control — UNT")
        self.geometry("1460x930")
        self.minsize(1220, 780)
        self.configure(bg=BG_MAIN)

        self.bridge = BleBridge()
        self.device_var = tk.StringVar(value="")
        self.connection_var = tk.StringVar(value="Disconnected")
        self.gamepad_var = tk.StringVar(value="Not initialized")
        self.auto_status_var = tk.BooleanVar(value=True)
        self.learn_status_var = tk.StringVar(value="Learn mode idle")

        self.key_states = {}
        self.last_jog_time = time.time()
        self.last_gamepad_poll_time = time.time()

        self.last_sent_angles = {}
        self.last_jog_send_time = {}
        self.last_pair_sent = None
        self.last_pair_jog_send_time = 0.0

        self._jogging_active = False
        self.slot_gamepad_active = {1: False, 2: False, 3: False}
        self.pair_gamepad_active = False

        self.learning_target_var = None
        self.learning_wait_release = False
        self.prev_button_states = []

        # Velocity smoothing state
        self.slot_velocity = {1: 0.0, 2: 0.0, 3: 0.0}
        self.pair_velocity = 0.0

        self._apply_style()
        self._build_gui()
        self._init_gamepad()

        self.bind_all("<KeyPress>", self.on_key_press)
        self.bind_all("<KeyRelease>", self.on_key_release)

        self.after(100, self.process_bridge_messages)
        self.after(GAMEPAD_POLL_MS, self.poll_gamepad)
        self.after(JOG_INTERVAL_MS, self.jog_loop)

    def _apply_style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure("TCombobox", fieldbackground="white", background="white", relief="solid", borderwidth=1)
        s.configure("TNotebook", background=BG_MAIN)
        s.configure("TNotebook.Tab", background=BG_MAIN, foreground=TEXT_SUBTLE, font=("Segoe UI", 9), padding=[12, 5])
        s.map("TNotebook.Tab", background=[("selected", BG_CARD)], foreground=[("selected", UNT_GREEN)])

    def _make_logo_image(self, path, size=(110, 34)):
        if not PIL_AVAILABLE or not os.path.exists(path):
            return None
        try:
            img = Image.open(path).convert("RGBA")
            img = img.resize(size, Image.LANCZOS)

            cleaned = []
            for r, g, b, a in img.getdata():
                if r > 235 and g > 235 and b > 235:
                    cleaned.append((255, 255, 255, 0))
                else:
                    cleaned.append((r, g, b, a))
            img.putdata(cleaned)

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

        left = tk.Frame(header, bg=BG_HEADER)
        left.pack(side="left", fill="y", padx=10)

        logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "UNTLogo.png")
        self._logo_img = self._make_logo_image(logo_path)

        if self._logo_img is not None:
            tk.Label(left, image=self._logo_img, bg=BG_HEADER).pack(side="left", pady=6)
        else:
            tk.Label(left, text="UNT", bg=BG_HEADER, fg=UNT_GREEN, font=("Segoe UI", 18, "bold")).pack(side="left", pady=6)

        tk.Label(
            left,
            text="  ESP32 Hiwonder Servo Control",
            bg=BG_HEADER,
            fg="white",
            font=("Segoe UI", 11, "bold")
        ).pack(side="left", pady=8)

        right = tk.Frame(header, bg=BG_HEADER)
        right.pack(side="right", fill="y", padx=10)

        tk.Button(
            right,
            text="Home All",
            command=self.home_all,
            bg=UNT_GREEN,
            fg="white",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            activebackground=UNT_GREEN_DARK,
            activeforeground="white",
            cursor="hand2",
            padx=12,
            pady=4
        ).pack(side="right", padx=(6, 0), pady=8)

        tk.Button(
            right,
            text="Stop",
            command=lambda: self.send_line("STOP"),
            bg="#666666",
            fg="white",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            activebackground="#333333",
            activeforeground="white",
            cursor="hand2",
            padx=12,
            pady=4
        ).pack(side="right", padx=(6, 0), pady=8)

        tk.Frame(self, bg=UNT_GREEN, height=2).pack(fill="x")

    def _build_toolbar(self):
        bar = tk.Frame(self, bg=BG_MAIN, pady=4)
        bar.pack(fill="x", padx=10)

        def small_btn(text, cmd, accent=False):
            bg = UNT_GREEN if accent else "#E3E3E3"
            fg = "white" if accent else TEXT_LABEL
            abg = UNT_GREEN_DARK if accent else "#CFCFCF"
            b = tk.Button(
                bar,
                text=text,
                command=cmd,
                bg=bg,
                fg=fg,
                relief="flat",
                font=("Segoe UI", 8),
                activebackground=abg,
                activeforeground=fg,
                cursor="hand2",
                padx=8,
                pady=3
            )
            b.pack(side="left", padx=3)
            return b

        small_btn("Scan BLE", self.scan_ble, accent=True)

        self.device_combo = ttk.Combobox(
            bar,
            textvariable=self.device_var,
            width=34,
            state="readonly",
            font=("Segoe UI", 8)
        )
        self.device_combo.pack(side="left", padx=6)

        small_btn("Connect", self.connect_ble, accent=True)
        small_btn("Disconnect", self.disconnect_ble)
        small_btn("Ping", lambda: self.send_line("PING"))
        small_btn("Status", lambda: self.send_line("STATUS"))

        self.conn_badge = tk.Label(
            bar,
            textvariable=self.connection_var,
            bg="#CC3333",
            fg="white",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=3
        )
        self.conn_badge.pack(side="left", padx=8)

    def _build_tabs(self):
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=(2, 0))

        ctrl_tab = tk.Frame(nb, bg=BG_MAIN)
        nb.add(ctrl_tab, text=" Motor Control ")
        self._build_motor_tab(ctrl_tab)

        sys_tab = tk.Frame(nb, bg=BG_MAIN)
        nb.add(sys_tab, text=" System / Settings ")
        self._build_system_tab(sys_tab)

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
            p = MotorPanel(outer, slot, self.start_button_learning)
            p.pack(fill="x", pady=4)
            p.set_move_callback(self.move_slot)
            self.panels.append(p)

    def _make_card(self, parent, title):
        wrapper = tk.Frame(parent, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
        title_bar = tk.Frame(wrapper, bg=UNT_GREEN_LITE, height=26)
        title_bar.pack(fill="x")
        title_bar.pack_propagate(False)
        tk.Label(
            title_bar,
            text=f"  {title}",
            bg=UNT_GREEN_LITE,
            fg=UNT_GREEN_DARK,
            font=("Segoe UI", 8, "bold")
        ).pack(side="left", pady=4)
        return wrapper

    def _sys_btn(self, parent, text, cmd):
        tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=UNT_GREEN,
            fg="white",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            activebackground=UNT_GREEN_DARK,
            activeforeground="white",
            cursor="hand2",
            padx=10,
            pady=4
        ).pack(anchor="w", padx=12, pady=4)

    def _build_system_tab(self, parent):
        outer = tk.Frame(parent, bg=BG_MAIN, padx=18, pady=14)
        outer.pack(fill="both", expand=True)

        card = self._make_card(outer, "BLE Controls")
        card.pack(fill="x", pady=(0, 10))

        tk.Checkbutton(
            card,
            text="Auto request STATUS after move",
            variable=self.auto_status_var,
            bg=BG_CARD,
            fg=TEXT_LABEL,
            activebackground=BG_CARD,
            selectcolor=BG_CARD,
            font=("Segoe UI", 8)
        ).pack(anchor="w", padx=12, pady=6)

        self._sys_btn(card, "Push Servo IDs to ESP32", self.push_ids)
        self._sys_btn(card, "Send PING", lambda: self.send_line("PING"))
        self._sys_btn(card, "Send STATUS", lambda: self.send_line("STATUS"))

        cfg_card = self._make_card(outer, "Configuration")
        cfg_card.pack(fill="x", pady=(0, 10))
        self._sys_btn(cfg_card, "Save Config", self.save_config)
        self._sys_btn(cfg_card, "Load Config", self.load_config)

        gp_card = self._make_card(outer, "Gamepad / BT Controller")
        gp_card.pack(fill="x", pady=(0, 10))
        tk.Label(
            gp_card,
            textvariable=self.gamepad_var,
            bg=BG_CARD,
            fg=TEXT_LABEL,
            font=("Segoe UI", 8),
            wraplength=760,
            justify="left"
        ).pack(anchor="w", padx=12, pady=(8, 2))

        tk.Label(
            gp_card,
            textvariable=self.learn_status_var,
            bg=BG_CARD,
            fg=UNT_GREEN_DARK,
            font=("Segoe UI", 8, "bold"),
            wraplength=760,
            justify="left"
        ).pack(anchor="w", padx=12, pady=(0, 8))

        tips_card = self._make_card(outer, "Control Tips")
        tips_card.pack(fill="x")
        tips = (
            "Click Learn next to Btn + or Btn −, then press the controller button you want.\n"
            "Use Move ms around 250–400 for softer movement.\n"
            "Use Btn speed around 20–30 and Axis speed around 40–60 for smoother motion."
        )
        tk.Label(
            tips_card,
            text=tips,
            bg=BG_CARD,
            fg=TEXT_SUBTLE,
            font=("Segoe UI", 8),
            justify="left"
        ).pack(anchor="w", padx=12, pady=8)

    def _build_log_tab(self, parent):
        frame = tk.Frame(parent, bg=BG_MAIN, padx=10, pady=10)
        frame.pack(fill="both", expand=True)

        toolbar = tk.Frame(frame, bg=BG_MAIN)
        toolbar.pack(fill="x", pady=(0, 6))

        tk.Button(
            toolbar,
            text="Clear Log",
            command=lambda: self.log_text.delete("1.0", "end"),
            bg="#E0E0E0",
            fg=TEXT_LABEL,
            relief="flat",
            font=("Segoe UI", 8),
            padx=10,
            pady=4
        ).pack(side="left")

        self.log_text = tk.Text(
            frame,
            wrap="word",
            bg="#1A1A1A",
            fg="#C8FAD6",
            font=("Consolas", 8),
            relief="flat",
            insertbackground="white",
            selectbackground=UNT_GREEN
        )
        sb = ttk.Scrollbar(frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(fill="both", expand=True)

    def _build_statusbar(self):
        bar = tk.Frame(self, bg="#DDDDDD", height=20)
        bar.pack(fill="x", side="bottom")
        bar.pack_propagate(False)

        tk.Frame(bar, bg=UNT_GREEN, width=4).pack(side="left", fill="y")
        self.status_label = tk.Label(
            bar,
            text="System ready",
            bg="#DDDDDD",
            fg=TEXT_SUBTLE,
            font=("Segoe UI", 8)
        )
        self.status_label.pack(side="left", padx=8)

    def log(self, text):
        ts = time.strftime("%H:%M:%S")
        self.log_text.insert("end", f"[{ts}] {text}\n")
        self.log_text.see("end")
        self.status_label.configure(text=f"[{ts}]  {text[:120]}")

    def start_button_learning(self, target_var):
        if not hasattr(self, "joystick"):
            self.learn_status_var.set("No gamepad detected. Connect a controller first.")
            return

        self.learning_target_var = target_var
        self.learning_wait_release = True
        self.prev_button_states = [bool(self.joystick.get_button(i)) for i in range(self.joystick.get_numbuttons())]
        self.learn_status_var.set("Learning button... release all buttons, then press the one you want.")

    def _process_button_learning(self):
        if self.learning_target_var is None or not hasattr(self, "joystick"):
            return

        button_count = self.joystick.get_numbuttons()
        current_states = [bool(self.joystick.get_button(i)) for i in range(button_count)]

        if self.learning_wait_release:
            if any(current_states):
                self.prev_button_states = current_states
                return

            self.learning_wait_release = False
            self.prev_button_states = current_states
            self.learn_status_var.set("Now press the button you want to assign.")
            return

        for i, (prev_state, current_state) in enumerate(zip(self.prev_button_states, current_states)):
            if not prev_state and current_state:
                self.learning_target_var.set(str(i))
                self.learn_status_var.set(f"Assigned controller button {i}.")
                self.log(f"Learned controller button {i}")
                self.learning_target_var = None
                self.learning_wait_release = False
                self.prev_button_states = current_states
                return

        self.prev_button_states = current_states

    def scan_ble(self):
        try:
            devices = self.bridge.scan()
            if not devices:
                messagebox.showinfo("Scan", "No BLE devices found.")
                return

            values = [f"{name} | {addr}" for name, addr in devices]
            self.device_combo["values"] = values
            preferred = next((v for v in values if v.startswith("ESP32_Servo_BLE")), values[0])
            self.device_var.set(preferred)
            self.log(f"Found {len(values)} BLE device(s)")
        except Exception as e:
            messagebox.showerror("BLE Scan Error", str(e))

    def connect_ble(self):
        selected = self.device_var.get().strip()
        if not selected or "|" not in selected:
            messagebox.showwarning("Connect", "Select a BLE device first.")
            return

        address = selected.split("|", 1)[1].strip()
        try:
            self.bridge.connect(address)
            self._set_connected(True)
            self.log(f"Connected to {selected}")
            self.send_line("STATUS")
        except Exception as e:
            messagebox.showerror("BLE Connect Error", str(e))

    def disconnect_ble(self):
        try:
            self.bridge.disconnect()
            self._set_connected(False)
            self.log("Disconnected")
        except Exception as e:
            messagebox.showerror("BLE Disconnect Error", str(e))

    def _set_connected(self, connected):
        if connected:
            self.connection_var.set("Connected")
            self.conn_badge.configure(bg=UNT_GREEN)
        else:
            self.connection_var.set("Disconnected")
            self.conn_badge.configure(bg="#CC3333")

    def send_line(self, line):
        try:
            if not self.bridge.is_connected():
                self.log("Not connected")
                return
            self.bridge.send_line(line)
            self.log(f"> {line}")
        except Exception as e:
            self.log(f"Send error: {e}")

    def _send_jog(self, line):
        try:
            if not self.bridge.is_connected():
                return
            self.bridge.send_line(line)
        except Exception:
            pass

    def process_bridge_messages(self):
        try:
            while True:
                line = self.bridge.msg_queue.get_nowait()
                self.handle_message(line)
        except queue.Empty:
            pass

        try:
            while True:
                status, payload = self.bridge.status_queue.get_nowait()
                self._set_connected(status == "connected")
        except queue.Empty:
            pass

        self.after(100, self.process_bridge_messages)

    def handle_message(self, line):
        self.log(line)
        if line.startswith("READY"):
            self._set_connected(True)

    def home_all(self):
        for p in self.panels:
            p.angle_var.set(120.0)

        self.pair_panel.angle1_var.set(120.0)
        self.pair_panel.angle2_var.set(120.0)

        self.send_line("HOME")

        for slot in (1, 2, 3):
            self.last_sent_angles[slot] = 120.0
            self.slot_velocity[slot] = 0.0

        self.pair_velocity = 0.0

        if self.auto_status_var.get():
            self.send_line("STATUS")

    def move_slot(self, slot, jog=False):
        panel = next((p for p in self.panels if p.slot == slot), None)
        if not panel:
            return

        try:
            angle = float(panel.angle_var.get())
        except (tk.TclError, ValueError):
            angle = 120.0
            panel.angle_var.set(angle)

        try:
            move_ms = int(panel.move_ms_var.get())
        except (tk.TclError, ValueError):
            move_ms = 300
            panel.move_ms_var.set(move_ms)

        if jog:
            self._send_jog(f"JOG {slot} {angle:.1f} {move_ms}")
            self.last_sent_angles[slot] = angle
        else:
            try:
                servo_id = int(panel.servo_id_var.get())
            except (tk.TclError, ValueError):
                servo_id = slot
                panel.servo_id_var.set(servo_id)

            self.send_line(f"ID {slot} {servo_id}")
            self.send_line(f"SPEED {slot} {move_ms}")
            self.send_line(f"SET {slot} {angle:.1f} {move_ms}")
            self.last_sent_angles[slot] = angle

            if self.auto_status_var.get():
                self.send_line("STATUS")

    def move_pair(self, jog=False):
        try:
            slot1 = int(self.pair_panel.slot1_var.get())
            slot2 = int(self.pair_panel.slot2_var.get())
            angle1 = float(self.pair_panel.angle1_var.get())
            angle2 = float(self.pair_panel.angle2_var.get())
            move_ms = int(self.pair_panel.move_ms_var.get())
        except (tk.TclError, ValueError):
            self.log("Invalid pair move values")
            return

        if slot1 == slot2:
            if not jog:
                self.log("Pair move error: choose two different slots")
            return

        if move_ms <= 0:
            if not jog:
                self.log("Pair move error: move ms must be > 0")
            return

        p1 = next((p for p in self.panels if p.slot == slot1), None)
        p2 = next((p for p in self.panels if p.slot == slot2), None)
        if not p1 or not p2:
            if not jog:
                self.log("Pair move error: invalid slot selection")
            return

        if jog:
            self._send_jog(f"JOG2 {slot1} {angle1:.1f} {slot2} {angle2:.1f} {move_ms}")
            self.last_sent_angles[slot1] = angle1
            self.last_sent_angles[slot2] = angle2
            self.last_pair_sent = (slot1, angle1, slot2, angle2)
        else:
            try:
                servo_id_1 = int(p1.servo_id_var.get())
            except (tk.TclError, ValueError):
                servo_id_1 = slot1
                p1.servo_id_var.set(servo_id_1)

            try:
                servo_id_2 = int(p2.servo_id_var.get())
            except (tk.TclError, ValueError):
                servo_id_2 = slot2
                p2.servo_id_var.set(servo_id_2)

            self.send_line(f"ID {slot1} {servo_id_1}")
            self.send_line(f"ID {slot2} {servo_id_2}")
            self.send_line(f"SET2 {slot1} {angle1:.1f} {slot2} {angle2:.1f} {move_ms}")

            p1.angle_var.set(angle1)
            p2.angle_var.set(angle2)
            p1.move_ms_var.set(move_ms)
            p2.move_ms_var.set(move_ms)

            self.last_sent_angles[slot1] = angle1
            self.last_sent_angles[slot2] = angle2
            self.last_pair_sent = (slot1, angle1, slot2, angle2)

            if self.auto_status_var.get():
                self.send_line("STATUS")

    def push_ids(self):
        for p in self.panels:
            try:
                servo_id = int(p.servo_id_var.get())
            except (tk.TclError, ValueError):
                servo_id = p.slot
                p.servo_id_var.set(servo_id)

            try:
                move_ms = int(p.move_ms_var.get())
            except (tk.TclError, ValueError):
                move_ms = 300
                p.move_ms_var.set(move_ms)

            self.send_line(f"ID {p.slot} {servo_id}")
            self.send_line(f"SPEED {p.slot} {move_ms}")

        self.send_line("STATUS")

    def on_key_press(self, event):
        self.key_states[(event.keysym or "").lower()] = True

    def on_key_release(self, event):
        key = (event.keysym or "").lower()
        was_held = self.key_states.get(key, False)
        self.key_states[key] = False

        if not was_held:
            return

        for p in self.panels:
            up = p.key_up_var.get().strip().lower()
            down = p.key_down_var.get().strip().lower()
            if key in (up, down):
                self.move_slot(p.slot, jog=False)
                return

        pp = self.pair_panel
        up = pp.key_up_var.get().strip().lower()
        down = pp.key_down_var.get().strip().lower()
        if key in (up, down):
            self.move_pair(jog=False)

    def jog_loop(self):
        now = time.time()
        dt = now - self.last_jog_time
        self.last_jog_time = now

        any_jogging = False

        for p in self.panels:
            up = p.key_up_var.get().strip().lower()
            down = p.key_down_var.get().strip().lower()

            try:
                jog_rate = float(p.jog_rate_var.get())
            except (tk.TclError, ValueError):
                jog_rate = 40.0
                p.jog_rate_var.set(jog_rate)

            try:
                current_angle = float(p.angle_var.get())
            except (tk.TclError, ValueError):
                current_angle = 120.0
                p.angle_var.set(current_angle)

            direction = 0
            if up and self.key_states.get(up, False):
                direction += 1
            if down and self.key_states.get(down, False):
                direction -= 1

            if direction == 0:
                continue

            any_jogging = True
            new_angle = max(0.0, min(240.0, current_angle + direction * jog_rate * dt))
            p.angle_var.set(round(new_angle, 1))

            last_sent = self.last_sent_angles.get(p.slot)
            last_time = self.last_jog_send_time.get(p.slot, 0.0)

            angle_changed_enough = (last_sent is None or abs(new_angle - last_sent) >= JOG_ANGLE_THRESHOLD)
            time_ok = (now - last_time) >= JOG_BLE_MIN_INTERVAL

            if angle_changed_enough and time_ok:
                self.move_slot(p.slot, jog=True)
                self.last_jog_send_time[p.slot] = now

        pp = self.pair_panel
        up = pp.key_up_var.get().strip().lower()
        down = pp.key_down_var.get().strip().lower()

        try:
            jog_rate = float(pp.jog_rate_var.get())
        except (tk.TclError, ValueError):
            jog_rate = 40.0
            pp.jog_rate_var.set(jog_rate)

        try:
            angle1 = float(pp.angle1_var.get())
            angle2 = float(pp.angle2_var.get())
        except (tk.TclError, ValueError):
            angle1 = 120.0
            angle2 = 120.0
            pp.angle1_var.set(angle1)
            pp.angle2_var.set(angle2)

        direction = 0
        if up and self.key_states.get(up, False):
            direction += 1
        if down and self.key_states.get(down, False):
            direction -= 1

        if direction != 0:
            any_jogging = True
            new_angle1 = max(0.0, min(240.0, angle1 + direction * jog_rate * dt))
            new_angle2 = max(0.0, min(240.0, angle2 + direction * jog_rate * dt))
            pp.angle1_var.set(round(new_angle1, 1))
            pp.angle2_var.set(round(new_angle2, 1))

            time_ok = (now - self.last_pair_jog_send_time) >= JOG_BLE_MIN_INTERVAL
            pair_state = (int(pp.slot1_var.get()), round(new_angle1, 1),
                          int(pp.slot2_var.get()), round(new_angle2, 1))

            if time_ok and (self.last_pair_sent is None or pair_state != self.last_pair_sent):
                self.move_pair(jog=True)
                self.last_pair_jog_send_time = now

        self._jogging_active = any_jogging
        self.after(JOG_INTERVAL_MS, self.jog_loop)

    def _init_gamepad(self):
        if not PYGAME_AVAILABLE:
            self.gamepad_var.set("pygame not installed — gamepad unavailable")
            return

        try:
            pygame.init()
            pygame.joystick.init()
            count = pygame.joystick.get_count()
            if count == 0:
                self.gamepad_var.set("No gamepad detected")
                return

            self.joystick = pygame.joystick.Joystick(0)
            self.joystick.init()
            self.gamepad_var.set(
                f"Active: {self.joystick.get_name()} | buttons={self.joystick.get_numbuttons()} | axes={self.joystick.get_numaxes()}"
            )
            self.prev_button_states = [False] * self.joystick.get_numbuttons()
        except Exception as e:
            self.gamepad_var.set(f"Gamepad init failed: {e}")

    def _read_button(self, button_text):
        if not hasattr(self, "joystick"):
            return False
        if button_text in ("", "None", None):
            return False
        try:
            index = int(button_text)
        except ValueError:
            return False
        if index < 0 or index >= self.joystick.get_numbuttons():
            return False
        return bool(self.joystick.get_button(index))

    def _read_axis(self, axis_text):
        if not hasattr(self, "joystick"):
            return None
        if axis_text in ("", "None", None):
            return None
        try:
            index = int(axis_text)
        except ValueError:
            return None
        if index < 0 or index >= self.joystick.get_numaxes():
            return None
        return float(self.joystick.get_axis(index))

    def _apply_velocity_ramp(self, current_velocity, target_velocity, dt, accel_dps2=DEFAULT_ACCEL_DPS2):
        max_change = accel_dps2 * dt
        delta = target_velocity - current_velocity
        if delta > max_change:
            delta = max_change
        elif delta < -max_change:
            delta = -max_change
        return current_velocity + delta

    def _apply_velocity_step(self, current_angle, velocity_dps, dt):
        new_angle = current_angle + velocity_dps * dt
        return max(0.0, min(240.0, new_angle))

    def poll_gamepad(self):
        now = time.time()
        dt = max(0.001, now - self.last_gamepad_poll_time)
        self.last_gamepad_poll_time = now

        if PYGAME_AVAILABLE:
            try:
                pygame.event.pump()

                if hasattr(self, "joystick"):
                    self._process_button_learning()

                    for p in self.panels:
                        try:
                            current_angle = float(p.angle_var.get())
                        except (tk.TclError, ValueError):
                            current_angle = 120.0
                            p.angle_var.set(current_angle)

                        try:
                            deadband = float(p.deadband_var.get())
                        except (tk.TclError, ValueError):
                            deadband = 0.15
                            p.deadband_var.set(deadband)

                        try:
                            axis_speed = float(p.axis_speed_var.get())
                        except (tk.TclError, ValueError):
                            axis_speed = DEFAULT_AXIS_MAX_SPEED_DPS
                            p.axis_speed_var.set(axis_speed)

                        try:
                            button_speed = float(p.button_speed_var.get())
                        except (tk.TclError, ValueError):
                            button_speed = DEFAULT_BUTTON_SPEED_DPS
                            p.button_speed_var.set(button_speed)

                        target_velocity = 0.0
                        active = False

                        raw_axis = self._read_axis(p.axis_map_var.get())
                        if raw_axis is not None and abs(raw_axis) >= deadband:
                            target_velocity = raw_axis * axis_speed
                            active = True

                        btn_up = self._read_button(p.button_up_var.get())
                        btn_down = self._read_button(p.button_down_var.get())

                        if btn_up and not btn_down:
                            target_velocity = button_speed
                            active = True
                        elif btn_down and not btn_up:
                            target_velocity = -button_speed
                            active = True

                        self.slot_velocity[p.slot] = self._apply_velocity_ramp(
                            self.slot_velocity[p.slot],
                            target_velocity,
                            dt
                        )

                        if abs(self.slot_velocity[p.slot]) > 0.1:
                            new_angle = self._apply_velocity_step(current_angle, self.slot_velocity[p.slot], dt)
                            p.angle_var.set(round(new_angle, 1))

                            last_sent = self.last_sent_angles.get(p.slot)
                            last_time = self.last_jog_send_time.get(p.slot, 0.0)
                            angle_changed_enough = (last_sent is None or abs(new_angle - last_sent) >= JOG_ANGLE_THRESHOLD)
                            time_ok = (now - last_time) >= JOG_BLE_MIN_INTERVAL

                            if angle_changed_enough and time_ok:
                                self.move_slot(p.slot, jog=True)
                                self.last_jog_send_time[p.slot] = now

                        if self.slot_gamepad_active.get(p.slot, False) and not active and abs(self.slot_velocity[p.slot]) < 0.2:
                            self.move_slot(p.slot, jog=False)

                        self.slot_gamepad_active[p.slot] = active

                    pp = self.pair_panel

                    try:
                        angle1 = float(pp.angle1_var.get())
                        angle2 = float(pp.angle2_var.get())
                    except (tk.TclError, ValueError):
                        angle1 = 120.0
                        angle2 = 120.0
                        pp.angle1_var.set(angle1)
                        pp.angle2_var.set(angle2)

                    try:
                        deadband = float(pp.deadband_var.get())
                    except (tk.TclError, ValueError):
                        deadband = 0.15
                        pp.deadband_var.set(deadband)

                    try:
                        axis_speed = float(pp.axis_speed_var.get())
                    except (tk.TclError, ValueError):
                        axis_speed = DEFAULT_AXIS_MAX_SPEED_DPS
                        pp.axis_speed_var.set(axis_speed)

                    try:
                        button_speed = float(pp.button_speed_var.get())
                    except (tk.TclError, ValueError):
                        button_speed = DEFAULT_BUTTON_SPEED_DPS
                        pp.button_speed_var.set(button_speed)

                    target_velocity = 0.0
                    active = False

                    raw_axis = self._read_axis(pp.axis_map_var.get())
                    if raw_axis is not None and abs(raw_axis) >= deadband:
                        target_velocity = raw_axis * axis_speed
                        active = True

                    btn_up = self._read_button(pp.button_up_var.get())
                    btn_down = self._read_button(pp.button_down_var.get())

                    if btn_up and not btn_down:
                        target_velocity = button_speed
                        active = True
                    elif btn_down and not btn_up:
                        target_velocity = -button_speed
                        active = True

                    self.pair_velocity = self._apply_velocity_ramp(
                        self.pair_velocity,
                        target_velocity,
                        dt
                    )

                    if abs(self.pair_velocity) > 0.1:
                        new_angle1 = self._apply_velocity_step(angle1, self.pair_velocity, dt)
                        new_angle2 = self._apply_velocity_step(angle2, self.pair_velocity, dt)
                        pp.angle1_var.set(round(new_angle1, 1))
                        pp.angle2_var.set(round(new_angle2, 1))

                        time_ok = (now - self.last_pair_jog_send_time) >= JOG_BLE_MIN_INTERVAL
                        pair_state = (int(pp.slot1_var.get()), round(new_angle1, 1),
                                      int(pp.slot2_var.get()), round(new_angle2, 1))

                        if time_ok and (self.last_pair_sent is None or pair_state != self.last_pair_sent):
                            self.move_pair(jog=True)
                            self.last_pair_jog_send_time = now

                    if self.pair_gamepad_active and not active and abs(self.pair_velocity) < 0.2:
                        self.move_pair(jog=False)

                    self.pair_gamepad_active = active

            except Exception:
                pass

        self.after(GAMEPAD_POLL_MS, self.poll_gamepad)

    def save_config(self):
        path = filedialog.asksaveasfilename(
            title="Save Config",
            defaultextension=".json",
            filetypes=[("JSON files", "*.json")]
        )
        if not path:
            return

        cfg = {
            "motors": [p.to_config() for p in self.panels],
            "pair": self.pair_panel.to_config(),
        }

        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)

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
            panel = next((p for p in self.panels if p.slot == item.get("slot")), None)
            if panel:
                panel.load_config(item)

        if "pair" in cfg:
            self.pair_panel.load_config(cfg["pair"])

        self.log(f"Loaded config ← {path}")


if __name__ == "__main__":
    app = App()
    app.mainloop()
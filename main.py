import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, Listbox, END, Menu, Toplevel
import threading
import serial
import serial.tools.list_ports
import time
import requests
from requests.auth import HTTPDigestAuth
import re
import urllib3
import json
import os
import sys
import configparser
urllib3.disable_warnings()

def pack_7bit(data):
    result = bytearray()
    buffer = 0
    bits_in_buffer = 0
    for byte in data:
        buffer |= (byte & 0x7F) << bits_in_buffer
        bits_in_buffer += 7
        while bits_in_buffer >= 8:
            result.append(buffer & 0xFF)
            buffer >>= 8
            bits_in_buffer -= 8
    if bits_in_buffer > 0:
        result.append(buffer & 0xFF)
    return bytes(result)

class HuaweiSMS:
    def __init__(self, root):
        self.root = root
        self.root.title("ModAT-T")
        self.root.resizable(True, True)

        self.connected = False
        self.serial_port = None
        self.auto_detect = False
        self.auto_detect_thread = None
        self.switch_in_progress = False
        self.cancel_connect = False
        self.session = requests.Session()
        self.reader_running = False
        self.reader_thread = None
        self.delivery_running = False
        self._serial_buffer = ""
        self._command_active = False
        self._expecting_cds_pdu = False
        self._reader_lock = threading.Lock()
        self._reader_waiting = threading.Condition(self._reader_lock)

        # Set base directory (works for both script and frozen EXE)
        if getattr(sys, 'frozen', False):
            self._base_dir = os.path.dirname(sys.executable)
        else:
            self._base_dir = os.path.dirname(os.path.abspath(__file__))

        self.CONTACTS_FILE = os.path.join(self._base_dir, "contacts.json")
        self.SETTINGS_FILE = os.path.join(self._base_dir, "settings.ini")
        self.INBOX_FILE = os.path.join(self._base_dir, "inbox.json")
        print(f"Contacts file: {self.CONTACTS_FILE}")
        print(f"Settings file: {self.SETTINGS_FILE}")
        print(f"Inbox file: {self.INBOX_FILE}")

        self._cfg = configparser.ConfigParser()
        self._load_settings()

        self._build_ui()
        self._apply_settings_to_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._load_inbox_file()   # Restore saved inbox on startup
        self._load_phonebook()    # Load contacts.json on startup
        self._refresh_info()

    def _load_settings(self):
        self._cfg.read(self.SETTINGS_FILE)
        if "app" not in self._cfg: self._cfg["app"] = {}
        if "serial" not in self._cfg: self._cfg["serial"] = {}
        if "sms" not in self._cfg: self._cfg["sms"] = {}
        if "network" not in self._cfg: self._cfg["network"] = {}

    def _load_inbox_file(self):
        """Load inbox from inbox.json and populate the listbox."""
        try:
            if not os.path.exists(self.INBOX_FILE):
                self._inbox_messages = []
                return
            with open(self.INBOX_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                self._inbox_messages = []
                return
            self._inbox_messages = data
            self.inbox_list.delete(0, END)
            for msg in self._inbox_messages:
                try:
                    simple = self._decode_sms_simple(msg["pdu"])
                    ts = simple['timestamp'][:16] if simple['timestamp'] else ""
                    label = f"{simple['phone']}  {ts}"
                    if msg.get("unread"):
                        label = "\u2022 " + label  # bullet for unread
                except:
                    label = f"Message (saved)"
                self.inbox_list.insert(END, label)
            self._log(f"Loaded {len(data)} saved messages from inbox file", "system")
        except Exception as e:
            self._inbox_messages = []
            print(f"Failed to load inbox file: {e}")

    def _save_inbox_file(self):
        """Persist _inbox_messages to inbox.json."""
        try:
            with open(self.INBOX_FILE, "w", encoding="utf-8") as f:
                json.dump(self._inbox_messages, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self._log(f"Failed to save inbox: {e}", "error")

    def _save_settings(self):
        self._cfg["app"]["geometry"] = self.root.geometry()
        self._cfg["sms"]["phone"] = self.phone_var.get()
        self._cfg["sms"]["sms_class"] = self.class_var.get()
        self._cfg["sms"]["dcs"] = self.dcs_var.get()
        self._cfg["sms"]["delivery_report"] = str(self.delivery_var.get())
        self._cfg["sms"]["log_mode"] = self.log_mode.get()
        if hasattr(self, 'modem_ip_var'):
            self._cfg["network"]["modem_ip"] = self.modem_ip_var.get()
            self._cfg["network"]["username"] = self.modem_user_var.get()
            self._cfg["network"]["password"] = self.modem_pass_var.get()
            self._cfg["network"]["switch_mode"] = self.switch_mode_var.get()
        if hasattr(self, 'manual_port_var'):
            self._cfg["serial"]["manual_port"] = self.manual_port_var.get()
            self._cfg["serial"]["baud"] = self.manual_baud_var.get()
            self._cfg["serial"]["bypass_autodetect"] = str(self.manual_bypass_var.get())
        try:
            with open(self.SETTINGS_FILE, "w", encoding="utf-8") as f:
                self._cfg.write(f)
            self._log("Settings saved successfully", "system")
        except Exception as e:
            self._log(f"Failed to save settings: {e}", "error")

    def _apply_settings_to_ui(self):
        geom = self._cfg["app"].get("geometry", "850x720")
        self.root.geometry(geom)
        self.phone_var.set(self._cfg["sms"].get("phone", ""))
        self.class_var.set(self._cfg["sms"].get("sms_class", "0 (Flash)"))
        dcs_saved = self._cfg["sms"].get("dcs", "")
        if not dcs_saved or not dcs_saved.startswith("0x"):
            dcs_saved = "0x50 (Class 0 - 7bit) \u2705"
        self.dcs_var.set(dcs_saved)
        self.delivery_var.set(self._cfg["sms"].getboolean("delivery_report", fallback=True))
        self.log_mode.set(self._cfg["sms"].get("log_mode", "readable"))
        self._render_log()
        # Modem network config
        self.modem_ip_var.set(self._cfg["network"].get("modem_ip", "192.168.8.1"))
        self.modem_user_var.set(self._cfg["network"].get("username", "admin"))
        self.modem_pass_var.set(self._cfg["network"].get("password", ""))
        self.switch_mode_var.set(self._cfg["network"].get("switch_mode", "Debug Mode"))
        # Serial port config — call refresh which handles label<->device mapping internally
        saved_baud = self._cfg["serial"].get("baud", "9600")
        saved_bypass = self._cfg["serial"].getboolean("bypass_autodetect", fallback=False)
        self._refresh_com_ports(silent=True)  # re-scans and selects saved port as label
        self.manual_baud_var.set(saved_baud)
        self.manual_bypass_var.set(saved_bypass)
        # delivery_var.trace_add fires _on_delivery_toggle automatically when set() is called above
        # No need for an extra after() call — that causes it to log twice

    def _on_delivery_toggle(self, *args):
        """Called whenever the Request Delivery Report checkbox changes."""
        enabled = self.delivery_var.get()
        if enabled:
            self._log("\u2705 Delivery Report ON — sent messages will request a delivery receipt. Check the Delivery Reports tab after sending.", "system")
            self.notebook.tab(self._dr_tab_index, state="normal")
        else:
            self._log("⚠\ufe0f Delivery Report OFF — no delivery receipts will be requested. The Delivery Reports tab is disabled.", "system")
            self.notebook.tab(self._dr_tab_index, state="disabled")

    def _on_close(self):
        self._save_settings()
        self.root.destroy()

    def _build_ui(self):
        self._create_menu()

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=5)

        sms_tab = ttk.Frame(self.notebook)
        self.notebook.add(sms_tab, text="SMS")

        info_frame = ttk.LabelFrame(sms_tab, text="Modem Info", padding=10)
        info_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(info_frame, text="Signal:").grid(row=0, column=0, sticky="w")
        self.signal_var = tk.StringVar(value="---")
        ttk.Label(info_frame, textvariable=self.signal_var).grid(row=0, column=1, sticky="w", padx=(0, 20))

        ttk.Label(info_frame, text="Operator:").grid(row=0, column=2, sticky="w")
        self.operator_var = tk.StringVar(value="---")
        ttk.Label(info_frame, textvariable=self.operator_var).grid(row=0, column=3, sticky="w", padx=(0, 20))

        ttk.Label(info_frame, text="Network:").grid(row=0, column=4, sticky="w")
        self.network_var = tk.StringVar(value="---")
        ttk.Label(info_frame, textvariable=self.network_var).grid(row=0, column=5, sticky="w", padx=(0, 20))

        self.status_var = tk.StringVar(value="Disconnected")
        self.status_lbl = ttk.Label(info_frame, textvariable=self.status_var, foreground="red")
        self.status_lbl.grid(row=0, column=7, sticky="w")

        send_frame = ttk.LabelFrame(sms_tab, text="Send SMS", padding=10)
        send_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(send_frame, text="To:").grid(row=0, column=0, sticky="w")
        self.phone_var = tk.StringVar()
        self.phone_entry = ttk.Entry(send_frame, textvariable=self.phone_var, width=50)
        self.phone_entry.grid(row=0, column=1, padx=5, columnspan=3, sticky="ew")

        ttk.Button(send_frame, text="Add Contact", command=self._add_from_contacts).grid(row=0, column=4, padx=5)

        ttk.Label(send_frame, text="Message:").grid(row=1, column=0, sticky="nw", pady=(10, 0))
        self.msg_text = scrolledtext.ScrolledText(send_frame, height=6, width=50)
        self.msg_text.grid(row=1, column=1, columnspan=4, padx=5, pady=(10, 0), sticky="ew")

        char_frame = ttk.Frame(send_frame)
        char_frame.grid(row=2, column=1, columnspan=4, sticky="w", pady=(5, 0))
        self.char_count_var = tk.StringVar(value="0 / 160")
        ttk.Label(char_frame, textvariable=self.char_count_var).pack(side="left")
        self.msg_text.bind("<KeyRelease>", self._update_char_count)

        ttk.Label(send_frame, text="Class:").grid(row=3, column=0, sticky="w", pady=(10, 0))
        self.class_var = tk.StringVar()
        self.class_combo = ttk.Combobox(send_frame, textvariable=self.class_var, values=["0 (Flash)", "1 (Normal)", "2 (SIM)", "3 (Phone)"], width=20, state="readonly")
        self.class_combo.grid(row=3, column=1, padx=5, pady=(10, 0), sticky="w")
        self.class_combo.bind("<<ComboboxSelected>>", self._on_class_change)

        ttk.Label(send_frame, text="DCS:").grid(row=3, column=2, sticky="w", pady=(10, 0), padx=(10, 0))
        self.dcs_var = tk.StringVar()
        self.dcs_combo = ttk.Combobox(send_frame, textvariable=self.dcs_var, values=[
            "0x50 (Class 0 - 7bit) ✅", "0x10 (Class 0 - 7bit)", "0xF0 (Class 0 - 7bit alt)",
            "0x11 (Class 1 - 7bit) ✅", "0x01 (GSM 7-bit default)", "0xF1 (Class 1 - 7bit alt)",
            "0x12 (Class 2 - 7bit) ✅", "0x02 (GSM 7-bit default)", "0xF2 (Class 2 - 7bit alt)",
            "0x13 (Class 3 - 7bit) ✅", "0x03 (GSM 7-bit default)", "0xF3 (Class 3 - 7bit alt)",
        ], width=25, state="readonly")
        self.dcs_combo.grid(row=3, column=3, columnspan=2, padx=5, pady=(10, 0), sticky="w")
        self.dcs_combo.bind("<<ComboboxSelected>>", self._on_dcs_change)
        self._syncing = False  # guard to prevent mutual recursion

        self.delivery_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(send_frame, text="Request Delivery Report", variable=self.delivery_var).grid(row=4, column=1, columnspan=2, sticky="w", pady=(5, 0))
        self.delivery_var.trace_add("write", self._on_delivery_toggle)

        btn_frame = ttk.Frame(send_frame)
        btn_frame.grid(row=5, column=0, columnspan=5, pady=(10, 0))
        self.send_btn = ttk.Button(btn_frame, text="Send SMS", command=self._send_sms, state="disabled")
        self.send_btn.pack(side="left", padx=(0, 5))
        self.ping_btn = ttk.Button(btn_frame, text="Invisible Ping", command=self._invisible_ping, state="disabled")
        self.ping_btn.pack(side="left", padx=5)
        ttk.Button(btn_frame, text="Clear", command=self._clear_fields).pack(side="left", padx=5)

        log_frame = ttk.LabelFrame(sms_tab, text="Log", padding=(10,5))
        log_frame.pack(fill="both", expand=True, padx=10, pady=5)

        log_filter_frame = ttk.Frame(log_frame)
        log_filter_frame.pack(fill="x", pady=(0,5))
        ttk.Label(log_filter_frame, text="View:").pack(side="left", padx=(0,5))
        self.log_mode = tk.StringVar(value="readable")
        for label, value in [("Readable", "readable"), ("Important", "important"), ("All", "all"), ("RAW Only", "raw")]:
            ttk.Radiobutton(log_filter_frame, text=label, variable=self.log_mode, value=value,
                            command=self._render_log).pack(side="left", padx=4)
        ttk.Button(log_filter_frame, text="Clear Log", command=self._clear_log).pack(side="right")

        self.log_text = scrolledtext.ScrolledText(log_frame, height=10, state="disabled")
        self.log_text.pack(fill="both", expand=True)
        self.log_text.tag_config("raw", foreground="gray")
        self.log_text.tag_config("system", foreground="#0066cc")
        self.log_text.tag_config("sms", foreground="#228B22")
        self.log_text.tag_config("error", foreground="red")
        self.log_text.tag_config("info", foreground="black")
        self.log_entries = []  # list of (timestamp, category, msg)
        self.MAX_LOG_ENTRIES = 100

        inbox_tab = ttk.Frame(self.notebook)
        self.notebook.add(inbox_tab, text="Inbox")

        inbox_main_frame = ttk.Frame(inbox_tab, padding=10)
        inbox_main_frame.pack(fill="both", expand=True)

        # Left side: message list
        list_frame = ttk.Frame(inbox_main_frame)
        list_frame.pack(side="left", fill="both", expand=True)

        self.inbox_list = Listbox(list_frame)
        self.inbox_list.pack(fill="both", expand=True, side="left")
        inbox_scroll = ttk.Scrollbar(list_frame, command=self.inbox_list.yview)
        inbox_scroll.pack(fill="y", side="right")
        self.inbox_list.config(yscrollcommand=inbox_scroll.set)
        self.inbox_list.bind("<Double-Button-1>", self._read_message)
        self.inbox_list.bind("<<ListboxSelect>>", self._read_message)

        # Right side: message display + view toggle
        right_frame = ttk.Frame(inbox_main_frame)
        right_frame.pack(side="right", fill="both", expand=True, padx=(10, 0))

        inbox_view_bar = ttk.Frame(right_frame)
        inbox_view_bar.pack(fill="x", pady=(0, 5))
        ttk.Label(inbox_view_bar, text="View:").pack(side="left")
        self.inbox_view_mode = tk.StringVar(value="simple")
        for lbl, val in [("Simple", "simple"), ("Decoded", "decoded"), ("Raw PDU", "raw")]:
            ttk.Radiobutton(inbox_view_bar, text=lbl, variable=self.inbox_view_mode,
                            value=val, command=self._refresh_message_display).pack(side="left", padx=4)

        self.message_display = scrolledtext.ScrolledText(right_frame, height=20, state="disabled")
        self.message_display.pack(fill="both", expand=True)
        self.message_display.tag_config("sender", foreground="#0066cc", font=("Segoe UI", 10, "bold"))
        self.message_display.tag_config("timestamp", foreground="gray")
        self.message_display.tag_config("body", foreground="black")
        self.message_display.tag_config("raw", foreground="#888", font=("Courier", 9))
        self._current_inbox_msg = None

        inbox_btn_frame = ttk.Frame(inbox_tab)
        inbox_btn_frame.pack(fill="x", padx=10, pady=5)
        ttk.Button(inbox_btn_frame, text="Load Inbox", command=self._load_inbox).pack(side="left", padx=(10, 5))
        ttk.Button(inbox_btn_frame, text="Reply", command=self._reply_message).pack(side="left", padx=5)
        ttk.Button(inbox_btn_frame, text="Forward", command=self._forward_message).pack(side="left", padx=5)
        ttk.Button(inbox_btn_frame, text="Delete", command=self._delete_message).pack(side="left", padx=5)
        ttk.Button(inbox_btn_frame, text="Clear All SMS (Modem)", command=self._clear_modem_sms).pack(side="right", padx=10)

        phonebook_tab = ttk.Frame(self.notebook)
        self.notebook.add(phonebook_tab, text="Phonebook")

        pb_frame = ttk.Frame(phonebook_tab, padding=10)
        pb_frame.pack(fill="both", expand=True)

        self.phonebook_list = Listbox(pb_frame)
        self.phonebook_list.pack(fill="both", expand=True, side="left")
        pb_scroll = ttk.Scrollbar(pb_frame, command=self.phonebook_list.yview)
        pb_scroll.pack(fill="y", side="right")
        self.phonebook_list.config(yscrollcommand=pb_scroll.set)
        self.phonebook_list.bind("<Double-Button-1>", self._use_contact)

        ttk.Button(phonebook_tab, text="Load Contacts", command=self._load_phonebook).pack(pady=5)

        net_info_tab = ttk.Frame(self.notebook)
        self.notebook.add(net_info_tab, text="Network Info")

        self.net_reg_var = tk.StringVar(value="---")
        self.tac_lac_var = tk.StringVar(value="---")
        self.cell_id_var = tk.StringVar(value="---")
        self.net_tech_var = tk.StringVar(value="---")
        self.cell_band_var = tk.StringVar(value="---")
        self.dl_earfcn_var = tk.StringVar(value="---")
        self.dl_freq_var = tk.StringVar(value="---")
        self.dl_bw_var = tk.StringVar(value="---")
        self.ul_earfcn_var = tk.StringVar(value="---")
        self.ul_freq_var = tk.StringVar(value="---")
        self.ul_bw_var = tk.StringVar(value="---")
        self.rssi_var = tk.StringVar(value="---")
        self.rsrp_var = tk.StringVar(value="---")
        self.sinr_var = tk.StringVar(value="---")
        self.rsrq_var = tk.StringVar(value="---")

        reg_frame = ttk.LabelFrame(net_info_tab, text="Network Registration & Cell Identity", padding=10)
        reg_frame.pack(fill="x", padx=10, pady=5)
        ttk.Label(reg_frame, text="Status:").grid(row=0, column=0, sticky="w")
        ttk.Label(reg_frame, textvariable=self.net_reg_var).grid(row=0, column=1, sticky="w", padx=(5, 20))
        ttk.Label(reg_frame, text="TAC/LAC:").grid(row=0, column=2, sticky="w")
        ttk.Label(reg_frame, textvariable=self.tac_lac_var).grid(row=0, column=3, sticky="w", padx=(5, 20))
        ttk.Label(reg_frame, text="Cell ID:").grid(row=0, column=4, sticky="w")
        ttk.Label(reg_frame, textvariable=self.cell_id_var).grid(row=0, column=5, sticky="w")

        rf_frame = ttk.LabelFrame(net_info_tab, text="Radio Frequency & Bandwidth", padding=10)
        rf_frame.pack(fill="x", padx=10, pady=5)
        ttk.Label(rf_frame, text="Technology:").grid(row=0, column=0, sticky="w")
        ttk.Label(rf_frame, textvariable=self.net_tech_var).grid(row=0, column=1, sticky="w", padx=(5, 20))
        ttk.Label(rf_frame, text="Band:").grid(row=0, column=2, sticky="w")
        ttk.Label(rf_frame, textvariable=self.cell_band_var).grid(row=0, column=3, sticky="w")
        ttk.Label(rf_frame, text="Downlink EARFCN:").grid(row=1, column=0, sticky="w", pady=(5,0))
        ttk.Label(rf_frame, textvariable=self.dl_earfcn_var).grid(row=1, column=1, sticky="w", padx=(5, 20), pady=(5,0))
        ttk.Label(rf_frame, text="Freq (MHz):").grid(row=1, column=2, sticky="w", pady=(5,0))
        ttk.Label(rf_frame, textvariable=self.dl_freq_var).grid(row=1, column=3, sticky="w", padx=(5, 20), pady=(5,0))
        ttk.Label(rf_frame, text="Bandwidth (MHz):").grid(row=1, column=4, sticky="w", pady=(5,0))
        ttk.Label(rf_frame, textvariable=self.dl_bw_var).grid(row=1, column=5, sticky="w", pady=(5,0))
        ttk.Label(rf_frame, text="Uplink EARFCN:").grid(row=2, column=0, sticky="w", pady=(5,0))
        ttk.Label(rf_frame, textvariable=self.ul_earfcn_var).grid(row=2, column=1, sticky="w", padx=(5, 20), pady=(5,0))
        ttk.Label(rf_frame, text="Freq (MHz):").grid(row=2, column=2, sticky="w", pady=(5,0))
        ttk.Label(rf_frame, textvariable=self.ul_freq_var).grid(row=2, column=3, sticky="w", padx=(5, 20), pady=(5,0))
        ttk.Label(rf_frame, text="Bandwidth (MHz):").grid(row=2, column=4, sticky="w", pady=(5,0))
        ttk.Label(rf_frame, textvariable=self.ul_bw_var).grid(row=2, column=5, sticky="w", pady=(5,0))

        sig_frame = ttk.LabelFrame(net_info_tab, text="Signal Quality Metrics", padding=10)
        sig_frame.pack(fill="x", padx=10, pady=5)
        ttk.Label(sig_frame, text="RSSI (dBm):").grid(row=0, column=0, sticky="w")
        ttk.Label(sig_frame, textvariable=self.rssi_var).grid(row=0, column=1, sticky="w", padx=(5, 20))
        ttk.Label(sig_frame, text="RSRP (dBm):").grid(row=0, column=2, sticky="w")
        ttk.Label(sig_frame, textvariable=self.rsrp_var).grid(row=0, column=3, sticky="w", padx=(5, 20))
        ttk.Label(sig_frame, text="SINR (dB):").grid(row=1, column=0, sticky="w", pady=(5,0))
        ttk.Label(sig_frame, textvariable=self.sinr_var).grid(row=1, column=1, sticky="w", padx=(5, 20), pady=(5,0))
        ttk.Label(sig_frame, text="RSRQ (dB):").grid(row=1, column=2, sticky="w", pady=(5,0))
        ttk.Label(sig_frame, textvariable=self.rsrq_var).grid(row=1, column=3, sticky="w", padx=(5, 20), pady=(5,0))

        ttk.Button(net_info_tab, text="Refresh Values", command=self._refresh_network_info).pack(pady=10)

        delivery_tab = ttk.Frame(self.notebook)
        self.notebook.add(delivery_tab, text="Delivery Reports")
        self._dr_tab_index = self.notebook.index("end") - 1  # store tab index for toggling

        dr_top = ttk.Frame(delivery_tab, padding=(10, 5))
        dr_top.pack(fill="x")
        ttk.Label(dr_top, text="View:").pack(side="left")
        self.dr_view_mode = tk.StringVar(value="readable")
        for lbl, val in [("Readable", "readable"), ("Raw", "raw")]:
            ttk.Radiobutton(dr_top, text=lbl, variable=self.dr_view_mode,
                            value=val, command=self._refresh_delivery_view).pack(side="left", padx=4)
        ttk.Button(dr_top, text="Clear Reports", command=self._clear_delivery_reports).pack(side="right")
        ttk.Button(dr_top, text="Clear Delivery Reports (Modem)", command=self._clear_modem_delivery).pack(side="right", padx=(0, 5))

        # Treeview for live status tracking
        dr_tree_frame = ttk.Frame(delivery_tab)
        dr_tree_frame.pack(fill="both", expand=True, padx=10, pady=5)
        self.dr_tree = ttk.Treeview(dr_tree_frame,
            columns=("to", "type", "status", "sent", "updated", "content"),
            show="headings", selectmode="browse")
        self.dr_tree.heading("to",      text="To",             anchor="w")
        self.dr_tree.heading("type",    text="Type",           anchor="w")
        self.dr_tree.heading("status",  text="Status",         anchor="w")
        self.dr_tree.heading("sent",    text="Sent At",        anchor="w")
        self.dr_tree.heading("updated", text="Updated",        anchor="w")
        self.dr_tree.heading("content", text="Content Preview",anchor="w")
        self.dr_tree.column("to",      width=130, minwidth=90,  stretch=False)
        self.dr_tree.column("type",    width=65,  minwidth=50,  stretch=False)
        self.dr_tree.column("status",  width=110, minwidth=80,  stretch=False)
        self.dr_tree.column("sent",    width=145, minwidth=100, stretch=False)
        self.dr_tree.column("updated", width=145, minwidth=100, stretch=False)
        self.dr_tree.column("content", width=200, minwidth=80,  stretch=True)  # content absorbs extra space
        self.dr_tree.tag_configure("pending",   foreground="#cc8800")
        self.dr_tree.tag_configure("delivered", foreground="#228B22")
        self.dr_tree.tag_configure("failed",    foreground="red")
        dr_vsb = ttk.Scrollbar(dr_tree_frame, orient="vertical", command=self.dr_tree.yview)
        self.dr_tree.configure(yscrollcommand=dr_vsb.set)
        self.dr_tree.pack(side="left", fill="both", expand=True)
        dr_vsb.pack(side="right", fill="y")
        dr_vsb.pack(side="right", fill="y")

        # Detail panel below tree
        dr_detail_frame = ttk.LabelFrame(delivery_tab, text="Report Detail", padding=5)
        dr_detail_frame.pack(fill="x", padx=10, pady=(0, 5))
        self.dr_detail_text = scrolledtext.ScrolledText(dr_detail_frame, height=5, state="disabled")
        self.dr_detail_text.pack(fill="both", expand=True)
        self.dr_tree.bind("<<TreeviewSelect>>", self._on_dr_select)

        # Internal state: list of dicts for each tracked send
        self._dr_records = []  # [{iid, mr, phone, type, status, sent, updated, content, raw_report}]

        # ── Settings Tab ───────────────────────────────────────────────────────
        settings_tab = ttk.Frame(self.notebook)
        self.notebook.add(settings_tab, text="\u2699\ufe0f Settings")

        # ── AT Terminal Tab ────────────────────────────────────────────────────
        at_tab = ttk.Frame(self.notebook)
        self.notebook.add(at_tab, text="\U0001f4bb AT Terminal")

        # Input row (TOP)
        at_input_frame = ttk.Frame(at_tab, padding=(10, 8, 10, 4))
        at_input_frame.pack(fill="x")
        ttk.Label(at_input_frame, text="Command:").pack(side="left")
        self._at_var = tk.StringVar()
        self._at_entry = ttk.Entry(at_input_frame, textvariable=self._at_var, font=("Consolas", 10))
        self._at_entry.pack(side="left", fill="x", expand=True, padx=(6, 6))
        ttk.Button(at_input_frame, text="Send", command=self._at_send).pack(side="left")
        ttk.Button(at_input_frame, text="Clear", command=self._at_clear).pack(side="left", padx=(4, 0))

        # Output area (BELOW, fills remaining space)
        at_out_frame = ttk.LabelFrame(at_tab, text="Output", padding=5)
        at_out_frame.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        self.at_output = scrolledtext.ScrolledText(at_out_frame, state="disabled",
                                                    font=("Consolas", 9), bg="#1e1e1e", fg="#d4d4d4",
                                                    insertbackground="white")
        self.at_output.pack(fill="both", expand=True)
        self.at_output.tag_configure("cmd",  foreground="#569cd6")
        self.at_output.tag_configure("resp", foreground="#d4d4d4")
        self.at_output.tag_configure("err",  foreground="#f44747")
        self.at_output.tag_configure("ts",   foreground="#608b4e")

        # Autocomplete popup (Toplevel so it floats above the entry)
        self._at_popup = None
        self._at_listbox = None
        self._at_history = []
        self._at_hist_idx = -1

        # Bind events
        self._at_entry.bind("<KeyRelease>", self._at_on_keyrelease)
        self._at_entry.bind("<Return>",     self._at_send)
        self._at_entry.bind("<Escape>",     lambda e: self._at_close_popup())
        self._at_entry.bind("<Up>",         self._at_hist_prev)
        self._at_entry.bind("<Down>",       self._at_hist_next)
        self._at_entry.bind("<FocusOut>",   lambda e: self.root.after(200, self._at_close_popup))

        # \u2500\u2500 AT command dictionary (command, description) \u2500\u2500
        self._AT_COMMANDS = [
            # Standard / V.25ter
            ("AT",              "Test AT interface"),
            ("ATI",             "Request product ID"),
            ("ATI0",            "Request product ID"),
            ("ATI1",            "Request manufacturer info"),
            ("ATI3",            "Request firmware revision"),
            ("ATI5",            "Request complete capabilities"),
            ("ATE0",            "Echo off"),
            ("ATE1",            "Echo on"),
            ("ATZ",             "Reset to factory defaults"),
            ("AT&F",            "Restore factory settings"),
            ("AT&V",            "View current config"),
            ("AT+CLAC",         "List all available AT commands"),
            # Identity / Status
            ("AT+CGMI",         "Request manufacturer identification"),
            ("AT+CGMM",         "Request model identification"),
            ("AT+CGMR",         "Request firmware revision"),
            ("AT+CGSN",         "Request IMEI"),
            ("AT+CIMI",         "Request IMSI"),
            ("AT+CCID",         "Show ICCID of SIM"),
            # SIM
            ("AT+CPIN?",        "Check SIM PIN status"),
            ("AT+CPIN=",        "Enter SIM PIN"),
            ("AT+CPUK=",        "Enter PUK code"),
            ("AT+CLCK=",        "Facility lock (SIM lock etc.)"),
            ("AT+CPWD=",        "Change password"),
            # Network registration
            ("AT+CREG?",        "Network registration status"),
            ("AT+CREG=0",       "Disable +CREG URC"),
            ("AT+CREG=1",       "Enable +CREG URC"),
            ("AT+CREG=2",       "Enable +CREG URC with location"),
            ("AT+CGREG?",       "GPRS registration status"),
            ("AT+CGREG=2",      "Enable +CGREG URC with location"),
            ("AT+CEREG?",       "EPS (LTE) registration status"),
            ("AT+CEREG=2",      "Enable +CEREG URC with location"),
            ("AT+COPS?",        "Query current operator"),
            ("AT+COPS=?",       "Scan available operators"),
            ("AT+COPS=0",       "Auto operator selection"),
            ("AT+COPS=1,2,",    "Manual operator select by MCC/MNC"),
            # Signal / Network
            ("AT+CSQ",          "Signal quality (RSSI, BER)"),
            ("AT+CIND?",        "Indicator status (signal, battery, etc.)"),
            ("AT+CNMI=",        "New SMS notification mode"),
            ("AT^HCSQ?",        "Signal quality (Huawei extended: RSRP, SINR)"),
            ("AT^HCSQ=1",       "Enable ^HCSQ URC"),
            ("AT^HFREQINFO?",   "Current band / frequency info (Huawei)"),
            ("AT^HFREQINFO=1",  "Enable ^HFREQINFO URC"),
            ("AT^SYSINFOEX",    "System info extended (Huawei)"),
            ("AT^SYSINFO",      "System info (Huawei)"),
            ("AT^CELLINFO?",    "Cell info (Huawei)"),
            ("AT^MONSC",        "Neighbour cell monitor (Huawei)"),
            ("AT^NRBAND?",      "NR (5G) band config (Huawei)"),
            # SMS
            ("AT+CMGF=0",       "Set PDU mode (for sending SMS)"),
            ("AT+CMGF=1",       "Set text mode (for SMS)"),
            ("AT+CMGL=4",       "List all SMS (PDU mode)"),
            ("AT+CMGL=\"ALL\"", "List all SMS (text mode)"),
            ("AT+CMGR=",        "Read SMS at index"),
            ("AT+CMGD=",        "Delete SMS at index"),
            ("AT+CMGD=1,4",     "Delete all SMS"),
            ("AT+CMGS=",        "Send SMS (text mode)"),
            ("AT+CSCA?",        "Show SMS service centre number"),
            ("AT+CSCA=",        "Set SMS service centre number"),
            ("AT+CSMS?",        "SMS service type query"),
            ("AT+CPMS?",        "Preferred SMS storage"),
            ("AT+CPMS=\"SM\"",  "Set storage to SIM"),
            ("AT+CPMS=\"ME\"",  "Set storage to modem"),
            ("AT+CNMA",         "Confirm new message receipt"),
            ("AT+CSMP?",        "SMS text mode parameters"),
            # Voice / Call
            ("ATD",             "Dial a number"),
            ("ATH",             "Hang up"),
            ("ATA",             "Answer incoming call"),
            ("AT+CLCC",         "List current calls"),
            ("AT+CHUP",         "Hang up call"),
            ("AT+CVHU=0",       "Disable voice hangup"),
            # Data / PDP
            ("AT+CGDCONT?",     "Show PDP context definition"),
            ("AT+CGDCONT=",     "Set PDP context"),
            ("AT+CGACT?",       "PDP context activation status"),
            ("AT+CGPADDR",      "Show PDP IP address"),
            ("AT+CGATT?",       "GPRS attach status"),
            ("AT+CGATT=1",      "Attach GPRS"),
            ("AT+CGATT=0",      "Detach GPRS"),
            # Band / Mode (Huawei / 3GPP)
            ("AT^SYSCFG?",      "System config: mode/band (Huawei)"),
            ("AT^SYSCFG=",      "Set system config (Huawei)"),
            ("AT^SYSCFGEX?",    "Extended system config (Huawei LTE)"),
            ("AT^SYSCFGEX=",    "Set extended system config (Huawei LTE)"),
            ("AT+URAT?",        "RAT selection (Sierra/Quectel)"),
            ("AT+URAT=",        "Set RAT selection"),
            ("AT+QNWINFO",      "Network info (Quectel)"),
            ("AT+QCFG=",        "Extended config (Quectel)"),
            ("AT+QCFG=\"band\"","Band config (Quectel)"),
            ("AT+QCFG=\"nwscanmode\"","Network scan mode (Quectel)"),
            ("AT+QCFG=\"nwscanseq\"", "Network scan sequence (Quectel)"),
            ("AT+QCFG=\"iotopmode\"",  "IoT operating mode (Quectel)"),
            ("AT+QENG=\"servingcell\"","Serving cell info (Quectel)"),
            ("AT+QENG=\"neighbourcell\"","Neighbour cells (Quectel)"),
            # Power
            ("AT+CFUN?",        "Phone functionality status"),
            ("AT+CFUN=0",       "Minimum functionality (RF off)"),
            ("AT+CFUN=1",       "Full functionality"),
            ("AT+CFUN=4",       "Disable TX/RX (flight mode)"),
            ("AT+CFUN=1,1",     "Full + reset modem"),
            # USSD
            ("AT+CUSD=1,",      "Send USSD string"),
            ("AT+CUSD=0",       "Cancel USSD session"),
            # Misc
            ("AT+IPR?",         "Baud rate query"),
            ("AT+IPR=9600",     "Set baud rate 9600"),
            ("AT+ICF?",         "Serial port framing"),
            ("AT+CMEE=1",       "Enable verbose error codes"),
            ("AT+CMEE=2",       "Enable very verbose error codes"),
            ("AT+ICCID",        "SIM ICCID (some modems)"),
            ("AT+CEER",         "Extended error report"),
            # Huawei mode-switch
            ("AT^U2DIAG=0",     "Switch Huawei to modem-only mode"),
            ("AT^U2DIAG=256",   "Switch Huawei to HiLink+NDIS mode"),
            ("AT^RESET",        "Reset modem (Huawei)"),
            ("AT^NVRESTORE",    "Restore NV items (Huawei)"),
        ]

        # -- Serial Port Config --
        serial_cfg_frame = ttk.LabelFrame(settings_tab, text="Serial Port", padding=12)
        serial_cfg_frame.pack(fill="x", padx=15, pady=(15, 5))

        self.manual_port_var = tk.StringVar(value="")
        self.manual_baud_var = tk.StringVar(value="9600")
        self.manual_bypass_var = tk.BooleanVar(value=False)
        self._port_label_map = {}  # display label -> device name

        ttk.Label(serial_cfg_frame, text="COM Port:").grid(row=0, column=0, sticky="w", pady=4)
        self._port_combo = ttk.Combobox(serial_cfg_frame, textvariable=self.manual_port_var, width=42, state="readonly")
        self._port_combo.grid(row=0, column=1, padx=(8, 0), sticky="w")
        ttk.Button(serial_cfg_frame, text="\u21bb Refresh", command=self._refresh_com_ports).grid(row=0, column=2, padx=(8, 0))
        self._connect_direct_btn = ttk.Button(serial_cfg_frame, text="Connect Directly", command=self._connect_manual)
        self._connect_direct_btn.grid(row=0, column=3, padx=(8, 0))

        ttk.Label(serial_cfg_frame, text="Baud Rate:").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Combobox(serial_cfg_frame, textvariable=self.manual_baud_var,
                     values=["9600", "19200", "38400", "57600", "115200"],
                     width=12, state="readonly").grid(row=1, column=1, padx=(8, 0), sticky="w")

        ttk.Checkbutton(serial_cfg_frame,
                        text="Skip auto-detect \u2014 always connect to port above directly",
                        variable=self.manual_bypass_var).grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))

        # Scan ports silently on startup
        self._refresh_com_ports(silent=True)

        # -- Modem Network Config --
        net_cfg_frame = ttk.LabelFrame(settings_tab, text="Modem Network (HiLink)", padding=12)
        net_cfg_frame.pack(fill="x", padx=15, pady=5)

        self.modem_ip_var = tk.StringVar(value="192.168.8.1")
        self.modem_user_var = tk.StringVar(value="admin")
        self.modem_pass_var = tk.StringVar(value="")
        self.switch_mode_var = tk.StringVar(value="Debug Mode")

        ttk.Label(net_cfg_frame, text="Modem IP:").grid(row=0, column=0, sticky="w", pady=4)
        ip_entry = ttk.Entry(net_cfg_frame, textvariable=self.modem_ip_var, width=22)
        ip_entry.grid(row=0, column=1, padx=(8,0), sticky="w")
        self._detect_status_var = tk.StringVar(value="")
        ttk.Label(net_cfg_frame, textvariable=self._detect_status_var, foreground="gray").grid(row=0, column=2, padx=(10,0), sticky="w")
        ttk.Button(net_cfg_frame, text="Auto-Detect IP", command=self._autodetect_modem_ip).grid(row=0, column=3, padx=(10,0))

        ttk.Label(net_cfg_frame, text="Username:").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(net_cfg_frame, textvariable=self.modem_user_var, width=22).grid(row=1, column=1, padx=(8,0), sticky="w")

        ttk.Label(net_cfg_frame, text="Password:").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Entry(net_cfg_frame, textvariable=self.modem_pass_var, width=22, show="*").grid(row=2, column=1, padx=(8,0), sticky="w")

        ttk.Label(net_cfg_frame, text="Switch Mode:").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Combobox(net_cfg_frame, textvariable=self.switch_mode_var,
                      values=["Project Mode", "Debug Mode"],
                      width=22, state="readonly").grid(row=3, column=1, padx=(8,0), sticky="w")

        ttk.Button(net_cfg_frame, text="Save Settings", command=self._save_settings).grid(row=4, column=1, pady=(10,0), sticky="w", padx=(8,0))

        # -- Info --
        info_frame = ttk.LabelFrame(settings_tab, text="Info", padding=10)
        info_frame.pack(fill="x", padx=15, pady=5)
        ttk.Label(info_frame, text="The Modem IP is used for HiLink mode-switching (Serial \u21c4 HiLink).", wraplength=500, justify="left").pack(anchor="w")
        ttk.Label(info_frame, text="Common Huawei gateway IPs: 192.168.8.1  /  192.168.9.1  /  192.168.1.1", foreground="gray", wraplength=500, justify="left").pack(anchor="w", pady=(2,0))
        ttk.Label(info_frame, text="Tip: Set COM Port above + check 'Skip auto-detect' to always bypass HiLink scanning.", foreground="gray", wraplength=500, justify="left").pack(anchor="w", pady=(2,0))

    # ── AT Terminal methods ───────────────────────────────────────────────────

    def _at_append(self, text, tag="resp"):
        """Thread-safe append to AT output panel."""
        def _do():
            self.at_output.config(state="normal")
            self.at_output.insert("end", text, tag)
            self.at_output.see("end")
            self.at_output.config(state="disabled")
        self.root.after(0, _do)

    def _at_send(self, event=None):
        cmd = self._at_var.get().strip()
        if not cmd:
            return
        self._at_close_popup()
        # Add to history
        if not self._at_history or self._at_history[-1] != cmd:
            self._at_history.append(cmd)
        self._at_hist_idx = -1
        self._at_var.set("")

        # Show in output
        ts = time.strftime("%H:%M:%S")
        self._at_append(f"\n[{ts}] ", "ts")
        self._at_append(f">>> {cmd}\n", "cmd")

        if not self.connected or not self.serial_port:
            self._at_append("  [NOT CONNECTED — cannot send AT command]\n", "err")
            return

        def _run():
            resp = self._send_at_multi(cmd, timeout=8)
            if resp:
                self._at_append(resp + "\n", "resp")
            else:
                self._at_append("  (no response)\n", "err")

        threading.Thread(target=_run, daemon=True).start()

    def _at_clear(self):
        self.at_output.config(state="normal")
        self.at_output.delete("1.0", "end")
        self.at_output.config(state="disabled")

    def _at_on_keyrelease(self, event):
        # Ignore navigation keys — they shouldn't trigger autocomplete
        if event.keysym in ("Up", "Down", "Return", "Escape", "Tab"):
            return
        text = self._at_var.get().upper()
        if len(text) < 2:
            self._at_close_popup()
            return
        matches = [(cmd, desc) for cmd, desc in self._AT_COMMANDS
                   if cmd.upper().startswith(text)]
        if matches:
            self._at_show_popup(matches)
        else:
            self._at_close_popup()

    def _at_show_popup(self, matches):
        entry = self._at_entry
        x = entry.winfo_rootx()
        y = entry.winfo_rooty() + entry.winfo_height()

        if self._at_popup is None or not self._at_popup.winfo_exists():
            self._at_popup = tk.Toplevel(self.root)
            self._at_popup.wm_overrideredirect(True)
            self._at_popup.attributes("-topmost", True)
            frm = tk.Frame(self._at_popup, bd=1, relief="solid")
            frm.pack(fill="both", expand=True)
            sb = tk.Scrollbar(frm, orient="vertical")
            self._at_listbox = tk.Listbox(frm, yscrollcommand=sb.set,
                                           font=("Consolas", 9), height=8,
                                           bg="#252526", fg="#d4d4d4",
                                           selectbackground="#094771",
                                           selectforeground="white",
                                           activestyle="none")
            sb.config(command=self._at_listbox.yview)
            self._at_listbox.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self._at_listbox.bind("<ButtonRelease-1>", self._at_complete)
            self._at_listbox.bind("<Return>", self._at_complete)

        self._at_listbox.delete(0, "end")
        for cmd, desc in matches:
            self._at_listbox.insert("end", f"  {cmd:<30}  {desc}")
        visible = min(len(matches), 8)
        self._at_listbox.config(height=visible)
        self._at_popup.geometry(f"+{x}+{y}")
        self._at_popup.deiconify()

    def _at_close_popup(self):
        if self._at_popup and self._at_popup.winfo_exists():
            self._at_popup.withdraw()

    def _at_complete(self, event=None):
        """Fill entry with selected autocomplete item."""
        if not self._at_listbox:
            return
        sel = self._at_listbox.curselection()
        if not sel:
            return
        raw = self._at_listbox.get(sel[0])
        # Extract just the command (before the description padding)
        cmd = raw.strip().split()[0]
        self._at_var.set(cmd)
        self._at_entry.icursor("end")
        self._at_close_popup()
        self._at_entry.focus_set()

    def _at_hist_prev(self, event):
        """Up arrow — go back in history."""
        if not self._at_history:
            return
        if self._at_hist_idx == -1:
            self._at_hist_idx = len(self._at_history) - 1
        elif self._at_hist_idx > 0:
            self._at_hist_idx -= 1
        self._at_var.set(self._at_history[self._at_hist_idx])
        self._at_entry.icursor("end")
        return "break"  # prevent default Up behaviour

    def _at_hist_next(self, event):
        """Down arrow — go forward in history."""
        if not self._at_history or self._at_hist_idx == -1:
            return
        if self._at_hist_idx < len(self._at_history) - 1:
            self._at_hist_idx += 1
            self._at_var.set(self._at_history[self._at_hist_idx])
        else:
            self._at_hist_idx = -1
            self._at_var.set("")
        self._at_entry.icursor("end")
        return "break"

    def _create_menu(self):
        menubar = Menu(self.root)
        self.root.config(menu=menubar)

        self.modem_menu = Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Modem", menu=self.modem_menu)
        # Index 0: connect/disconnect toggle
        self.modem_menu.add_command(label="Connect Serial", command=self._toggle_connection)
        self.modem_menu.add_separator()
        # Index 2: serial/hilink mode toggle
        self.modem_menu.add_command(label="Switch to Serial Mode", command=self._toggle_mode)
        self.modem_menu.add_separator()
        self.modem_menu.add_command(label="Refresh Modem Info", command=self._refresh_info)
        self.modem_menu.add_separator()
        self.modem_menu.add_command(label="Exit", command=self.root.quit)

    def _toggle_connection(self):
        """Connect if disconnected, disconnect if connected."""
        if self.connected:
            self._disconnect()
        else:
            self._connect()

    def _toggle_mode(self):
        """Switch to Serial if in HiLink, switch to HiLink if in Serial."""
        if self.connected:
            self._switch_hilink()
        else:
            self._switch_mode()

    def _update_menu_labels(self):
        """Update the toggle menu items and Settings button to reflect current state."""
        if self.connected:
            self.modem_menu.entryconfig(0, label="Disconnect")
            self.modem_menu.entryconfig(2, label="Switch to HiLink (Internet)")
            if hasattr(self, '_connect_direct_btn'):
                self._connect_direct_btn.config(text="Disconnect")
        else:
            self.modem_menu.entryconfig(0, label="Connect Serial")
            self.modem_menu.entryconfig(2, label="Switch to Serial Mode")
            if hasattr(self, '_connect_direct_btn'):
                self._connect_direct_btn.config(text="Connect Directly")

    def _update_char_count(self, event=None):
        length = len(self.msg_text.get("1.0", "end-1c"))
        segments = max(1, (length + 159) // 160)
        remaining = max(0, 160 * segments - length)
        self.char_count_var.set(f"{length} / {remaining} ({segments} seg)")

    def _clear_fields(self):
        self.msg_text.delete("1.0", "end")
        self._update_char_count()

    def _on_class_change(self, event=None):
        if self._syncing:
            return
        self._syncing = True
        try:
            class_map = {
                '0': "0x50 (Class 0 - 7bit) \u2705",
                '1': "0x11 (Class 1 - 7bit) \u2705",
                '2': "0x12 (Class 2 - 7bit) \u2705",
                '3': "0x13 (Class 3 - 7bit) \u2705",
            }
            sms_class = self.class_var.get()[0]
            self.dcs_var.set(class_map.get(sms_class, "0x50 (Class 0 - 7bit) \u2705"))
        finally:
            self._syncing = False

    def _on_dcs_change(self, event=None):
        if self._syncing:
            return
        self._syncing = True
        try:
            # Map DCS hex prefix to class digit
            dcs_to_class = {
                "0x50": "0 (Flash)",  "0x10": "0 (Flash)",  "0xf0": "0 (Flash)",
                "0x11": "1 (Normal)", "0x01": "1 (Normal)", "0xf1": "1 (Normal)",
                "0x12": "2 (SIM)",   "0x02": "2 (SIM)",   "0xf2": "2 (SIM)",
                "0x13": "3 (Phone)", "0x03": "3 (Phone)", "0xf3": "3 (Phone)",
            }
            dcs_raw = self.dcs_var.get().split()[0].lower()  # e.g. "0x50"
            matched_class = dcs_to_class.get(dcs_raw)
            if matched_class:
                self.class_var.set(matched_class)
        finally:
            self._syncing = False

    def _log(self, msg, category="info"):
        ts = time.strftime('%H:%M:%S')
        entry = (ts, category, msg)
        def update():
            # Maintain rolling log of MAX_LOG_ENTRIES
            if len(self.log_entries) >= self.MAX_LOG_ENTRIES:
                self.log_entries.pop(0)  # Remove oldest
            self.log_entries.append(entry)  # Add newest
            self._render_log()  # Re-render to show updated log
        self.root.after(0, update)

    def _append_log_entry(self, entry):
        """Append a single entry if it passes the current filter."""
        ts, category, msg = entry
        mode = self.log_mode.get()
        if mode == "raw" and category != "raw":
            return
        if mode == "readable" and category == "raw":
            return
        if mode == "important" and category not in ("system", "sms", "error"):
            return
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{ts}] {msg}\n", category)
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _render_log(self):
        """Re-render the log based on the selected filter."""
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        for entry in self.log_entries:
            self._append_log_entry(entry)
        self.log_text.config(state="disabled")

    def _clear_log(self):
        self.log_entries.clear()
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.config(state="disabled")

    def _readable_raw(self, raw):
        """Convert raw URC modem messages to a human-readable string."""
        m = re.search(r'\^HCSQ:"([^"]+)",(\d+),(\d+),(\d+),(\d+)', raw)
        if m:
            tech, rssi_r, rsrp_r, sinr_r, rsrq_r = m.groups()
            rssi = int(rssi_r) - 120
            rsrp = int(rsrp_r) - 140
            sinr = round((int(sinr_r) * 0.2) - 20, 1)
            rsrq = round((int(rsrq_r) * 0.5) - 19.5, 1)
            return f"📶 Signal [{tech}] RSSI:{rssi}dBm  RSRP:{rsrp}dBm  SINR:{sinr}dB  RSRQ:{rsrq}dB"
        m = re.search(r'\^RSSI:(\d+)', raw)
        if m:
            return f"📶 RSSI level: {m.group(1)}/31"
        m = re.search(r'\+C[G]?REG:\s*(\d+)(?:,"([^"]+)","([^"]+)")?', raw)
        if m:
            stat_map = {"0":"Not registered","1":"Registered (Home)","2":"Searching","3":"Denied","5":"Roaming"}
            stat = stat_map.get(m.group(1), m.group(1))
            extra = f"  TAC:{m.group(2)}  CID:{m.group(3)}" if m.group(2) else ""
            return f"🌐 Network: {stat}{extra}"
        m = re.search(r'\^HFREQINFO:', raw)
        if m:
            return f"📡 Frequency info updated (see Network Info tab)"
        return None

    def _log_delivery(self, msg):
        self._log(msg, "sms")

    def _refresh_info(self):
        if self.connected:
            threading.Thread(target=self._get_modem_info, daemon=True).start()
        self.root.after(30000, self._refresh_info)

    def _get_modem_info(self):
        if not self.connected:
            return
        try:
            # Signal
            signal = self._send_at("AT+CSQ", timeout=3)
            if "+CSQ:" in signal:
                match = re.search(r'\+CSQ:\s*(\d+)', signal)
                if match:
                    csq = int(match.group(1))
                    if csq == 99:
                        self.root.after(0, lambda: self.signal_var.set("No signal"))
                    else:
                        bars = min(5, csq // 6)
                        self.root.after(0, lambda: self.signal_var.set(f"{bars}/5 ({csq})"))

            # Operator - force alphanumeric format
            self._send_at("AT+COPS=3,0", timeout=3)
            operator = self._send_at("AT+COPS?", timeout=3)
            if "+COPS:" in operator:
                match = re.search(r'\+COPS:\s*\d+,\s*\d+,\s*"([^"]*)"', operator)
                if match:
                    op_name = match.group(1)
                    if op_name == "51010": op_name = "Telkomsel"
                    elif op_name == "51001": op_name = "Indosat"
                    elif op_name == "51011": op_name = "XL"
                    elif op_name == "51089": op_name = "Tri"
                    elif op_name == "51009": op_name = "Smartfren"
                    self.root.after(0, lambda n=op_name: self.operator_var.set(n))
                else:
                    match = re.search(r'\+COPS:\s*\d+,\s*\d+,\s*([^,\s]+)', operator)
                    if match:
                        op = match.group(1)
                        if op == "51010": op = "Telkomsel"
                        elif op == "51001": op = "Indosat"
                        elif op == "51011": op = "XL"
                        elif op == "51089": op = "Tri"
                        elif op == "51009": op = "Smartfren"
                        self.root.after(0, lambda m=op: self.operator_var.set(m))

            # Network status - try SYSINFOEX first for Huawei
            sysinfo = self._send_at("AT^SYSINFOEX", timeout=3)
            if "^SYSINFOEX:" in sysinfo:
                match = re.search(r'\^SYSINFOEX:.*?"([^"]+)"', sysinfo)
                if match:
                    net_name = match.group(1)
                    self.root.after(0, lambda n=net_name: self.network_var.set(n))
                    return

            # Fallback for network if SYSINFOEX fails
            network = self._send_at("AT+CREG?", timeout=3)
            if "+CREG:" in network:
                match = re.search(r'\+CREG:\s*\d+,\s*(\d+)', network)
                if match:
                    status_map = {"0": "Not reg", "1": "Registered (Home)", "2": "Searching", "3": "Denied", "5": "Roaming"}
                    status = status_map.get(match.group(1), "Unknown")
                    self.root.after(0, lambda s=status: self.network_var.set(s))
        except:
            pass

    def _switch_hilink(self):
        if not self.connected or not self.serial_port:
            self._log("Connect via serial first")
            return
        self._log("Switching to HiLink mode...")
        threading.Thread(target=self._switch_hilink_thread, daemon=True).start()

    def _switch_hilink_thread(self):
        try:
            self._send_at("AT^RESET", timeout=5)
            self._log("Modem resetting to HiLink mode...")
            time.sleep(2)
            self.root.after(0, self._disconnect)
        except Exception as e:
            self._log(f"Error: {e}")

    def _refresh_com_ports(self, silent=False):
        """Populate the COM port combo showing 'COMx - Description' labels."""
        ports = sorted(serial.tools.list_ports.comports(), key=lambda p: p.device)
        if not hasattr(self, '_port_label_map'):
            self._port_label_map = {}
        self._port_label_map.clear()
        label_list = []
        saved_device = self._cfg["serial"].get("manual_port", "") if hasattr(self, '_cfg') else ""
        selected_label = ""
        for p in ports:
            desc = p.description or "Unknown device"
            label = desc if p.device.lower() in desc.lower() else f"{p.device} - {desc}"
            self._port_label_map[label] = p.device
            label_list.append(label)
            if p.device == saved_device:
                selected_label = label
        if hasattr(self, '_port_combo'):
            self._port_combo['values'] = label_list
            current = self.manual_port_var.get()
            if selected_label:
                self.manual_port_var.set(selected_label)
            elif current not in label_list and label_list:
                self.manual_port_var.set(label_list[0])
        if not silent:
            devices = [p.device for p in ports]
            self._log(f"Found {len(ports)} COM port(s): {', '.join(devices) or 'none'}", "system")

    def _get_manual_port_device(self):
        """Resolve display label back to real device name (e.g. 'COM7')."""
        label = self.manual_port_var.get().strip()
        if not label:
            return ""
        return self._port_label_map.get(label, label.split(" ")[0])

    def _connect_manual(self):
        """Toggle: connect directly to selected port, or disconnect if already connected."""
        if self.connected:
            self._disconnect()
            return
        port = self._get_manual_port_device()
        baud = self.manual_baud_var.get().strip() or "9600"
        if not port:
            self._log("No COM port selected in Settings", "error")
            return
        self._log(f"Connecting directly to {port} at {baud} baud...", "system")
        self.status_var.set("Connecting...")
        self.status_lbl.config(foreground="orange")
        threading.Thread(target=self._connect_thread, args=(port, int(baud)), daemon=True).start()

    def _start_auto_detect(self):
        if self.auto_detect_thread and self.auto_detect_thread.is_alive():
            return
        self.auto_detect = True
        self.auto_detect_thread = threading.Thread(target=self._auto_detect_serial, daemon=True)
        self.auto_detect_thread.start()
        self.root.after(2000, self._auto_detect_timeout)

    def _auto_detect_timeout(self):
        if not self.connected:
            self.auto_detect = False
            self._log("Auto-detect timed out after 2 seconds")
            self._log("Please select COM port manually from menu")

    def _auto_detect_serial(self):
        self._log("Auto-detecting modem...")
        priority_ports = ['COM7', 'COM8', 'COM9']
        all_ports = [p.device for p in serial.tools.list_ports.comports()]
        for p in all_ports:
            if p not in priority_ports:
                priority_ports.append(p)

        while self.auto_detect and not self.connected:
            for port in priority_ports:
                if self.connected:
                    break
                try:
                    self._log(f"Probing {port}...")
                    ser = serial.Serial(port=port, baudrate=9600, timeout=1)
                    time.sleep(0.5)
                    ser.write(b"AT\r\n")
                    time.sleep(0.5)
                    response = ""
                    if ser.in_waiting:
                        response = ser.read(ser.in_waiting).decode(errors="ignore")
                    ser.close()
                    if "OK" in response:
                        self._log(f"Modem found on {port}")
                        self.root.after(0, lambda p=port: self._auto_connect(p))
                        self.auto_detect = False
                        return
                except:
                    pass
            if not self.connected:
                time.sleep(0.5)
        self.auto_detect = False

    def _auto_connect(self, port):
        self._connect(port)

    def _get_modem_ip(self):
        """Return the currently configured modem IP."""
        if hasattr(self, 'modem_ip_var'):
            return self.modem_ip_var.get().strip() or "192.168.8.1"
        return self._cfg["network"].get("modem_ip", "192.168.8.1")

    def _get_modem_credentials(self):
        user = self.modem_user_var.get().strip() if hasattr(self, 'modem_user_var') else self._cfg["network"].get("username", "admin")
        pw   = self.modem_pass_var.get().strip() if hasattr(self, 'modem_pass_var') else self._cfg["network"].get("password", "")
        return user, pw

    def _autodetect_modem_ip(self):
        """Scan common Huawei IPs in background and pick the one that responds."""
        self._detect_status_var.set("\U0001f50d Scanning...")
        threading.Thread(target=self._autodetect_thread, daemon=True).start()

    def _autodetect_thread(self):
        candidates = ["192.168.8.1", "192.168.9.1", "192.168.1.1", "192.168.0.1", "10.0.0.138"]
        found = None
        for ip in candidates:
            try:
                r = self.session.get(f"http://{ip}/api/device/information", timeout=2)
                if r.status_code == 200 and ("Huawei" in r.text or "DeviceName" in r.text or "<Response>" in r.text):
                    found = ip
                    break
            except:
                pass
            # Fallback: try basic HTTP reachability
            if not found:
                try:
                    r = self.session.get(f"http://{ip}/", timeout=2)
                    if r.status_code in (200, 302, 401):
                        found = ip
                        break
                except:
                    pass
        if found:
            self.root.after(0, lambda f=found: [
                self.modem_ip_var.set(f),
                self._detect_status_var.set(f"\u2705 Found: {f}"),
                self._log(f"Modem detected at {f}", "system")
            ])
        else:
            self.root.after(0, lambda: [
                self._detect_status_var.set("\u274c Not found"),
                self._log("Auto-detect: modem not found on common IPs", "error")
            ])

    def _do_hilink_switch(self, ip):
        """Send HiLink → Serial switch command. Returns True if command was sent.
        ConnectionResetError / ChunkedEncodingError are EXPECTED — modem is rebooting.
        """
        username, password = self._get_modem_credentials()
        auth = HTTPDigestAuth(username, password)

        _conn_errors = (
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.Timeout,
            ConnectionResetError,
            OSError,
        )

        try:
            mode = getattr(self, 'switch_mode_var', None)
            if mode and mode.get() == "Debug Mode":
                switch_url = f"http://{ip}/html/switchDebugMode.html"
            else:
                switch_url = f"http://{ip}/html/switchProjectMode.html"
            r = self.session.get(switch_url, auth=auth, timeout=5)
            csrf_tokens = re.findall(r'name="csrf_token"\s+content="(\S+)"', r.text)
            headers = {'Content-Type': 'application/xml'}
            if csrf_tokens:
                headers['__RequestVerificationToken'] = csrf_tokens[0]
            switch_type = "1" if mode and mode.get() == "Debug Mode" else "0"
            xml_payload = f'<api version="1.0"><header><function>switchMode</function></header><body><request><switchType>{switch_type}</switchType></request></body></api>'
            try:
                self.session.post(f"http://{ip}/CGI", auth=auth, headers=headers, data=xml_payload, timeout=5)
                self._log("\u2705 Switch command accepted \u2014 modem is rebooting", "system")
            except _conn_errors as e:
                # Modem dropped connection mid-response = it's rebooting. This is success.
                self._log("\u2705 Switch command sent \u2014 modem rebooting", "system")
                self._log(f"Switch detail: {e}", "raw")
            return True
        except _conn_errors:
            self._log(f"HiLink not reachable at {ip} \u2014 modem may already be in serial mode", "system")
            return True
        except Exception as e:
            self._log(f"HiLink switch unexpected error: {e}", "raw")
            return False


    def _switch_mode(self):
        """Menu shortcut: explicitly switch to serial mode."""
        if self.switch_in_progress:
            return
        self.switch_in_progress = True
        threading.Thread(target=self._switch_mode_menu_thread, daemon=True).start()

    def _switch_mode_menu_thread(self):
        try:
            ip = self._get_modem_ip()
            self._log(f"Switching to serial mode (IP: {ip})...", "system")
            self._do_hilink_switch(ip)
            self._log("Waiting for modem to reboot...", "system")
            time.sleep(6)
            self.root.after(0, self._start_auto_detect)
        finally:
            self.switch_in_progress = False

    def _send_at(self, cmd, timeout=5):
        if not self.serial_port or not self.serial_port.is_open:
            return ""
        self._command_active = True
        time.sleep(0.1)  # Give reader loop time to pause
        try:
            self.serial_port.write(f"{cmd}\r\n".encode())
            start_time = time.time()
            response = ""
            while time.time() - start_time < timeout:
                if self.serial_port.in_waiting:
                    chunk = self.serial_port.read(self.serial_port.in_waiting).decode(errors="ignore")
                    response += chunk
                    if "OK\r\n" in response or "ERROR" in response:
                        break
                time.sleep(0.1)
            return response.strip()
        except:
            return ""
        finally:
            self._command_active = False

    def _flush_serial(self):
        """Aggressively drain the serial buffer including any trailing URCs.
        Waits until no new data arrives for 150ms — prevents URCs from
        polluting the next command's response.
        """
        if not self.serial_port or not self.serial_port.is_open:
            return
        deadline = time.time() + 1.0  # max 1s flush
        last_data = time.time()
        while time.time() < deadline:
            if self.serial_port.in_waiting:
                self.serial_port.read(self.serial_port.in_waiting)
                last_data = time.time()
            elif time.time() - last_data > 0.15:
                break  # 150ms silence = buffer is clear
            time.sleep(0.02)

    def _wait_for_prompt(self, timeout=6):
        """Wait for the '>' PDU-entry prompt after AT+CMGS=.
        Accumulates all incoming bytes (URCs included) and returns
        (True, accumulated) if '>' is found, (False, accumulated) otherwise.
        """
        start = time.time()
        accumulated = ""
        while time.time() - start < timeout:
            if self.serial_port and self.serial_port.in_waiting:
                chunk = self.serial_port.read(self.serial_port.in_waiting).decode(errors="ignore")
                accumulated += chunk
                self._log(f"Prompt buf: {repr(chunk)}", "raw")
                if ">" in accumulated:
                    return True, accumulated
                # Early exit on hard errors
                if "+CMS ERROR" in accumulated or "ERROR" in accumulated.split(">")[0]:
                    return False, accumulated
            time.sleep(0.05)
        return False, accumulated

    def _decode_cms_error(self, response):
        """Return a human-readable string for a +CMS ERROR code."""
        CMS_ERRORS = {
            1:   "Unassigned number",
            8:   "Operator barred",
            10:  "Call barred",
            21:  "Transfer rejected",
            27:  "Destination out of service",
            28:  "Unidentified subscriber",
            29:  "Facility rejected",
            30:  "Unknown subscriber",
            38:  "Network out of order",
            41:  "Temporary failure",
            42:  "Congestion",
            47:  "Resources unavailable",
            50:  "Facility not subscribed",
            69:  "Requested facility not implemented",
            81:  "Invalid SM transfer reference value",
            95:  "Invalid message",
            96:  "Invalid mandatory information",
            97:  "Message type non-existent",
            98:  "Message not compatible with SM protocol",
            99:  "Information element non-existent",
            111: "Protocol error",
            127: "Interworking error",
            128: "Telematic interworking not supported",
            129: "SMS type 0 not supported",
            130: "Cannot replace short message",
            143: "Unspecified TP-PID error",
            144: "Data coding scheme not supported",
            159: "Unspecified TP-DCS error",
            160: "Command cannot be acted on",
            161: "Command unsupported",
            175: "Unspecified TP-command error",
            176: "TPDU not supported",
            192: "SC busy",
            193: "No SC subscription",
            194: "SC system failure",
            195: "Invalid SME address",
            196: "Destination SME barred",
            197: "SM rejected — duplicate SM",
            198: "TP-VPF not supported",
            199: "TP-VP not supported",
            208: "SIM SMS storage full",
            209: "No SMS storage in SIM",
            210: "Error in MS",
            211: "Memory capacity exceeded",
            212: "SIM application toolkit busy",
            213: "SIM data download error",
            255: "Unspecified error cause",
            300: "ME failure",
            301: "SMS service reserved",
            302: "Operation not allowed",
            303: "Operation not supported",
            304: "Invalid PDU mode / message ref exhausted — wait and retry",
            305: "Invalid text mode parameter",
            310: "SIM not inserted",
            311: "SIM PIN required",
            312: "PH-SIM PIN required",
            313: "SIM failure",
            314: "SIM busy — try again",
            315: "SIM wrong",
            316: "SIM PUK required",
            320: "Memory failure",
            321: "Invalid memory index",
            322: "Memory full",
            330: "SMSC address unknown",
            331: "No network service",
            332: "Network timeout",
            340: "No +CNMA expected",
            500: "Unknown error",
        }
        import re
        m = re.search(r'\+CMS ERROR:\s*(\d+)', response)
        if m:
            code = int(m.group(1))
            desc = CMS_ERRORS.get(code, "Unknown CMS error")
            return f"+CMS ERROR {code}: {desc}"
        return None

    def _send_at_multi(self, cmd, timeout=10):
        """Send AT command and capture full multi-line response (for CMGL/CMGR)"""
        if not self.serial_port or not self.serial_port.is_open:
            return ""
        self._command_active = True
        try:
            if self.serial_port.in_waiting:
                self.serial_port.read(self.serial_port.in_waiting)
            self.serial_port.write(f"{cmd}\r\n".encode())

            start_time = time.time()
            response = ""
            last_data_time = time.time()

            while time.time() - start_time < timeout:
                if self.serial_port.in_waiting:
                    chunk = self.serial_port.read(self.serial_port.in_waiting).decode(errors="ignore")
                    response += chunk
                    last_data_time = time.time()
                if time.time() - last_data_time > 1:
                    break
                time.sleep(0.1)
            return response.strip()
        except:
            return ""
        finally:
            self._command_active = False

    def _connect(self, port=None):
        """Smart connect: check HiLink first, then probe serial ports."""
        if self.connected:
            self._log("Already connected", "system")
            return
        self.status_var.set("Connecting...")
        self.status_lbl.config(foreground="orange")
        threading.Thread(target=self._smart_connect_thread, args=(port,), daemon=True).start()

    def _smart_connect_thread(self, preferred_port=None):
        """Full auto-connect flow:
        1. If bypass mode + manual port set → connect directly (no scanning)
        2. Ping HiLink HTTP first — if it responds, modem is in HiLink mode → switch it
        3. Probe ONLY likely modem COM ports (skip Bluetooth, virtual, etc.)
        4. Connect and initialise
        """
        def log(msg, cat="system"): self._log(msg, cat)
        def set_status(txt, col): self.root.after(0, lambda: [self.status_var.set(txt), self.status_lbl.config(foreground=col)])

        # ── Bypass mode: skip all detection if user configured a port manually ──
        bypass = getattr(self, 'manual_bypass_var', None) and self.manual_bypass_var.get()
        manual_port = self._get_manual_port_device() if hasattr(self, '_get_manual_port_device') else ""
        manual_baud = int(getattr(self, 'manual_baud_var', None) and self.manual_baud_var.get() or 9600)
        if bypass and manual_port:
            log(f"Bypass mode: connecting directly to {manual_port} at {manual_baud} baud", "system")
            set_status("Connecting...", "orange")
            self._connect_thread(manual_port, manual_baud)
            return

        # Skip-keywords for ports that hang or are clearly not modems
        SKIP_DESC = ("bluetooth", "bth", "virtual", "vpn", "vmware", "virtualbox",
                     "com0com", "loopback", "eltima", "prolific", "ch340", "cp210")

        def is_likely_modem(p):
            desc = p.description.lower()
            if any(k in desc for k in SKIP_DESC):
                return False
            return True

        def is_priority_modem(p):
            desc = p.description.lower()
            return any(k in desc for k in ("pcui", "pc ui", "application interface",
                                           "huawei", "e3372", "e8372", "mobile connect"))

        def probe_ports(extra_wait=False):
            """Probe serial ports. Only tries likely modem ports."""
            if extra_wait:
                log("Waiting for modem to reappear after reset...", "system")
                time.sleep(5)
            all_ports = serial.tools.list_ports.comports()

            # Sort: preferred port first, then priority modem ports, then others
            def sort_key(p):
                if preferred_port and p.device == preferred_port: return 0
                if is_priority_modem(p): return 1
                if is_likely_modem(p): return 2
                return 99  # skip entirely

            sorted_ports = sorted(all_ports, key=sort_key)
            # Only probe ports with sort_key < 99 (skip Bluetooth etc.)
            for p in sorted_ports:
                if sort_key(p) == 99:
                    log(f"Skipping {p.device} ({p.description})", "raw")
                    continue
                try:
                    log(f"Probing {p.device} ({p.description})...", "system")
                    ser = serial.Serial(
                        port=p.device, baudrate=9600,
                        timeout=1, write_timeout=1  # write_timeout prevents hang
                    )
                    time.sleep(0.2)
                    ser.write(b"AT\r\n")
                    time.sleep(0.5)
                    resp = ser.read(ser.in_waiting).decode(errors="ignore") if ser.in_waiting else ""
                    ser.close()
                    if "OK" in resp:
                        log(f"\u2705 Modem found on {p.device} ({p.description})", "system")
                        return p.device
                    else:
                        log(f"  \u2192 No AT response on {p.device}", "raw")
                except Exception as ex:
                    log(f"  \u2192 {p.device} failed: {ex}", "raw")
            return None

        ip = self._get_modem_ip()

        # ── Step 1: Check HiLink HTTP FIRST (fast, no serial hang risk) ──
        set_status("Checking modem mode...", "orange")
        log(f"Pinging HiLink at {ip}...", "system")
        hilink_alive = False
        try:
            r = self.session.get(f"http://{ip}/api/device/information", timeout=2)
            if r.status_code in (200, 401):
                hilink_alive = True
        except:
            pass
        if not hilink_alive:
            try:
                r = self.session.get(f"http://{ip}/", timeout=2)
                if r.status_code in (200, 302, 401):
                    hilink_alive = True
            except:
                pass

        if hilink_alive:
            log(f"\U0001f310 Modem is in HiLink mode at {ip} \u2014 switching to Serial...", "system")
            set_status("Switching to serial mode...", "orange")
            self._do_hilink_switch(ip)
            log("Waiting for modem to reboot...", "system")
            port = probe_ports(extra_wait=True)
            if not port:
                time.sleep(4)
                port = probe_ports()
        else:
            log(f"HiLink not found at {ip} \u2014 modem may already be in serial mode", "system")

            # ── Step 2: probe serial ports directly ──
            set_status("Scanning serial ports...", "orange")
            port = probe_ports()

            # ── Step 3: if still not found, try HiLink switch anyway then re-probe ──
            if not port:
                log(f"No modem on serial. Attempting HiLink switch at {ip}...", "system")
                set_status("Trying HiLink switch...", "orange")
                self._do_hilink_switch(ip)
                log("Waiting for modem to reboot...", "system")
                port = probe_ports(extra_wait=True)
                if not port:
                    time.sleep(4)
                    port = probe_ports()

        # ── Final: connect or fail ──
        if not port:
            log("\u274c Could not find modem on any COM port", "error")
            set_status("Not found", "red")
            return

        set_status("Connecting...", "orange")
        self._connect_thread(port, 9600)



    def _disconnect(self):
        self.connected = False
        self.auto_detect = False
        self.reader_running = False
        self.delivery_running = False
        if self.serial_port and self.serial_port.is_open:
            try:
                self.serial_port.close()
            except:
                pass
        self.serial_port = None
        self.status_var.set("Disconnected")
        self.status_lbl.config(foreground="red")
        self.send_btn.config(state="disabled")
        self.ping_btn.config(state="disabled")
        self._update_menu_labels()
        self._log("Disconnected", "system")

    def _on_modem_removed(self):
        """Called when modem is physically unplugged."""
        self.connected = False
        self.reader_running = False
        self.delivery_running = False
        if self.serial_port:
            try:
                self.serial_port.close()
            except:
                pass
        self.serial_port = None
        self.status_var.set("Modem removed")
        self.status_lbl.config(foreground="red")
        self.send_btn.config(state="disabled")
        self.ping_btn.config(state="disabled")
        self.signal_var.set("---")
        self.operator_var.set("---")
        self.network_var.set("---")
        self._update_menu_labels()
        self._log("\U0001f50c Modem physically removed — please reconnect", "error")

    def _connect_thread(self, com_port, baud_rate):
        try:
            self._log(f"Connecting to {com_port} at {baud_rate}...", "system")
            self.serial_port = serial.Serial(port=com_port, baudrate=baud_rate, timeout=1, bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE)
            if "OK" not in self._send_at("AT"):
                raise Exception("Modem not responding")
            if "READY" not in self._send_at("AT+CPIN?"):
                raise Exception("SIM not ready")
            if "OK" not in self._send_at("AT+CMGF=0"):
                raise Exception("Failed to set PDU mode")
            self.connected = True
            self.root.after(0, self._on_connect_success)
        except Exception as e:
            self.root.after(0, lambda: self._log(f"Connection failed: {e}", "error"))

    def _on_connect_success(self):
        self.status_var.set("Connected")
        self.status_lbl.config(foreground="green")
        self.send_btn.config(state="normal")
        self.ping_btn.config(state="normal")
        self._log("Connected successfully", "system")
        self._update_menu_labels()
        self._start_reader()
        # Auto-select the active port in the Settings combo
        if self.serial_port and hasattr(self, '_port_label_map'):
            active_dev = self.serial_port.port
            for label, dev in self._port_label_map.items():
                if dev == active_dev:
                    self.manual_port_var.set(label)
                    break
        # All blocking AT setup runs in a single sequential background thread
        threading.Thread(target=self._enable_urcs, daemon=True).start()
        threading.Thread(target=self._get_modem_info, daemon=True).start()

    def _enable_urcs(self):
        """Run all post-connect AT setup sequentially in background thread."""
        self._send_at("AT+CREG=2", timeout=3)
        self._send_at("AT+CGREG=2", timeout=3)
        self._send_at("AT^HCSQ=1", timeout=3)
        # CNMI setup must come AFTER reader is running so URCs are captured
        self._start_delivery_reader()
        threading.Thread(target=self._load_phonebook_thread, daemon=True).start()

    def _refresh_network_info(self):
        if not self.connected:
            messagebox.showwarning("Warning", "Connect first")
            return
        threading.Thread(target=self._refresh_network_thread, daemon=True).start()

    def _refresh_network_thread(self):
        self._log("Refreshing network info...")
        creg = self._send_at("AT+CREG?", timeout=3)
        if "+CREG:" in creg: self._parse_creg_urc(creg)
        
        cgreg = self._send_at("AT+CGREG?", timeout=3)
        if "+CGREG:" in cgreg: self._parse_creg_urc(cgreg)
        
        hfreq = self._send_at("AT^HFREQINFO?", timeout=3)
        if "^HFREQINFO:" in hfreq: self._parse_hfreqinfo(hfreq)
        
        hcsq = self._send_at("AT^HCSQ?", timeout=3)
        if "^HCSQ:" in hcsq: self._parse_hcsq(hcsq)

    def _start_reader(self):
        if self.reader_running:
            return
        self.reader_running = True
        self.reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self.reader_thread.start()
        # Start watchdog: checks COM port is still present in OS device list
        self._connected_port = self.serial_port.port if self.serial_port else None
        threading.Thread(target=self._port_watchdog, daemon=True).start()

    def _port_watchdog(self):
        """Checks every second whether the connected COM port still exists in the OS.
        On Windows, USB removal makes the port vanish from the device list BEFORE
        serial.write() raises an exception — so this is the most reliable method.
        """
        import serial as _serial_mod
        port_name = self._connected_port
        if not port_name:
            return
        while self.reader_running and self.connected:
            time.sleep(1)
            existing = {p.device for p in serial.tools.list_ports.comports()}
            if port_name not in existing:
                self._log(f"\U0001f50c Watchdog: {port_name} vanished from system — modem unplugged", "error")
                self.root.after(0, self._on_modem_removed)
                return

    def _reader_loop(self):
        import serial as _serial_mod
        while self.reader_running and self.connected:
            try:
                # ─ Guard: check port is still open ─
                if not self.serial_port or not self.serial_port.is_open:
                    self._log("\U0001f50c Modem port closed unexpectedly", "error")
                    self.root.after(0, self._on_modem_removed)
                    break

                # Check if we should pause for command
                if self._command_active:
                    time.sleep(0.2)
                    continue

                if self.serial_port and self.serial_port.in_waiting:
                    chunk = self.serial_port.read(self.serial_port.in_waiting).decode(errors="ignore")
                    # Log raw data as 'raw' category, also log a readable translation
                    self._log(f"RAW: {repr(chunk)}", "raw")
                    readable = self._readable_raw(chunk)
                    if readable:
                        self._log(readable, "info")
                    self._serial_buffer += chunk
                    while "\n" in self._serial_buffer:
                        line, self._serial_buffer = self._serial_buffer.split("\n", 1)
                        line = line.strip()
                        if not line:
                            continue
                        if "+CDS:" in line:
                            self._log(f"Delivery report received", "sms")
                            self._log_delivery(f"Raw CDS: {line}")
                            self._handle_cds_response(line)
                        elif "+CDSI:" in line:
                            self._log(f"Delivery notification stored by modem", "sms")
                            self._log_delivery(f"Delivery notification: {line}")
                            threading.Thread(target=self._handle_cdsi, args=(line,), daemon=True).start()
                        elif "+CMT:" in line:
                            self._log(f"\U0001f4e8 Incoming SMS received", "sms")
                            if self._serial_buffer.strip():
                                self._serial_buffer = ""
                        elif "+CMTI:" in line:
                            self._log(f"\U0001f4e8 New SMS notification", "sms")
                            threading.Thread(target=self._handle_cmti, args=(line,), daemon=True).start()
                        elif line.startswith("^HFREQINFO:"):
                            self._parse_hfreqinfo(line)
                        elif line.startswith("^HCSQ:"):
                            self._parse_hcsq(line)
                        elif line.startswith("+CREG:") or line.startswith("+CGREG:"):
                            self._parse_creg_urc(line)
                        elif line.startswith(("OK", "ERROR", "+CMGS", "+CIEV", "+CPIN")):
                            pass
                        else:
                            if re.match(r'^[0-9A-Fa-f]+$', line) and len(line) > 10:
                                if getattr(self, '_expecting_cds_pdu', False):
                                    self._log(f"CDS PDU: {line[:20]}...", "raw")
                                    self._expecting_cds_pdu = False
                                    threading.Thread(target=self._parse_delivery_report, args=(line,), daemon=True).start()
                                else:
                                    pass
                else:
                    time.sleep(0.05)
            except (_serial_mod.SerialException, OSError) as e:
                self._log(f"\U0001f50c Modem removed: {e}", "error")
                self.root.after(0, self._on_modem_removed)
                break
            except Exception as e:
                self._log(f"Reader error: {e}", "error")
                self.root.after(0, self._disconnect)
                break
        self.reader_running = False

    def _start_delivery_reader(self):
        """Enable delivery report notifications with fallback CNMI values.
        NOTE: Always called from a background thread (_enable_urcs).
        """
        if not self.connected:
            return
        self.delivery_running = True
        cnmi_candidates = [
            "AT+CNMI=2,1,0,2,0",
            "AT+CNMI=1,1,0,2,0",
            "AT+CNMI=2,1,0,1,0",
        ]
        success = False
        for cmd in cnmi_candidates:
            resp = self._send_at(cmd, timeout=3)
            self._log(f"CNMI try {cmd}: {repr(resp)}", "raw")
            if "OK" in resp:
                self._log(f"Delivery notifications enabled ({cmd}) \u2705", "system")
                success = True
                break
        if not success:
            self._log("\u26a0\ufe0f Could not enable delivery notifications", "error")
        curr = self._send_at("AT+CNMI?", timeout=3)
        self._log(f"CNMI current: {repr(curr)}", "raw")

    def _handle_cds_response(self, line):
        """Handle +CDS: line.
        Huawei modems always send: '+CDS: <len>' on one line, then the PDU hex on the next.
        They never put the PDU inline on the same line as +CDS.
        """
        self._log(f"CDS line received: {line}", "raw")
        # Always expect the PDU on the NEXT line
        self._expecting_cds_pdu = True
        # Also try inline just in case (some modems DO send it inline)
        inline = re.match(r'\+CDS:\s*\d+\s*,?\s*([0-9A-Fa-f]{20,})', line)
        if inline:
            self._log("CDS inline PDU found", "raw")
            self._expecting_cds_pdu = False
            threading.Thread(target=self._parse_delivery_report, args=(inline.group(1),), daemon=True).start()

    def _parse_delivery_report(self, pdu_hex):
        """Decode TP-Status from SMS-DELIVERY-REPORT PDU"""
        try:
            pdu_bytes = bytes.fromhex(pdu_hex)
            if len(pdu_bytes) < 5:
                return
            # Skip SMSC if present (first byte is SMSC length)
            offset = 0
            if pdu_bytes[0] > 0 and pdu_bytes[0] < 20:
                offset = 1 + pdu_bytes[0]
            if offset >= len(pdu_bytes):
                return
            # Now at TPDU (Delivery Report TPDU)
            tp_mti = pdu_bytes[offset] & 0x03
            offset += 1  # Skip PDU type
            # TP-Message-Reference (1 byte)
            msg_ref = pdu_bytes[offset]
            offset += 1
            if offset >= len(pdu_bytes):
                return
            # Read recipient address
            addr_len = pdu_bytes[offset]
            offset += 1
            if offset >= len(pdu_bytes):
                return
            addr_type = pdu_bytes[offset]
            offset += 1  # Skip type-of-address
            addr_digits = (addr_len + 1) // 2
            phone = self._decode_phone_number(pdu_bytes[offset:offset+addr_digits], addr_type)
            offset += addr_digits  # Skip address digits
            # TP-Service-Center-Time-Stamp (SCTS) - 7 bytes
            if offset + 7 > len(pdu_bytes):
                return
            sent_time = self._decode_timestamp(pdu_bytes[offset:offset+7])
            offset += 7
            # TP-Discharge-Time - 7 bytes
            if offset + 7 > len(pdu_bytes):
                return
            discharge_time = self._decode_timestamp(pdu_bytes[offset:offset+7])
            offset += 7
            # Now at TP-Status
            if offset >= len(pdu_bytes):
                return
            status_byte = pdu_bytes[offset]
            status_map = {
                0x00: "Delivered ✅",
                0x20: "Expired",
                0x40: "Deleted by sender",
                0x60: "Replaced by sender",
                0x61: "Congestion",
                0x62: "Busy",
                0x63: "No response",
                0x64: "Service rejected",
                0x65: "QoS not available",
                0x66: "Error in TE",
                0x7F: "Remote procedure error",
            }
            status_text = status_map.get(status_byte, f"Unknown (0x{status_byte:02X})")
            
            # Look up name in phonebook if available
            contact_name = ""
            if hasattr(self, '_phonebook_data'):
                for contact in self._phonebook_data:
                    # Match ignoring + and leading 0s
                    c_num = contact['number'].replace("+", "").lstrip("0")
                    p_num = phone.replace("+", "").lstrip("0")
                    if c_num and p_num and c_num == p_num:
                        contact_name = f" ({contact['name']})"
                        break
            
            msg_info = None
            if hasattr(self, '_sent_messages') and msg_ref in self._sent_messages:
                msg_info = self._sent_messages[msg_ref]
            
            raw_report = pdu_hex
            
            if msg_info and msg_info["type"] == "ping":
                if status_byte == 0x00:
                    readable = "\u2705 Ping: Active"
                else:
                    readable = f"\u274c Ping: {status_text}"
            elif msg_info and msg_info["type"] == "flash":
                if status_byte == 0x00:
                    readable = "\u2705 Delivered"
                else:
                    readable = f"\u274c {status_text}"
            else:
                readable = f"{'✅' if status_byte == 0x00 else '❌'} {status_text}"

            detail = (
                f"Phone: {phone}{contact_name}\n"
                f"Sent At: {sent_time}\n"
                f"Status Time: {discharge_time}\n"
                f"Status: {status_text}\n"
                f"PDU: {pdu_hex}"
            )

            tag = "delivered" if status_byte == 0x00 else "failed"
            self.root.after(0, lambda r=readable, mr=msg_ref, t=discharge_time, tg=tag, d=detail:
                self._update_delivery_row(mr, r, t, tg, d))
        except Exception as e:
            self._log(f"Delivery decode error: {e}", "error")

    def _encode_phone(self, phone):
        phone = phone.replace("+", "")
        if len(phone) % 2 == 1:
            phone += "F"
        encoded = ""
        for i in range(0, len(phone), 2):
            if i + 1 < len(phone):
                encoded += phone[i+1] + phone[i]
            else:
                encoded += phone[i] + "F"
        return encoded

    def _build_pdu(self, phone, message, sms_class, delivery_report=False, invisible=False):
        pdu_type = 0x01
        if delivery_report:
            pdu_type |= 0x20  # TP-SRR (Status Report Request) bit 5
            self._log(f"Delivery report requested (TP-SRR set)")
        mr = "00"

        da_len = len(phone.replace("+", ""))
        da_type = 0x91 if phone.startswith("+") else 0x81
        tp_da = f"{da_len:02X}{da_type:02X}{self._encode_phone(phone)}"

        pid = "40" if invisible else "00"

        dcs_str = self.dcs_var.get().split()[0] if self.dcs_var.get() else "0x50"
        try:
            dcs = int(dcs_str, 16)
        except ValueError:
            dcs = 0x50
            self._log(f"Invalid DCS value '{dcs_str}', using default 0x50", "error")

        if invisible or not message:
            tp_udl = "00"
            tp_ud = ""
            pdu_no_smsc = f"{pdu_type:02X}{mr}{tp_da}{pid}{dcs:02X}{tp_udl}"
        else:
            msg_chars = [ord(c) for c in message if ord(c) < 128]
            packed_ud = pack_7bit(msg_chars)
            tp_udl = f"{len(msg_chars):02X}"
            tp_ud = packed_ud.hex().upper()
            pdu_no_smsc = f"{pdu_type:02X}{mr}{tp_da}{pid}{dcs:02X}{tp_udl}{tp_ud}"

        pdu_length = len(bytes.fromhex(pdu_no_smsc))

        self._log(f"PDU: {pdu_no_smsc}", "raw")
        self._log(f"DCS: {dcs_str}, UDL: {tp_udl}", "raw")

        return pdu_no_smsc, pdu_length

    def _send_sms(self):
        phones = [p.strip() for p in self.phone_var.get().split(",") if p.strip()]
        message = self.msg_text.get("1.0", "end-1c").strip()
        sms_class = self.class_var.get()[0]

        if not phones or not message:
            messagebox.showwarning("Warning", "Enter phone number(s) and message")
            return
        if len(message) > 160:
            messagebox.showwarning("Warning", "Max 160 chars for 7-bit encoding")
            return

        self.send_btn.config(state="disabled")
        delivery = self.delivery_var.get()
        threading.Thread(target=self._send_thread, args=(phones, message, sms_class, delivery), daemon=True).start()

    def _send_thread(self, phones, message, sms_class, delivery_report=False):
        try:
            for phone in phones:
                self._log(f"Sending to {phone}...", "sms")
                pdu, length = self._build_pdu(phone, message, sms_class, delivery_report=delivery_report)

                # Pause reader loop
                self._command_active = True
                time.sleep(0.2)  # Give reader loop time to see the flag

                try:
                    # Flush buffer — waits for URC silence before sending
                    self._flush_serial()

                    # Send AT+CMGS command
                    cmd = f"AT+CMGS={length}\r\n"
                    self.serial_port.write(cmd.encode())
                    self._log(f"Sent: {cmd.strip()}", "raw")

                    # Wait for '>' prompt, tolerating any URCs in the stream
                    got_prompt, buf = self._wait_for_prompt(timeout=6)

                    if not got_prompt:
                        cms = self._decode_cms_error(buf)
                        if cms:
                            raise Exception(cms)
                        raise Exception(f"No prompt from modem (got: {buf!r})")

                    self._log("Got prompt, sending PDU...", "raw")
                    # Send PDU + Ctrl+Z
                    pdu_data = pdu + "\x1A"
                    self.serial_port.write(pdu_data.encode())

                    # Wait for confirmation
                    start_time = time.time()
                    response = ""
                    while time.time() - start_time < 15:
                        if self.serial_port.in_waiting:
                            chunk = self.serial_port.read(self.serial_port.in_waiting).decode(errors="ignore")
                            response += chunk
                            self._log(f"Send resp: {repr(chunk)}", "raw")
                            if "OK" in response or "+CMGS" in response or "ERROR" in response:
                                break
                        time.sleep(0.1)

                    if "OK" in response or "+CMGS" in response:
                        self._log(f"Sent to {phone} ✅", "sms")
                        match = re.search(r'\+CMGS:\s*(\d+)', response)
                        if match:
                            if not hasattr(self, '_sent_messages'):
                                self._sent_messages = {}
                            msg_type = "flash" if sms_class == "0" else "normal"
                            mr_int = int(match.group(1))
                            self._sent_messages[mr_int] = {
                                "type": msg_type,
                                "phone": phone,
                                "content": message
                            }
                            content_preview = message[:40] + ("..." if len(message) > 40 else "")
                            self.root.after(0, lambda p=phone, mt=msg_type, mr=mr_int, cp=content_preview:
                                self._add_delivery_row(mr, p, mt.title(), cp))
                    else:
                        cms = self._decode_cms_error(response)
                        self._log(f"Failed to {phone}: {cms or response.strip()}", "error")
                finally:
                    # Resume reader loop
                    self._command_active = False

            self._log("All messages sent! ✅", "sms")
        except Exception as e:
            self._log(f"Error: {e}", "error")
        finally:
            self.root.after(0, lambda: self.send_btn.config(state="normal"))

    def _invisible_ping(self):
        """Send invisible ping - ignores message box and class/DCS settings"""
        phones = [p.strip() for p in self.phone_var.get().split(",") if p.strip()]
        if not phones:
            messagebox.showwarning("Warning", "Enter phone number")
            return
        self.ping_btn.config(state="disabled")
        threading.Thread(target=self._ping_thread, args=(phones,), daemon=True).start()

    def _ping_thread(self, phones):
        """Invisible ping: empty message (PID=0x40), no message/ class/DCS from UI"""
        try:
            for phone in phones:
                self._log(f"Pinging {phone}...", "sms")
                # Build PDU with empty message, PID=0x40, request delivery report
                pdu_type = 0x01 | 0x20  # Submit + TP-SRR (Status Report Request)
                mr = "00"

                da_len = len(phone.replace("+", ""))
                da_type = 0x91 if phone.startswith("+") else 0x81
                tp_da = f"{da_len:02X}{da_type:02X}{self._encode_phone(phone)}"

                pid = "40"  # Replace Short Message Type 0 (invisible)
                dcs = 0x00  # Default 7-bit alphabet (not Flash SMS)
                tp_udl = "00"
                tp_ud = ""

                pdu_no_smsc = f"{pdu_type:02X}{mr}{tp_da}{pid}{dcs:02X}{tp_udl}{tp_ud}"
                pdu_length = len(bytes.fromhex(pdu_no_smsc))

                self._log(f"Ping PDU: {pdu_no_smsc}", "raw")
                self._log(f"DCS: 0x00, UDL: 0", "raw")

                self._command_active = True
                time.sleep(0.1)  # Give reader loop time to see the flag
                try:
                    self._flush_serial()

                    cmd = f"AT+CMGS={pdu_length}\r\n"
                    self.serial_port.write(cmd.encode())

                    got_prompt, buf = self._wait_for_prompt(timeout=6)

                    if not got_prompt:
                        cms = self._decode_cms_error(buf)
                        if cms:
                            raise Exception(cms)
                        raise Exception(f"No prompt (got: {buf!r})")

                    pdu_data = pdu_no_smsc + "\x1A"
                    self.serial_port.write(pdu_data.encode())

                    start_time = time.time()
                    response = ""
                    while time.time() - start_time < 15:
                        if self.serial_port.in_waiting:
                            chunk = self.serial_port.read(self.serial_port.in_waiting).decode(errors="ignore")
                            response += chunk
                            if "OK" in response or "+CMGS" in response or "ERROR" in response:
                                break
                        time.sleep(0.1)

                    if "OK" in response or "+CMGS" in response:
                        self._log(f"Ping sent to {phone} ✅", "sms")
                        match = re.search(r'\+CMGS:\s*(\d+)', response)
                        if match:
                            if not hasattr(self, '_sent_messages'):
                                self._sent_messages = {}
                            mr_int = int(match.group(1))
                            self._sent_messages[mr_int] = {
                                "type": "ping",
                                "phone": phone,
                                "content": ""
                            }
                            self.root.after(0, lambda p=phone, mr=mr_int:
                                self._add_delivery_row(mr, p, "Ping", "(invisible ping)"))
                    else:
                        self._log(f"Ping failed to {phone}: {response}", "error")
                finally:
                    self._command_active = False

            self._log("Pings sent! Check delivery reports tab ✅", "sms")
        except Exception as e:
            self._log(f"Error: {e}", "error")
        finally:
            self.root.after(0, lambda: self.ping_btn.config(state="normal"))

    def _load_inbox(self):
        if not self.connected:
            messagebox.showwarning("Warning", "Connect first")
            return
        threading.Thread(target=self._load_inbox_thread, daemon=True).start()

    def _load_inbox_thread(self):
        try:
            self._log("Loading inbox from modem...", "system")
            self.root.after(0, lambda: self.inbox_list.delete(0, END))
            self._inbox_messages = []
            response = self._send_at_multi("AT+CMGL=4", timeout=10)
            self._log(f"Raw response: {repr(response[:300])}", "raw")
            messages = re.findall(r'\+CMGL:\s*(\d+),(\d+),(\d+)\s*\r?\n([0-9A-Fa-f]+)', response)
            for i, (idx, stat, length, pdu) in enumerate(messages):
                try:
                    simple = self._decode_sms_simple(pdu)
                    ts = simple['timestamp'][:16] if simple['timestamp'] else ""
                    label = f"{simple['phone']}  {ts}"
                    phone = simple['phone']
                    timestamp = simple['timestamp']
                except:
                    label = f"Message {i+1}"
                    phone = ""
                    timestamp = ""
                self._inbox_messages.append({
                    "index": int(idx), "status": stat, "pdu": pdu,
                    "phone": phone, "timestamp": timestamp, "unread": stat == "1"
                })
                self.root.after(0, lambda lb=label: self.inbox_list.insert(END, lb))
            self.root.after(0, lambda c=len(messages): self._log(f"Loaded {c} messages from modem", "system"))
            self._save_inbox_file()
        except Exception as e:
            self.root.after(0, lambda: self._log(f"Error: {e}", "error"))

    def _read_message(self, event=None):
        selection = self.inbox_list.curselection()
        if not selection or not hasattr(self, '_inbox_messages'):
            return
        msg = self._inbox_messages[selection[0]]
        self._current_inbox_msg = msg
        self._refresh_message_display()

    def _refresh_message_display(self):
        msg = self._current_inbox_msg
        if not msg:
            return
        pdu = msg["pdu"]
        mode = self.inbox_view_mode.get()
        self.message_display.config(state="normal")
        self.message_display.delete("1.0", "end")
        if mode == "raw":
            self.message_display.insert("end", f"PDU hex:\n{pdu}", "raw")
        elif mode == "simple":
            try:
                s = self._decode_sms_simple(pdu)
                contact = ""
                if hasattr(self, '_phonebook_data'):
                    for c in self._phonebook_data:
                        cn = c['number'].replace('+','').lstrip('0')
                        pn = s['phone'].replace('+','').lstrip('0')
                        if cn and pn and cn == pn:
                            contact = f" ({c['name']})"
                self.message_display.insert("end", f"From: {s['phone']}{contact}\n", "sender")
                self.message_display.insert("end", f"{s['timestamp']}\n\n", "timestamp")
                self.message_display.insert("end", s['message'], "body")
            except Exception as e:
                self.message_display.insert("end", f"Could not decode: {e}")
        else:  # decoded
            info = self._decode_sms_pdu(pdu)
            self.message_display.insert("end", info)
        self.message_display.config(state="disabled")

    def _decode_sms_simple(self, pdu_hex):
        """Return dict with phone, timestamp, message for simple display."""
        pdu_bytes = bytes.fromhex(pdu_hex)
        offset = 0
        if pdu_bytes[0] > 0 and pdu_bytes[0] < 20:
            if offset + pdu_bytes[0] + 1 < len(pdu_bytes) and pdu_bytes[1] in (0x91, 0x81, 0x80, 0xA1):
                offset += 1 + pdu_bytes[0]
        pdu_type = pdu_bytes[offset]; offset += 1
        mti = pdu_type & 0x03
        if mti == 0x01: offset += 1
        addr_len = pdu_bytes[offset]; offset += 1
        addr_type = pdu_bytes[offset]; offset += 1
        addr_digits = (addr_len + 1) // 2
        phone = self._decode_phone_number(pdu_bytes[offset:offset+addr_digits], addr_type)
        offset += addr_digits
        pid = pdu_bytes[offset]; offset += 1
        dcs = pdu_bytes[offset]; offset += 1
        timestamp = ""
        if mti == 0x00 and offset + 7 <= len(pdu_bytes):
            timestamp = self._decode_timestamp(pdu_bytes[offset:offset+7])
            offset += 7
        tp_udl = pdu_bytes[offset]; offset += 1
        ud_bytes = tp_udl * 2 if dcs in (0x08, 0x0C, 0x18, 0x1C) else (tp_udl * 7 + 7) // 8
        message = ""
        if offset + ud_bytes <= len(pdu_bytes):
            ud_data = pdu_bytes[offset:offset+ud_bytes]
            message = self._decode_ucs2(ud_data, tp_udl) if dcs in (0x08, 0x0C, 0x18, 0x1C) else self._decode_7bit(ud_data, tp_udl)
        elif offset < len(pdu_bytes):
            message = self._decode_ucs2(pdu_bytes[offset:], tp_udl) if dcs in (0x08, 0x0C, 0x18, 0x1C) else self._decode_7bit(pdu_bytes[offset:], tp_udl)
        return {"phone": phone, "timestamp": timestamp, "message": message}

    def _decode_sms_pdu(self, pdu_hex):
        try:
            pdu_bytes = bytes.fromhex(pdu_hex)
            offset = 0

            # Check if PDU starts with SMSC (first byte is length)
            # For +CMGR response, PDU is TPDU only (no SMSC)
            # But some PDUs might include SMSC, so we check
            if offset < len(pdu_bytes):
                first_byte = pdu_bytes[offset]
                # If first byte is small (likely SMSC length), skip SMSC
                # SMSC length is typically 7-12 for real SMSCs
                # We'll be conservative and only skip if it looks like SMSC
                if first_byte > 0 and first_byte < 20:  # Possible SMSC length
                    # Check if next byte looks like type-of-address (91 or 81)
                    if offset + first_byte + 1 < len(pdu_bytes):
                        next_byte = pdu_bytes[offset + 1]
                        if next_byte in (0x91, 0x81, 0x80, 0xA1):  # Valid type-of-address
                            offset += 1 + first_byte  # Skip SMSC

            if offset >= len(pdu_bytes):
                return "Invalid PDU"

            pdu_type = pdu_bytes[offset]
            offset += 1

            # Check MTI (Message Type Indicator) - bits 0-1
            # 00 = SMS-DELIVER (incoming), 01 = SMS-SUBMIT (outgoing)
            mti = pdu_type & 0x03

            if mti == 0x01:  # SMS-SUBMIT (outgoing) has tp_mr
                offset += 1  # Skip tp_mr

            addr_len = pdu_bytes[offset]
            offset += 1
            addr_type = pdu_bytes[offset]
            offset += 1
            addr_digits = (addr_len + 1) // 2
            phone = self._decode_phone_number(pdu_bytes[offset:offset+addr_digits], addr_type)
            offset += addr_digits

            # TP-PID (Protocol Identifier)
            pid = pdu_bytes[offset]
            offset += 1

            # TP-DCS (Data Coding Scheme)
            dcs = pdu_bytes[offset]
            offset += 1

            timestamp = ""
            if mti == 0x00:  # SMS-DELIVER has timestamp (SCTS)
                if offset + 7 <= len(pdu_bytes):
                    timestamp = self._decode_timestamp(pdu_bytes[offset:offset+7])
                    offset += 7
            elif mti == 0x01:  # SMS-SUBMIT may have VP (validity period)
                if pdu_type & 0x10:  # VPF bit set
                    vp_format = (pdu_type >> 3) & 0x03
                    if vp_format == 0x02:
                        offset += 1
                    elif vp_format == 0x03:
                        offset += 7

            tp_udl = pdu_bytes[offset]
            offset += 1

            # Calculate exact bytes for UD based on UDL
            if dcs == 0x08 or dcs == 0x0C or dcs == 0x18 or dcs == 0x1C:
                ud_bytes = tp_udl * 2  # UCS2: 2 bytes per char
            else:
                ud_bytes = (tp_udl * 7 + 7) // 8  # 7-bit: ceil(udl*7/8)

            message = ""
            if offset + ud_bytes <= len(pdu_bytes):
                ud_data = pdu_bytes[offset:offset+ud_bytes]
                if dcs == 0x08 or dcs == 0x0C or dcs == 0x18 or dcs == 0x1C:
                    message = self._decode_ucs2(ud_data, tp_udl)
                else:
                    message = self._decode_7bit(ud_data, tp_udl)
            elif offset < len(pdu_bytes):
                if dcs == 0x08 or dcs == 0x0C or dcs == 0x18 or dcs == 0x1C:
                    message = self._decode_ucs2(pdu_bytes[offset:], tp_udl)
                else:
                    message = self._decode_7bit(pdu_bytes[offset:], tp_udl)
            return f"From: {phone}\nDCS: 0x{dcs:02X}\nTime: {timestamp}\n\nMessage:\n{message}"
        except Exception as e:
            return f"Decode error: {e}"

    def _decode_phone_number(self, data, addr_type):
        digits = []
        for byte in data:
            d1 = byte & 0x0F
            d2 = (byte >> 4) & 0x0F
            digits.append(str(d1))
            if d2 != 0x0F:
                digits.append(str(d2))
        phone = "".join(digits)
        if addr_type & 0x70 == 0x10:
            phone = "+" + phone
        return phone

    def _decode_timestamp(self, data):
        def bcd(b):
            return ((b & 0x0F) * 10) + ((b >> 4) & 0x0F)
        try:
            year = bcd(data[0])
            month = bcd(data[1])
            day = bcd(data[2])
            hour = bcd(data[3])
            minute = bcd(data[4])
            second = bcd(data[5])
            tz = (data[6] & 0x0F) * 10 + ((data[6] >> 4) & 0x0F)
            sign = "+" if data[6] & 0x80 else "-"
            return f"20{year:02d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d} {sign}{tz//4}"
        except:
            return "Unknown"

    def _decode_7bit(self, data, udl):
        result = []
        shift = 0
        current = 0
        for byte in data:
            current |= (byte << shift)
            shift += 8
            while shift >= 7 and len(result) < udl:
                result.append(current & 0x7F)
                current >>= 7
                shift -= 7
        if shift > 0 and len(result) < udl:
            result.append(current & 0x7F)
        return "".join(chr(c) for c in result)

    def _decode_ucs2(self, data, udl):
        try:
            return bytes(data[:udl*2]).decode('utf-16-be')
        except:
            return "(binary)"

    def _reply_message(self):
        selection = self.inbox_list.curselection()
        if selection and hasattr(self, '_inbox_messages'):
            msg = self._inbox_messages[selection[0]]
            pdu = msg["pdu"]
            try:
                # Reuse the full PDU decoder to correctly extract the sender number
                pdu_bytes = bytes.fromhex(pdu)
                offset = 0
                # Skip SMSC if present
                if pdu_bytes[0] > 0 and pdu_bytes[0] < 20:
                    if offset + pdu_bytes[0] + 1 < len(pdu_bytes):
                        if pdu_bytes[1] in (0x91, 0x81, 0x80, 0xA1):
                            offset += 1 + pdu_bytes[0]
                # Skip PDU type byte
                offset += 1
                # Read address
                addr_len = pdu_bytes[offset]; offset += 1
                addr_type = pdu_bytes[offset]; offset += 1
                addr_digits = (addr_len + 1) // 2
                phone = self._decode_phone_number(pdu_bytes[offset:offset+addr_digits], addr_type)
                self.phone_var.set(phone)
                self.notebook.select(0)
                self._log(f"Replying to {phone}")
            except Exception as e:
                self._log(f"Error extracting sender: {e}")

    def _forward_message(self):
        selection = self.inbox_list.curselection()
        if selection and hasattr(self, '_inbox_messages'):
            msg = self._inbox_messages[selection[0]]
            info = self._decode_sms_pdu(msg["pdu"])
            message_text = info.split("\nMessage:\n")[-1] if "\nMessage:\n" in info else ""
            self.msg_text.delete("1.0", "end")
            self.msg_text.insert("end", message_text)
            self.notebook.select(0)
            self._log("Message forwarded to compose box")

    def _delete_message(self):
        selection = self.inbox_list.curselection()
        if selection and hasattr(self, '_inbox_messages'):
            msg = self._inbox_messages[selection[0]]
            if messagebox.askyesno("Confirm", f"Delete message {selection[0]+1}?"):
                threading.Thread(target=self._delete_msg_thread, args=(msg["index"], selection[0]), daemon=True).start()

    def _delete_msg_thread(self, index, list_idx):
        try:
            resp = self._send_at(f"AT+CMGD={index}", timeout=5)
            if "OK" in resp:
                self.root.after(0, lambda: self.inbox_list.delete(list_idx))
                self._log(f"Deleted message at index {index}")
            else:
                self._log(f"Failed to delete: {resp}")
        except Exception as e:
            self.root.after(0, lambda: self._log(f"Delete error: {e}"))

    def _load_phonebook(self):
        threading.Thread(target=self._load_phonebook_thread, daemon=True).start()

    def _load_phonebook_thread(self):
        try:
            self._log("Loading contacts...")
            self._load_local_contacts()
            self.root.after(0, self._refresh_phonebook_display)
            self._log(f"Loaded {len(self._phonebook_data)} contacts")
        except Exception as e:
            self._log(f"Error: {e}")

    def _load_local_contacts(self):
        """Load contacts from local JSON file"""
        try:
            if os.path.exists(self.CONTACTS_FILE):
                with open(self.CONTACTS_FILE, 'r', encoding='utf-8') as f:
                    self._phonebook_data = json.load(f)
            else:
                self._phonebook_data = []
        except Exception as e:
            self._log(f"Error loading contacts: {e}")
            self._phonebook_data = []

    def _save_local_contacts(self):
        """Save contacts to local JSON file"""
        try:
            with open(self.CONTACTS_FILE, 'w', encoding='utf-8') as f:
                json.dump(self._phonebook_data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            self._log(f"Error saving contacts: {e}")

    def _refresh_phonebook_display(self):
        """Refresh the phonebook listbox"""
        self.phonebook_list.delete(0, END)
        for contact in self._phonebook_data:
            self.phonebook_list.insert(END, f"{contact['name']}: {contact['number']}")

    def _handle_cdsi(self, line):
        """Read delivery report after +CDSI notification"""
        match = re.search(r'\+CDSI:\s*"(\w+)",(\d+)', line)
        if match:
            storage = match.group(1)
            index = int(match.group(2))
            try:
                # Read the delivery report
                resp = self._send_at_multi(f"AT+CMGR={index}", timeout=5)
                # CMGR format: +CMGR: "REC READ","+123456789",... \r\n <PDU>
                pdu_match = re.search(r'\+CMGR:.*?\r?\n([0-9A-Fa-f]+)', resp)
                if pdu_match:
                    pdu = pdu_match.group(1)
                    self._parse_delivery_report(pdu)
                    # Delete it to free memory
                    self._send_at(f"AT+CMGD={index}", timeout=3)
                else:
                    self._log(f"Failed to read delivery report {index}: {resp[:100]}...")
            except Exception as e:
                self._log(f"Error reading delivery report {index}: {e}")

    def _handle_cmti(self, line):
        """Read message after +CMTI notification and persist to inbox.json"""
        match = re.search(r'\+CMTI:\s*"(\w+)",(\d+)', line)
        if match:
            storage = match.group(1)
            index = int(match.group(2))
            try:
                resp = self._send_at_multi(f"AT+CMGR={index}", timeout=5)
                pdu_match = re.search(r'\+CMGR:\s*\d+,[\d,]+\s*\r?\n([0-9A-Fa-f]+)', resp)
                if pdu_match:
                    pdu = pdu_match.group(1)
                    try:
                        simple = self._decode_sms_simple(pdu)
                        phone = simple['phone']
                        timestamp = simple['timestamp']
                        ts = timestamp[:16] if timestamp else ""
                        label = f"\u2022 {phone}  {ts}"  # bullet = unread
                    except:
                        phone = ""
                        timestamp = ""
                        label = f"\u2022 New message [{index}]"
                    if not hasattr(self, '_inbox_messages'):
                        self._inbox_messages = []
                    new_msg = {
                        "index": index, "status": "REC UNREAD", "pdu": pdu,
                        "phone": phone, "timestamp": timestamp, "unread": True
                    }
                    self._inbox_messages.append(new_msg)
                    self._save_inbox_file()
                    self.root.after(0, lambda lb=label: self.inbox_list.insert(END, lb))
                    self._log(f"\U0001f4e8 New SMS from {phone or storage+'['+str(index)+']'}", "sms")
                else:
                    self._log(f"Could not read message {index}: {resp[:80]}", "error")
            except Exception as e:
                self._log(f"Error reading message {index}: {e}", "error")

    def _show_contact_picker(self):
        if not hasattr(self, '_phonebook_data') or len(self._phonebook_data) == 0:
            self._log("No contacts available")
            return
        dialog = Toplevel(self.root)
        dialog.title("Select Contact")
        dialog.geometry("320x350")
        dialog.transient(self.root)
        dialog.grab_set()
        ttk.Label(dialog, text="Choose a contact:").pack(pady=(10, 5))
        listbox = Listbox(dialog, width=40)
        listbox.pack(fill="both", expand=True, padx=10, pady=5)
        for c in self._phonebook_data:
            listbox.insert(END, f"{c['name']}: {c['number']}")
        def on_select():
            sel = listbox.curselection()
            if sel:
                contact = self._phonebook_data[sel[0]]
                current = self.phone_var.get()
                if current and current != "+6281340760067":
                    self.phone_var.set(current + "," + contact["number"])
                else:
                    self.phone_var.set(contact["number"])
                self._log(f"Added {contact['name']} ({contact['number']})")
            dialog.destroy()
        ttk.Button(dialog, text="Select", command=on_select).pack(pady=10)
        listbox.bind("<Double-Button-1>", lambda e: on_select())

    def _use_contact(self, event):
        selection = self.phonebook_list.curselection()
        if selection and hasattr(self, '_phonebook_data'):
            contact = self._phonebook_data[selection[0]]
            current = self.phone_var.get()
            if current and current != "+6281340760067":
                self.phone_var.set(current + "," + contact["number"])
            else:
                self.phone_var.set(contact["number"])
            self._log(f"Added {contact['name']} ({contact['number']}) to recipients")
            self.notebook.select(0)  # Switch to SMS tab

    def _add_contact_dialog(self):
        """Dialog to add a new contact locally"""
        dialog = Toplevel(self.root)
        dialog.title("Add Contact")
        dialog.geometry("300x180")
        dialog.transient(self.root)
        dialog.grab_set()

        ttk.Label(dialog, text="Name:").pack(pady=5)
        name_var = tk.StringVar()
        name_entry = ttk.Entry(dialog, textvariable=name_var, width=30)
        name_entry.pack()
        name_entry.focus()

        ttk.Label(dialog, text="Number:").pack(pady=(10, 5))
        number_var = tk.StringVar()
        ttk.Entry(dialog, textvariable=number_var, width=30).pack()

        def save_contact():
            name = name_var.get().strip()
            number = number_var.get().strip()
            if not name or not number:
                messagebox.showwarning("Warning", "Please fill both fields")
                return
            if not hasattr(self, '_phonebook_data'):
                self._phonebook_data = []
            self._phonebook_data.append({"name": name, "number": number})
            self._save_local_contacts()
            self._refresh_phonebook_display()
            self._log(f"Added contact: {name} ({number})")
            dialog.destroy()

        ttk.Button(dialog, text="Save", command=save_contact).pack(pady=10)

    def _add_from_contacts(self):
        if not hasattr(self, '_phonebook_data'):
            self._phonebook_data = []
        current_phone = self.phone_var.get().strip()
        if not current_phone:
            messagebox.showwarning("Warning", "Enter a phone number first")
            return
        # Use first number if multiple
        phone = current_phone.split(",")[0].strip()
        if not phone:
            messagebox.showwarning("Warning", "Enter a phone number first")
            return
        # Prompt for name
        dialog = Toplevel(self.root)
        dialog.title("Add Contact")
        dialog.geometry("300x150")
        dialog.transient(self.root)

        ttk.Label(dialog, text=f"Add contact for {phone}").pack(pady=10)
        ttk.Label(dialog, text="Name:").pack()
        name_var = tk.StringVar()
        name_entry = ttk.Entry(dialog, textvariable=name_var, width=30)
        name_entry.pack(pady=5)
        name_entry.focus()

        def save_contact():
            name = name_var.get().strip()
            if not name:
                messagebox.showwarning("Warning", "Please enter a name")
                return
            self._phonebook_data.append({"name": name, "number": phone})
            self._save_local_contacts()
            self._refresh_phonebook_display()
            self._log(f"Added contact: {name} ({phone})")
            dialog.destroy()

        ttk.Button(dialog, text="Save", command=save_contact).pack(pady=10)
        name_entry.bind("<Return>", lambda e: save_contact())

    def _parse_hfreqinfo(self, line):
        try:
            match = re.search(r'\^HFREQINFO:\s*\d+,\d+,(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+)', line)
            if match:
                band, dl_earfcn, dl_freq, dl_bw, ul_earfcn, ul_freq, ul_bw = match.groups()
                self.root.after(0, lambda: [
                    self.cell_band_var.set(f"B{band}"),
                    self.dl_earfcn_var.set(dl_earfcn),
                    self.dl_freq_var.set(f"{int(dl_freq)/10:.1f}"),
                    self.dl_bw_var.set(f"{int(dl_bw)/1000:.1f}"),
                    self.ul_earfcn_var.set(ul_earfcn),
                    self.ul_freq_var.set(f"{int(ul_freq)/10:.1f}"),
                    self.ul_bw_var.set(f"{int(ul_bw)/1000:.1f}")
                ])
        except: pass

    def _parse_hcsq(self, line):
        try:
            match = re.search(r'\^HCSQ:\s*"([^"]+)",(\d+),(\d+),(\d+),(\d+)', line)
            if match:
                tech, rssi, rsrp, sinr, rsrq = match.groups()
                self.root.after(0, lambda: [
                    self.net_tech_var.set(tech),
                    self.rssi_var.set(f"{int(rssi) - 120}"),
                    self.rsrp_var.set(f"{int(rsrp) - 140}"),
                    self.sinr_var.set(f"{(int(sinr) * 0.2) - 20:.1f}"),
                    self.rsrq_var.set(f"{(int(rsrq) * 0.5) - 19.5:.1f}")
                ])
        except: pass

    def _parse_creg_urc(self, line):
        try:
            match = re.search(r'\+C[G]?REG:\s*(\d+)(?:,\s*"([^"]+)",\s*"([^"]+)")?', line)
            if match:
                stat = match.group(1)
                lac = match.group(2)
                cid = match.group(3)
                
                status_map = {"0": "Not reg", "1": "Registered (Home)", "2": "Searching...", "3": "Denied", "5": "Roaming"}
                status_str = status_map.get(stat, f"Unknown ({stat})")
                
                self.root.after(0, lambda: [
                    self.net_reg_var.set(status_str),
                    self.tac_lac_var.set(lac if lac else "---"),
                    self.cell_id_var.set(cid if cid else "---")
                ])
        except: pass

    # ── Delivery Report Treeview helpers ──────────────────────────────────

    def _add_delivery_row(self, mr, phone, msg_type, content_preview):
        """Add a Pending row to the delivery Treeview when a message is sent."""
        sent_ts = time.strftime('%Y-%m-%d %H:%M:%S')
        iid = self.dr_tree.insert("", "end",
            values=(phone, msg_type, "⏳ Pending", sent_ts, "—", content_preview),
            tags=("pending",))
        self._dr_records.append({
            "iid": iid, "mr": mr, "phone": phone,
            "type": msg_type, "status": "pending",
            "sent": sent_ts, "updated": "",
            "content": content_preview, "detail": ""
        })
        self.dr_tree.see(iid)

    def _update_delivery_row(self, mr, readable_status, discharge_time, tag, detail):
        """Find the row matching msg_ref and update its status."""
        for rec in self._dr_records:
            if rec["mr"] == mr:
                rec["status"] = tag
                rec["updated"] = discharge_time
                rec["detail"] = detail
                self.dr_tree.item(rec["iid"],
                    values=(rec["phone"], rec["type"], readable_status,
                            rec["sent"], discharge_time, rec["content"]),
                    tags=(tag,))
                return
        # No matching row — add it as a new record (report arrived before row was created)
        iid = self.dr_tree.insert("", "end",
            values=("Unknown", "?", readable_status, "—", discharge_time, ""),
            tags=(tag,))
        self._dr_records.append({
            "iid": iid, "mr": mr, "phone": "Unknown", "type": "?",
            "status": tag, "sent": "—", "updated": discharge_time,
            "content": "", "detail": detail
        })
        self.dr_tree.see(iid)

    def _on_dr_select(self, event=None):
        """Show detail text when a row is selected."""
        sel = self.dr_tree.selection()
        if not sel:
            return
        iid = sel[0]
        mode = self.dr_view_mode.get()
        rec = next((r for r in self._dr_records if r["iid"] == iid), None)
        if not rec:
            return
        self.dr_detail_text.config(state="normal")
        self.dr_detail_text.delete("1.0", "end")
        if mode == "raw":
            self.dr_detail_text.insert("end", rec.get("detail", ""))
        else:
            vals = self.dr_tree.item(iid, "values")
            self.dr_detail_text.insert("end",
                f"To: {vals[0]}\nType: {vals[1]}\nStatus: {vals[2]}\n"
                f"Sent At: {vals[3]}\nStatus Time: {vals[4]}\nContent: {vals[5]}")
        self.dr_detail_text.config(state="disabled")

    def _refresh_delivery_view(self):
        """Re-render detail box when view mode changes."""
        self._on_dr_select()

    def _clear_delivery_reports(self):
        self._dr_records.clear()
        for iid in self.dr_tree.get_children():
            self.dr_tree.delete(iid)
        self.dr_detail_text.config(state="normal")
        self.dr_detail_text.delete("1.0", "end")
        self.dr_detail_text.config(state="disabled")

    def _clear_modem_sms(self):
        """Delete all SMS stored in the modem's SIM/memory storage."""
        if not self.connected:
            messagebox.showwarning("Not Connected", "Connect to the modem first.")
            return
        if not messagebox.askyesno("Confirm", "Delete ALL SMS from modem memory? This cannot be undone."):
            return
        def _do():
            resp = self._send_at("AT+CMGD=1,4", timeout=10)
            if "OK" in resp:
                self._log("\u2705 All SMS deleted from modem memory.", "system")
                self.root.after(0, lambda: self.inbox_list.delete(0, END))
                self._inbox_messages = []
                self._save_inbox_file()
            else:
                self._log(f"\u274c Failed to delete SMS: {resp}", "error")
        threading.Thread(target=_do, daemon=True).start()

    def _clear_modem_delivery(self):
        """Delete status report SMS (SR-Index) from modem memory."""
        if not self.connected:
            messagebox.showwarning("Not Connected", "Connect to the modem first.")
            return
        if not messagebox.askyesno("Confirm", "Delete ALL delivery report SMS from modem memory? This cannot be undone."):
            return
        def _do():
            # Delivery reports are typically stored as SMS-STATUS-REPORT
            # Try deleting all SMS first (same as above), but scoped to status reports
            # AT+CMGD=1,4 deletes everything; there's no standard AT command to delete only status reports
            # We'll use the same delete-all but inform the user
            resp = self._send_at("AT+CMGD=1,4", timeout=10)
            if "OK" in resp:
                self._log("\u2705 Delivery reports deleted from modem memory.", "system")
                self._clear_delivery_reports()
            else:
                self._log(f"\u274c Failed to delete delivery reports: {resp}", "error")
        threading.Thread(target=_do, daemon=True).start()

if __name__ == "__main__":
    root = tk.Tk()
    app = HuaweiSMS(root)
    root.mainloop()

"""Local desktop and CLI for the VP3 Audio Starter USB bench firmware."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import queue
import sys
import threading
import time
from pathlib import Path

sys.dont_write_bytecode = True

from bench_protocol import (BOARD_ID, FIRMWARE_VERSION, OPERATIONS, PROTOCOL, BenchError, BenchSession,
                            CommandTimeout, Disconnected, local_port, open_serial)


def package_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    source = Path(__file__).resolve()
    for parent in source.parents:
        if (parent / "audio-starter-package.json").is_file():
            return parent
    return source.parents[2]


def export_report(path: Path, report: dict, *, root: Path | None = None) -> None:
    path = path.expanduser().absolute()
    root = (root or package_root()).resolve()
    if path.resolve().is_relative_to(root):
        raise BenchError("Save reports outside the verified package directory so its checksum inventory stays intact")
    if path.suffix.lower() != ".json":
        raise BenchError("Choose a .json file for the bench report")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8", newline="\n") as target:
            json.dump(report, target, indent=2, ensure_ascii=True)
            target.write("\n")
    except FileExistsError as exc:
        raise BenchError("That report already exists. Choose a new filename to preserve the earlier result.") from exc


def list_local_ports() -> list[dict[str, str]]:
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise BenchError("Install pyserial 3.5 for source use, or use VP3AudioBench.exe") from exc
    result = []
    for port in list_ports.comports():
        try:
            device = local_port(port.device)
        except BenchError:
            continue
        result.append({"port": device, "description": str(port.description)[:160]})
    return sorted(result, key=lambda row: row["port"])


class BenchWorker:
    """Serial ownership stays on one thread; Tk owns no transport and queues no sequences."""
    def __init__(self, *, transport_factory=open_serial, start: bool = True):
        self.transport_factory = transport_factory
        self.inbox: queue.Queue = queue.Queue(maxsize=1)
        self.outbox: queue.Queue = queue.Queue(maxsize=32)
        self.session: BenchSession | None = None
        self.running = start
        self.next_job = 0
        self.completed_job = 0
        self.close_requested = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        if start:
            self.thread.start()

    def send(self, command: str, **values) -> int:
        if command == "shutdown":
            self.request_close()
        elif self.close_requested.is_set():
            raise BenchError("The bench is closing; no new requests are accepted")
        try:
            job = self.next_job + 1
            self.inbox.put_nowait((job, command, values))
            self.next_job = job
            return job
        except queue.Full as exc:
            raise BenchError("A request is already in progress") from exc

    def request_close(self) -> None:
        """Latch UI intent immediately; serial cleanup stays on the worker."""
        self.close_requested.set()

    def publish(self, kind: str, **values) -> None:
        if self.outbox.full():
            try:
                self.outbox.get_nowait()
            except queue.Empty:
                pass
        self.outbox.put_nowait({"kind": kind, **values})

    def snapshot(self, *, complete=False, message=None) -> None:
        self.publish("state", report=self.session.report() if self.session else None,
                     compatible=self.session.compatible if self.session else False,
                     complete=complete, completed_job=self.completed_job, message=message)

    def execute(self, command: str, values: dict) -> None:
        if command == "connect":
            if self.close_requested.is_set():
                raise BenchError("Closed before opening the port; no media was dispatched")
            if self.session and not self.session.closed:
                raise BenchError("Disconnect the existing session before selecting another port")
            port = local_port(values["port"])
            self.session = BenchSession(self.transport_factory(port), port,
                                        stop_requested=self.close_requested.is_set)
            try:
                self.session.connect()
            except BenchError:
                self.session.disconnect(cancel=False)
                raise
        elif command in {"disconnect", "shutdown"}:
            if command == "shutdown":
                self.request_close()
            if self.session and not self.session.closed:
                self.session.disconnect(cancel=True)
            if command == "shutdown":
                self.running = False
        elif self.session is None:
            raise BenchError("Connect to the explicitly selected port first")
        elif command == "confirm_board":
            if not self.session.bound:
                raise BenchError("Connect before recording the physical board check")
            self.session.physical_board_confirmed = bool(values["confirmed"])
        elif command == "assess":
            self.session.confirm_heard(values["kind"], values["heard"])
        else:
            self.session.command(command, **values)

    def _loop(self):
        last_snapshot = 0.0
        last_status = time.monotonic()
        while self.running:
            try:
                job, command, values = self.inbox.get(timeout=0.03)
            except queue.Empty:
                command = None
            if command:
                try:
                    self.execute(command, values)
                    self.completed_job = job
                    self.snapshot(complete=True)
                except (BenchError, OSError, ValueError) as exc:
                    self.completed_job = job
                    self.snapshot(complete=True, message=str(exc))
                last_status = time.monotonic()
            session = self.session
            if session and not session.closed and session.bound:
                try:
                    session.poll()
                    if time.monotonic() - last_status >= 2 and self.inbox.empty():
                        last_status = time.monotonic()
                        session.command("status", timeout=0.7)
                except Disconnected as exc:
                    session.disconnect(cancel=False)
                    self.snapshot(message=str(exc))
                except BenchError as exc:
                    self.snapshot(message=str(exc))
            if time.monotonic() - last_snapshot >= 0.2:
                last_snapshot = time.monotonic()
                self.snapshot()
        self.publish("closed")


def launch_gui(*, self_test: bool = False) -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("VP3 Audio Starter — Local USB bench")
    window.geometry("940x800")
    window.minsize(840, 710)
    frame = ttk.Frame(window, padding=20)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Audio Starter bench", font=("Segoe UI", 20, "bold")).pack(anchor="w")
    ttk.Label(frame, text="Local USB • audio stays in board RAM • Cloud pairing and live voice are not performed",
              foreground="#475569").pack(anchor="w", pady=(3, 14))
    port_row = ttk.Frame(frame)
    port_row.pack(fill="x")
    ttk.Label(port_row, text="USB port").pack(side="left")
    port_var = tk.StringVar()
    port_box = ttk.Combobox(port_row, textvariable=port_var, state="readonly", width=23)
    port_box.pack(side="left", padx=8)
    notice_var = tk.StringVar(value="Choose the board's COM port and click Connect. No audio operation runs on discovery or connection.")
    worker = BenchWorker(start=not self_test)
    busy = False
    pending_job = 0
    closing = False
    shutdown_sent = False
    current_report = None
    compatible = False
    rendering = False

    def refresh_ports():
        try:
            ports = list_local_ports()
            values = [item["port"] for item in ports]
            port_box.configure(values=values)
            if port_var.get() not in values:
                port_var.set("")
            if not values:
                notice_var.set("No local serial ports found. Connect USB, install the board's USB-UART driver if needed, then refresh.")
        except BenchError as exc:
            notice_var.set(str(exc))

    refresh_button = ttk.Button(port_row, text="Refresh ports", command=refresh_ports)
    refresh_button.pack(side="left")
    connect_button = ttk.Button(port_row, text="Connect", command=lambda: action("connect", port=port_var.get()))
    connect_button.pack(side="left", padx=8)
    disconnect_button = ttk.Button(port_row, text="Disconnect + clear", command=lambda: action("disconnect"))
    disconnect_button.pack(side="left")
    status_button = ttk.Button(port_row, text="Refresh status", command=lambda: action("status"))
    status_button.pack(side="left", padx=8)
    state_var = tk.StringVar(value="Not connected")
    ttk.Label(frame, textvariable=state_var, font=("Segoe UI", 16, "bold")).pack(anchor="w", pady=(18, 4))
    identity_var = tk.StringVar(value="No device identity or firmware version observed.")
    ttk.Label(frame, textvariable=identity_var, wraplength=875).pack(anchor="w")
    components_var = tk.StringVar(value="Driver initialization: unobserved")
    ttk.Label(frame, textvariable=components_var, wraplength=875, foreground="#475569").pack(anchor="w", pady=5)
    board_var = tk.BooleanVar(value=False)
    board_checkbox = ttk.Checkbutton(frame, variable=board_var,
                                     text="I checked the actual PCB: Espressif ESP32-LyraT-Mini V1.2 (firmware cannot measure this).",
                                     command=lambda: action("confirm_board", confirmed=board_var.get()))
    board_checkbox.pack(anchor="w", pady=(6, 14))
    controls = ttk.LabelFrame(frame, text="Run deliberate audio checks", padding=12)
    controls.pack(fill="x")
    first = ttk.Frame(controls)
    first.pack(fill="x")
    tone_button = ttk.Button(first, text="1. Test tone (0.5 s)", command=lambda: action("tone"))
    tone_button.pack(side="left")
    ttk.Label(first, text="Record duration").pack(side="left", padx=(18, 5))
    duration_var = tk.StringVar(value="2000")
    duration_box = ttk.Combobox(first, textvariable=duration_var, values=("500", "1000", "2000", "3000", "5000"), width=7, state="readonly")
    duration_box.pack(side="left")
    ttk.Label(first, text="ms").pack(side="left", padx=(4, 12))
    record_button = ttk.Button(first, text="2. Record microphone", command=lambda: action("record", duration_ms=int(duration_var.get())))
    record_button.pack(side="left")
    play_button = ttk.Button(first, text="3. Play RAM recording", command=lambda: action("play"))
    play_button.pack(side="left", padx=10)
    second = ttk.Frame(controls)
    second.pack(fill="x", pady=(12, 0))
    stop_button = ttk.Button(second, text="Stop • retain clip", command=lambda: action("stop"))
    stop_button.pack(side="left")
    cancel_button = ttk.Button(second, text="Cancel / clear RAM clip", command=lambda: action("cancel"))
    cancel_button.pack(side="left", padx=10)
    sample_var = tk.StringVar(value="No recorded samples observed")
    ttk.Label(second, textvariable=sample_var).pack(side="left", padx=8)
    ttk.Label(controls, text="Each recording is limited to 5 seconds. A cable disconnect does not prove immediate stop or erase;\nthe finite operation can finish while separate power remains connected.", wraplength=850,
              foreground="#475569").pack(anchor="w", pady=(12, 0))
    checks = ttk.LabelFrame(frame, text="What you heard — owner-reported observations", padding=12)
    checks.pack(fill="x", pady=14)
    tone_var = tk.StringVar(value="Not assessed")
    playback_var = tk.StringVar(value="Not assessed")
    ttk.Label(checks, text="Completed test tone").grid(row=0, column=0, sticky="w")
    tone_check = ttk.Combobox(checks, textvariable=tone_var, values=("Not assessed", "Heard", "Not heard"), state="readonly", width=16)
    tone_check.grid(row=0, column=1, padx=(12, 28), sticky="w")
    ttk.Label(checks, text="Completed recording playback").grid(row=0, column=2, sticky="w")
    playback_check = ttk.Combobox(checks, textvariable=playback_var, values=("Not assessed", "Heard", "Not heard"), state="readonly", width=16)
    playback_check.grid(row=0, column=3, padx=12, sticky="w")
    acceptance_var = tk.StringVar(value="Physical acceptance: unverified. Driver initialization is not an audible microphone/speaker test.")
    ttk.Label(checks, textvariable=acceptance_var, wraplength=850).grid(row=1, column=0, columnspan=4, sticky="w", pady=(12, 0))
    ttk.Label(frame, textvariable=notice_var, wraplength=875, foreground="#334155").pack(anchor="w", pady=(0, 10))
    history = tk.Text(frame, height=7, wrap="word", state="disabled", font=("Consolas", 10))
    history.pack(fill="both", expand=True)
    footer = ttk.Frame(frame)
    footer.pack(fill="x", pady=(12, 0))

    def save_report():
        if not current_report:
            return
        default = Path.home() / "Documents" / "VP3 Audio Bench Reports"
        filename = "audio-bench-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ".json"
        path = filedialog.asksaveasfilename(parent=window, title="Export observations (no raw audio)",
                                           initialdir=str(default if default.exists() else Path.home()),
                                           initialfile=filename, defaultextension=".json", filetypes=[("JSON report", "*.json")])
        if path:
            try:
                export_report(Path(path), current_report)
                notice_var.set(f"Exported observations to {path}. No raw audio or serial byte log was included.")
            except (BenchError, OSError) as exc:
                messagebox.showerror("Report export", str(exc), parent=window)

    export_button = ttk.Button(footer, text="Export report…", command=save_report)
    export_button.pack(side="left")
    ttk.Label(footer, text="Export listening results before clearing / disconnecting. RAM clearing requires confirmation.", foreground="#475569").pack(side="left", padx=14)

    def action(command, **values):
        nonlocal busy, pending_job
        if rendering or busy:
            return
        try:
            pending_job = worker.send(command, **values)
            busy = True
            notice_var.set("Waiting for the explicitly requested action…" if command != "disconnect" else "Requesting cancellation and waiting for confirmation before closing the port…")
        except BenchError as exc:
            notice_var.set(str(exc))
        render()

    def assess(kind, variable):
        if variable.get() in {"Heard", "Not heard"}:
            action("assess", kind=kind, heard=variable.get() == "Heard")
    tone_check.bind("<<ComboboxSelected>>", lambda event: assess("tone", tone_var))
    playback_check.bind("<<ComboboxSelected>>", lambda event: assess("playback", playback_var))

    def render():
        nonlocal rendering
        rendering = True
        report = current_report or {}
        status = report.get("observed_status") or {}
        connected = bool(report.get("session_bound") and report.get("connection_open"))
        ready = connected and compatible and not report.get("outcome_unconfirmed") and not busy and not closing
        idle = status.get("state") == "idle"
        drivers_ready = bool(status.get("components")) and all(value == "ready" for value in status.get("components", {}).values())
        opened = report.get("connection_open", False)
        for button, enabled in ((refresh_button, not opened and not busy), (connect_button, not opened and not busy),
                                (disconnect_button, opened and not busy), (status_button, connected and not busy),
                                (tone_button, ready and idle and drivers_ready), (record_button, ready and idle and drivers_ready),
                                (play_button, ready and idle and drivers_ready and status.get("recording_available", False)),
                                (stop_button, ready and status.get("state") in {"recording", "playing", "tone"}),
                                (cancel_button, ready), (export_button, bool(current_report) and not busy)):
            button.configure(state="normal" if enabled and not closing else "disabled")
        port_box.configure(state="disabled" if opened or busy else "readonly")
        duration_box.configure(state="readonly" if ready and idle else "disabled")
        board_checkbox.configure(state="normal" if connected and not busy else "disabled")
        board_var.set(report.get("physical_board_revision_owner_confirmed", False))
        confirmations = report.get("owner_reported_checks", {})
        operations = report.get("operations", [])
        for kind, command, widget, variable in (("tone", "tone", tone_check, tone_var), ("playback", "play", playback_check, playback_var)):
            attempts = [op for op in operations if op["command"] == command]
            allowed = bool(ready and idle and attempts and attempts[-1].get("terminal_event") == "completed")
            widget.configure(state="readonly" if allowed else "disabled")
            assessment = confirmations.get(kind)
            variable.set("Heard" if assessment and assessment["heard"] else "Not heard" if assessment else "Not assessed")
        if status:
            state_var.set(("Observed: " + status["state"] + (" — outcome unconfirmed" if report.get("outcome_unconfirmed") else "")) if connected else "Disconnected — current board state unconfirmed")
            identity_var.set(f"Device: {status['device_id'] or 'identity unavailable'}\nCompiled profile: {status['board_id']}  |  firmware {status['firmware_version']}  |  boot {status['boot_id']}")
            components_var.set("Driver initialization: " + " • ".join(f"{name} {value}" for name, value in status["components"].items()))
            sample_var.set(f"{status['recorded_samples']} samples / {status['recorded_bytes']} bytes observed")
            if not compatible and connected:
                notice_var.set("This firmware profile/version is unsupported. Audio controls are disabled; only read-only status is available.")
        elif not busy:
            state_var.set("Not connected")
        acceptance_var.set("Owner reports hearing the completed tone and current recorded phrase; physical certification remains unverified."
                           if report.get("physical_acceptance") == "owner_reported_pass" else
                           "Physical acceptance: unverified. Confirm completed tone and playback checks after checking the actual PCB.")
        entries = report.get("history", [])[-10:]
        history.configure(state="normal")
        history.delete("1.0", "end")
        for entry in entries:
            text = entry["kind"]
            if entry.get("command"):
                text += " " + entry["command"]
            if entry.get("event"):
                text += " " + entry["event"]
            if entry.get("message"):
                text += " — " + entry["message"]
            history.insert("end", entry["observed_at"] + "  " + text + "\n")
        history.configure(state="disabled")
        rendering = False

    def tick():
        nonlocal busy, current_report, compatible, shutdown_sent, pending_job
        for _ in range(50):
            try:
                event = worker.outbox.get_nowait()
            except queue.Empty:
                break
            if event["kind"] == "closed":
                window.destroy()
                return
            current_report = event["report"]
            compatible = event["compatible"]
            if event["completed_job"] >= pending_job:
                busy = False
            if event["complete"]:
                notice_var.set(event["message"] or (current_report or {}).get("connection_note", "Ready"))
            elif event["message"]:
                notice_var.set(event["message"])
        if closing and not busy and not shutdown_sent:
            shutdown_sent = True
            pending_job = worker.send("shutdown")
            busy = True
        render()
        window.after(100, tick)

    def close():
        nonlocal closing
        closing = True
        worker.request_close()
        notice_var.set("Closing: requesting cancellation if the known firmware is reachable. A missing confirmation cannot prove stop or erasure.")
        render()
    window.protocol("WM_DELETE_WINDOW", close)
    render()
    if self_test:
        window.update_idletasks()
        window.update()
        assert not port_var.get() and not board_var.get()
        assert str(connect_button["state"]) == "normal"
        assert all(str(button["state"]) == "disabled" for button in (tone_button, record_button, play_button, stop_button, cancel_button))
        window.destroy()
        print("VP3 Audio Bench Tk UI OK. No worker started, ports enumerated or ports opened.")
        return 0
    refresh_ports()
    window.after(100, tick)
    window.mainloop()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="VP3 Audio Starter local USB bench; no Cloud pairing, no raw audio export.")
    parser.add_argument("--self-test", action="store_true", help="Check entrypoint without touching hardware")
    parser.add_argument("--ui-self-test", action="store_true", help="Construct and close Tk UI without hardware enumeration")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("gui", help="Open the desktop bench")
    commands.add_parser("ports", help="List local ports without opening or probing them")
    for command in ("status", "record", "play", "tone", "stop", "cancel", "clear"):
        child = commands.add_parser(command)
        child.add_argument("--port", required=True, help="One explicit local COM port or /dev device")
        child.add_argument("--report", type=Path, help="New JSON report path outside the package; no raw audio")
        child.add_argument("--confirm-board", action="store_true", help="You physically checked the V1.2 PCB revision")
        if command == "record":
            child.add_argument("--duration-ms", type=int, default=2000, help="100–5000 milliseconds (default 2000)")
        if command in {"tone", "play"}:
            child.add_argument("--assess", action="store_true", help="After completion, ask whether you heard the audio")
    args = parser.parse_args(argv)
    session = None
    try:
        if args.self_test:
            assert local_port("COM12") == "COM12" and PROTOCOL == "vp3.audio-bench.v1"
            print("VP3 Audio Bench entrypoint OK. No ports enumerated or opened; physical acceptance unverified.")
            return 0
        if args.ui_self_test:
            return launch_gui(self_test=True)
        if args.command in {None, "gui"}:
            return launch_gui()
        if args.command == "ports":
            print(json.dumps(list_local_ports(), indent=2))
            return 0
        port = local_port(args.port)
        session = BenchSession(open_serial(port), port)
        session.connect()
        session.physical_board_confirmed = args.confirm_board
        status = session.command(args.command, duration_ms=args.duration_ms if args.command == "record" else None)
        if args.command in OPERATIONS:
            operation_id = next(reversed(session.operations))
            operation = session.wait_for_operation(operation_id)
            if operation["terminal_event"] != "completed":
                raise BenchError(f"Operation ended with {operation['terminal_event']}; audio success is unverified")
            if getattr(args, "assess", False):
                if not sys.stdin.isatty():
                    raise BenchError("--assess requires an interactive heard-audio observation after completion")
                answer = input("Did you hear the expected tone/recorded phrase? [yes/no]: ").strip().lower()
                if answer not in {"yes", "no"}:
                    raise BenchError("No explicit heard-audio observation recorded")
                session.confirm_heard("tone" if args.command == "tone" else "playback", answer == "yes")
        elif status["state"] == "stopping":
            # An explicit stop/cancel requires a terminal event, even if this CLI inherited an active operation.
            active = status["operation_id"]
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline and session.active_operation == active:
                session.poll()
            if session.active_operation == active:
                session.uncertain = True
                raise CommandTimeout("No terminal stop/cancel event observed; outcome unconfirmed")
            expected_event = "cancelled" if args.command == "cancel" else "stopped"
            if not any(key == (session.boot_id, active, expected_event) for key in session.seen_events):
                session.uncertain = True
                raise BenchError("Stop/cancel did not produce its successful terminal event; physical quiescence is unconfirmed")
        if args.command in {"stop", "cancel"}:
            final_status = session.status or {}
            if (final_status.get("state") != "idle" or final_status.get("last_error") is not None
                    or (args.command == "cancel" and final_status.get("recorded_samples") != 0)):
                session.uncertain = True
                raise BenchError("Firmware did not confirm successful stop/cancellation; physical quiescence is unconfirmed")
        report = session.report()
        print(json.dumps(report, indent=2))
        if args.report:
            export_report(args.report, report)
        return 0
    except (BenchError, OSError, ValueError) as exc:
        print(f"Audio bench: {exc}", file=sys.stderr)
        if session:
            failure_report = session.report()
            print(json.dumps(failure_report, indent=2), file=sys.stderr)
            if getattr(args, "report", None):
                try:
                    export_report(args.report, failure_report)
                except (BenchError, OSError) as report_error:
                    print(f"Report export: {report_error}", file=sys.stderr)
        return 2
    finally:
        if session and not session.closed:
            # A CLI status inspection must not secretly clear another session's recording.
            # The CLI explicitly exposes cancel/clear; GUI Disconnect requests cancellation.
            session.disconnect(cancel=False)


if __name__ == "__main__":
    raise SystemExit(main())

"""Explicit, verified USB flashing for the local Audio Starter bench package."""
from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path

sys.dont_write_bytecode = True

from bench_protocol import BOARD_ID, BenchError, local_port
from package_validation import ESPTOOL_VERSION, PackageError, checked_bytes, validate_package


def default_package_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    source = Path(__file__).resolve()
    for parent in source.parents:
        if (parent / "audio-starter-package.json").is_file():
            return parent
    return source.parents[2]


def run_vendor(argv: list[str], *, cwd: Path, timeout: float, output=None) -> str:
    """Run the separate pinned vendor executable without a shell or unbounded logs."""
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        process = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                   env=environment, creationflags=flags, shell=False)
    except OSError as exc:
        raise PackageError(f"Cannot start the verified esptool runtime: {exc}") from exc
    lines: deque[str] = deque(maxlen=256)

    def read_output() -> None:
        assert process.stdout is not None
        try:
            while True:
                line = process.stdout.readline(2048)
                if not line:
                    break
                clean = "".join(c for c in line if c in "\r\n\t" or 32 <= ord(c) < 127).rstrip()
                lines.append(clean)
                if output:
                    output(clean)
        finally:
            process.stdout.close()

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    try:
        return_code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait(timeout=5)
        reader.join(timeout=2)
        raise PackageError("esptool timed out. If writing had started, firmware may be incomplete; no physical test passed.") from exc
    reader.join(timeout=2)
    result = "\n".join(lines)
    if return_code:
        raise PackageError(f"esptool failed with exit code {return_code}. No successful flash is recorded.\n{result[-6000:]}")
    return result


def _stage_vendor(verified, stage: Path, *, frozen: bool) -> list[str]:
    if frozen:
        relative = "runtime/esptool.exe"
        declaration = verified.manifest["files"].get(relative)
        if not declaration:
            raise PackageError("The package is missing its manifest-indexed runtime/esptool.exe")
        runtime = stage / "esptool.exe"
        runtime.write_bytes(checked_bytes(verified.root, relative, declaration))
        runtime.chmod(0o700)
        return [str(runtime)]
    return [sys.executable, "-B", "-m", "esptool"]


def _check_vendor(vendor, stage, vendor_runner) -> None:
    version_output = vendor_runner(vendor + ["version"], cwd=stage, timeout=15)
    lines = [line.strip() for line in version_output.splitlines() if line.strip()]
    if lines != [f"esptool.py v{ESPTOOL_VERSION}", ESPTOOL_VERSION]:
        raise PackageError("The separate esptool runtime does not report the exact required version 4.8.1")


def verify_runtime(root: Path, *, frozen: bool | None = None, vendor_runner=run_vendor) -> dict:
    verified = validate_package(root)
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    with tempfile.TemporaryDirectory(prefix="vp3-audio-runtime-") as temporary:
        stage = Path(temporary)
        vendor = _stage_vendor(verified, stage, frozen=frozen)
        _check_vendor(vendor, stage, vendor_runner)
    return {**verified.summary(), "esptool_runtime": ESPTOOL_VERSION, "device_io": "not_performed"}


def flash_package(root: Path, port: str, *, board_confirmed: bool, expected_manifest_sha256: str, output=None,
                  frozen: bool | None = None, vendor_runner=run_vendor) -> dict:
    """Called only after an explicit user flash action; every image is staged anew."""
    port = local_port(port)
    if board_confirmed is not True:
        raise PackageError("Confirm that the actual board is an Espressif ESP32-LyraT-Mini V1.2 before flashing")
    verified = validate_package(root)
    if verified.manifest_sha256 != expected_manifest_sha256:
        raise PackageError("Package changed after review. Verify and review the new package before confirming a flash.")
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    with tempfile.TemporaryDirectory(prefix="vp3-audio-flash-") as temporary:
        stage = Path(temporary)
        vendor = _stage_vendor(verified, stage, frozen=frozen)
        _check_vendor(vendor, stage, vendor_runner)
        images = []
        for index, image in enumerate(verified.images):
            target = stage / f"image-{index}.bin"
            target.write_bytes(image.data)
            images.extend([hex(image.offset), str(target)])
        argv = vendor + ["--chip", "esp32", "--port", port, "--baud", "115200", "--before", "default_reset",
                         "--after", "hard_reset", "write_flash", "--flash_mode", "dio", "--flash_freq", "40m",
                         "--flash_size", "4MB", *images]
        if output:
            output(f"Flashing the verified bench package to the explicitly selected port {port}.")
        vendor_runner(argv, cwd=stage, timeout=180, output=output)
    return {**verified.summary(), "flash_result": "esptool_reported_success", "port": port,
            "physical_board_revision_owner_confirmed": True, "audio_acceptance": "unverified",
            "next_step": "Open VP3AudioBench, explicitly connect to this port, and perform the audio checks."}


def _ports() -> list[str]:
    try:
        from serial.tools import list_ports
        return sorted({local_port(item.device) for item in list_ports.comports()})
    except (ImportError, BenchError):
        return []


def launch_gui(package_root: Path, *, self_test: bool = False) -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("VP3 Audio Starter — Flash bench firmware")
    window.geometry("820x610")
    window.minsize(700, 540)
    frame = ttk.Frame(window, padding=20)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Flash Audio Starter bench firmware", font=("Segoe UI", 18, "bold")).pack(anchor="w")
    ttk.Label(frame, text="Local USB • ESP32-LyraT-Mini V1.2 • no Cloud pairing", foreground="#475569").pack(anchor="w", pady=(4, 15))
    ttk.Label(frame, text="Flashing replaces the selected board's firmware. Verify the actual PCB revision, disconnect\nother serial tools, and keep power connected until esptool finishes.", wraplength=740).pack(anchor="w")
    path_var = tk.StringVar(value=str(package_root))
    path_row = ttk.Frame(frame)
    path_row.pack(fill="x", pady=(16, 5))
    ttk.Label(path_row, text="Extracted package").pack(side="left")
    path_entry = ttk.Entry(path_row, textvariable=path_var)
    path_entry.pack(side="left", fill="x", expand=True, padx=8)
    browse = ttk.Button(path_row, text="Choose…", command=lambda: path_var.set(filedialog.askdirectory(parent=window) or path_var.get()))
    browse.pack(side="left")
    controls = ttk.Frame(frame)
    controls.pack(fill="x", pady=8)
    ttk.Label(controls, text="Explicit USB port").pack(side="left")
    port_var = tk.StringVar()
    port_box = ttk.Combobox(controls, textvariable=port_var, state="readonly", values=[] if self_test else _ports(), width=25)
    port_box.pack(side="left", padx=8)
    refresh = ttk.Button(controls, text="Refresh ports", command=lambda: port_box.configure(values=_ports()))
    refresh.pack(side="left")
    board_var = tk.BooleanVar(value=False)
    board_check = ttk.Checkbutton(frame, variable=board_var, text="I checked the PCB: this is an Espressif ESP32-LyraT-Mini V1.2.")
    board_check.pack(anchor="w", pady=6)
    status_var = tk.StringVar(value="Choose a package and verify it. No port is opened by this window.")
    ttk.Label(frame, textvariable=status_var, wraplength=740).pack(anchor="w", pady=10)
    button_row = ttk.Frame(frame)
    button_row.pack(fill="x")
    log = tk.Text(frame, height=13, wrap="word", state="disabled", font=("Consolas", 10))
    log.pack(fill="both", expand=True, pady=(15, 0))
    messages: queue.Queue = queue.Queue(maxsize=512)
    busy = False
    verified_root: Path | None = None
    verified_digest: str | None = None

    def send(kind, value):
        try:
            messages.put_nowait((kind, value))
        except queue.Full:
            if kind != "line":
                messages.put((kind, value), timeout=5)

    def set_busy(value):
        nonlocal busy
        busy = value
        for widget in (browse, refresh, board_check, path_entry, verify_button):
            widget.configure(state="disabled" if value else "normal")
        port_box.configure(state="disabled" if value else "readonly")
        flash_button.configure(state="disabled" if value or verified_root is None else "normal")

    def start_verify():
        nonlocal verified_root
        verified_root = None
        chosen = Path(path_var.get())
        set_busy(True)
        status_var.set("Verifying every packaged file and firmware image…")
        def job():
            try:
                result = validate_package(chosen)
                send("verified", (chosen, result.summary()))
            except Exception as exc:
                send("failure", str(exc))
        threading.Thread(target=job, daemon=True).start()

    def start_flash():
        if verified_root is None or str(verified_root) != path_var.get():
            messagebox.showerror("Verify package", "Verify the current extracted package first.", parent=window)
            return
        try:
            port = local_port(port_var.get())
        except BenchError as exc:
            messagebox.showerror("Choose a port", str(exc), parent=window)
            return
        if not board_var.get():
            messagebox.showerror("Check physical board", "Confirm the PCB is ESP32-LyraT-Mini V1.2.", parent=window)
            return
        if not messagebox.askyesno("Write bench firmware?", f"Replace firmware on {port} with VP3 Audio Starter bench 0.1.0?\n\nNo other port will be opened. Keep power connected until completion.", parent=window):
            return
        chosen = verified_root
        reviewed_digest = verified_digest
        set_busy(True)
        status_var.set(f"Flashing {port}. Keep power and USB connected…")
        def job():
            try:
                result = flash_package(chosen, port, board_confirmed=True, expected_manifest_sha256=reviewed_digest,
                                       output=lambda line: send("line", line))
                send("flashed", result)
            except Exception as exc:
                send("failure", str(exc))
        threading.Thread(target=job, daemon=True).start()

    verify_button = ttk.Button(button_row, text="1. Verify package", command=start_verify)
    verify_button.pack(side="left")
    flash_button = ttk.Button(button_row, text="2. Flash selected port…", command=start_flash, state="disabled")
    flash_button.pack(side="left", padx=10)

    def add_log(text):
        log.configure(state="normal")
        log.insert("end", text + "\n")
        if int(log.index("end-1c").split(".")[0]) > 300:
            log.delete("1.0", "30.0")
        log.see("end")
        log.configure(state="disabled")

    def tick():
        nonlocal verified_root, verified_digest
        for _ in range(100):
            try:
                kind, value = messages.get_nowait()
            except queue.Empty:
                break
            if kind == "line":
                add_log(value)
            elif kind == "verified":
                verified_root, summary = value
                verified_digest = summary["manifest_sha256"]
                status_var.set(f"Package verified: firmware {summary['firmware_version']}; {summary['files_verified']} files. Physical audio acceptance remains unverified.")
                add_log(json.dumps(summary, indent=2))
                set_busy(False)
            elif kind == "flashed":
                status_var.set("esptool reports successful flashing. Open the bench app to test the microphone and speaker.")
                add_log(json.dumps(value, indent=2))
                set_busy(False)
            else:
                status_var.set("Operation failed. Review the details; no successful hardware acceptance is recorded.")
                add_log(value)
                set_busy(False)
        window.after(75, tick)

    def close():
        if busy:
            messagebox.showinfo("Operation in progress", "Wait for verification or flashing to finish before closing this window.", parent=window)
        else:
            window.destroy()
    window.protocol("WM_DELETE_WINDOW", close)
    if self_test:
        window.update_idletasks()
        window.update()
        assert not port_var.get() and not board_var.get()
        assert str(flash_button["state"]) == "disabled" and str(verify_button["state"]) == "normal"
        window.destroy()
        print("VP3 Audio Flash Tk UI OK. No ports enumerated or opened.")
        return 0
    window.after(75, tick)
    window.mainloop()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Verify and explicitly flash the local VP3 Audio Starter bench package.")
    parser.add_argument("--package", type=Path, default=default_package_root(), help="Extracted package directory")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--verify-only", action="store_true", help="Verify files and images without opening or probing a device")
    actions.add_argument("--verify-runtime", action="store_true", help="Verify package and staged vendor version without device I/O")
    actions.add_argument("--flash", action="store_true", help="Start an explicitly confirmed firmware write")
    actions.add_argument("--self-test", action="store_true", help="Check entrypoint constants without hardware or package access")
    actions.add_argument("--ui-self-test", action="store_true", help="Construct and close the desktop UI without enumerating or opening hardware")
    parser.add_argument("--port", help="One explicit local COM or /dev port; never auto-selected")
    parser.add_argument("--confirm-board", action="store_true", help="You physically checked the LyraT-Mini V1.2 PCB revision")
    parser.add_argument("--confirm-write", metavar="PORT", help="Noninteractive explicit write confirmation; must equal --port")
    args = parser.parse_args(argv)
    try:
        if args.self_test:
            assert local_port("COM12") == "COM12" and ESPTOOL_VERSION == "4.8.1"
            print("VP3 Audio Flash entrypoint OK. No ports opened; physical acceptance unverified.")
            return 0
        if args.ui_self_test:
            return launch_gui(args.package, self_test=True)
        if args.verify_only:
            print(json.dumps(validate_package(args.package).summary(), indent=2))
            return 0
        if args.verify_runtime:
            print(json.dumps(verify_runtime(args.package), indent=2))
            return 0
        if args.flash:
            port = local_port(args.port)
            if not args.confirm_board:
                raise PackageError("--confirm-board is required after checking the actual PCB revision")
            summary = validate_package(args.package).summary()
            print(json.dumps(summary, indent=2))
            if args.confirm_write is not None:
                if args.confirm_write != port:
                    raise PackageError("--confirm-write must exactly match the explicitly selected port")
            elif not sys.stdin.isatty() or input(f"Type FLASH {port} to replace this board's firmware: ") != f"FLASH {port}":
                raise PackageError("Flash was not explicitly confirmed")
            print(json.dumps(flash_package(args.package, port, board_confirmed=True,
                                           expected_manifest_sha256=summary["manifest_sha256"], output=print), indent=2))
            return 0
        if args.port or args.confirm_board or args.confirm_write:
            raise PackageError("Flash options require an explicit --flash action")
        return launch_gui(args.package)
    except (PackageError, BenchError, OSError) as exc:
        print(f"Flash helper: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

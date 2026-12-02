#!/usr/bin/env python3
"""Explicit-run USB driver diagnostics for one owner-approved purchased kit."""
import argparse
import json
from pathlib import Path
import queue
import sys
import threading
import time

from client_v1 import DeviceClient, DeviceError
from diagnostics_v1 import AudioReader, ScreenReader, DiagnosticsBridge, BoardUnavailable, PROFILES
from serial_simulator_v1 import SerialSimulator


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoint", help="https://your-vp3-site/api/device-link-v1.php")
    parser.add_argument("--profile", choices=PROFILES, default="audio-starter-v1")
    parser.add_argument("--port", help="Explicit local COM or /dev port; never auto-selected")
    parser.add_argument("--simulate", action="store_true", help="Fake serial board; never opens a physical port")
    parser.add_argument("--ca-file", help="Trusted CA bundle; TLS verification remains required")
    args = parser.parse_args(argv)
    if bool(args.port) == args.simulate:
        parser.error("Choose exactly one of --port or --simulate")
    contract = json.loads((Path(__file__).resolve().parents[2] / "contracts/connected-devices/v1.json").read_text())
    client = bridge = None
    try:
        reader = AudioReader if args.profile == "audio-starter-v1" else ScreenReader

        def source():
            if not args.simulate:
                return reader(args.port)
            serial = SerialSimulator(args.profile)
            return reader("COM1", transport_factory=lambda *_a, **_k: serial, simulated=True)

        # Validate the explicit local port before asking the user to pair.
        source()
        client = DeviceClient(args.endpoint, ca_file=args.ca_file)
        pairing = client.start_pairing(args.profile, kind="simulated" if args.simulate else "physical")
        print("SIMULATED USB BOARD" if args.simulate else "USB DRIVER DIAGNOSTICS — physical function unverified", flush=True)
        print("In My hardware, approve code " + pairing["code"] + " for the exact purchased kit.", flush=True)
        until = time.monotonic() + contract["pairing_seconds"]
        while True:
            try:
                client.exchange()
                break
            except DeviceError as error:
                if error.code != "PAIRING_PENDING" or time.monotonic() >= until:
                    raise
                time.sleep(2)
        client.open()
        bridge = DiagnosticsBridge(client, source)
        bridge.connect()
        print("Read-only reporting active. Enter r to review/reconnect this port; Ctrl+C stops.", flush=True)
        commands = queue.Queue(maxsize=1)

        def read_console():
            for line in sys.stdin:
                if line.strip().lower() == "r":
                    try:
                        commands.put_nowait("r")
                    except queue.Full:
                        pass
        threading.Thread(target=read_console, daemon=True).start()
        previous = None
        while True:
            report = bridge.latest
            state = (report or {}).get("board_link")
            if state != previous:
                print("Board link: " + str(state) + ". Driver reports do not verify sound, images or wiring.", flush=True)
                previous = state
            try:
                commands.get(timeout=contract["heartbeat_seconds"] / 2)
                print("Review the same selected port before reconnecting; board identity is not authenticated.", flush=True)
                bridge.reconnect()
            except queue.Empty:
                bridge.tick()
    except KeyboardInterrupt:
        print("Diagnostics stopped.")
    except (DeviceError, BoardUnavailable, OSError, ValueError):
        print("Diagnostics stopped. Reopen after checking permissions, USB and firmware; no automatic reconnect.")
        return 1
    finally:
        if bridge:
            bridge.stop()
        if client:
            try:
                client.close()
            except DeviceError:
                print("Gateway disconnect unconfirmed; its server lease will expire.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

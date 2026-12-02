#!/usr/bin/env python3
"""Run a clearly labeled kit simulation against the real VP3 HTTPS endpoint."""
import argparse
import json
from pathlib import Path
import time

from client_v1 import DeviceClient, DeviceError


def main():
    contract = json.loads((Path(__file__).resolve().parents[2] /
                           "contracts/connected-devices/v1.json").read_text())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoint", help="https://your-vp3-site/api/device-link-v1.php")
    parser.add_argument("--profile", choices=contract["profiles"], default="audio-starter-v1")
    parser.add_argument("--ca-file", help="Optional trusted CA bundle; certificate verification stays enabled")
    args = parser.parse_args()
    client = None
    try:
        client = DeviceClient(args.endpoint, ca_file=args.ca_file)
        pairing = client.start_pairing(args.profile)
        print("SIMULATED KIT — no physical sensors or outputs are accessed.", flush=True)
        print("In My hardware, review and approve pairing code: " + pairing["code"], flush=True)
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
        client.report_simulated(args.profile, contract)
        print("Connected simulation. Choose Test connection in My hardware. Ctrl+C stops.", flush=True)
        while True:
            if client.tick(args.profile, contract):
                print("Connection test acknowledged. Receipt saved in its private Agent Chat.", flush=True)
            time.sleep(3)
    except KeyboardInterrupt:
        print("Simulation stopped.")
    except (DeviceError, OSError, ValueError) as error:
        print("Simulation stopped: " + (error.code if isinstance(error, DeviceError) else "CONFIGURATION_ERROR"))
        return 1
    finally:
        if client:
            try:
                client.close()
            except DeviceError:
                print("Disconnect could not be confirmed; its server lease will expire.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

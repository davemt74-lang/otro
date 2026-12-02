"""Local VP3 Screen/Camera bench v2. Explicit COM port, no network or media export.
Request IDs are correlation markers, *not* authorization or authenticated kit IDs.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import threading
import time
import uuid

PROTO="vp3.s31-bench.v2"
BOARD="espressif.s31-korvo-1.1_1"
COMMANDS=("HELLO","STATUS","SCREEN_TEST","TOUCH_TEST","CAMERA_SHOT","CAMERA_OFF",
          "AUDIO_RECORD","AUDIO_PLAY","AUDIO_TONE","AUDIO_CLEAR","CANCEL","HELP")
ASYNC={"CAMERA_SHOT","AUDIO_RECORD","AUDIO_PLAY","AUDIO_TONE"}
RESULT_RE=re.compile(r"^[A-Za-z0-9_=;,.-]{1,179}$",re.ASCII)
WIRE_RE=re.compile(r"^VP3\|vp3\.s31-bench\.v2\|([A-Z0-9_-]{6,20})\|([A-Z_]{2,31})\|([0-9]{1,10})\|([A-Za-z0-9_=;,.-]{1,179})$",re.ASCII)

class ProtocolError(RuntimeError):pass

def parse(text:str)->dict|None:
    if not isinstance(text,str) or len(text)>330:return None
    match=WIRE_RE.fullmatch(text.rstrip('\r\n'))
    if not match:return None
    return {"request_id":match[1],"event":match[2],"sequence":int(match[3]),"result":match[4]}

def is_terminal(command:str,event:dict)->bool:
    result=event["result"]
    if event["event"]!=command:return False
    if command in ASYNC and result=="started_local_only":return False
    return True

def operation_succeeded(command:str,records:list[dict])->bool:
    if not records:return False
    if command=="TOUCH_TEST":
        return any(e["event"]=="TOUCH" and e["result"]=="observed" for e in records)
    answers=[e["result"] for e in records if e["event"]==command and is_terminal(command,e)]
    if not answers:return False
    value=answers[-1]
    if value.startswith("error=") or value in ("cancelled","error","requested_not_quiescent"):return False
    if command=="HELLO":return (f"board={BOARD};" in value and "firmware=" in value and "boot=" in value)
    if command=="CAMERA_SHOT":return value=="frame_preview_shown"
    if command=="AUDIO_RECORD":
        if not value.startswith("recorded_bytes="):return False
        try: return 0<int(value.split('=',1)[1])<=96000
        except ValueError: return False
    if command in ("AUDIO_PLAY","AUDIO_TONE"):return value=="complete"
    if command=="SCREEN_TEST":return value=="shown_operator_must_confirm" # UI text shown is not human confirmation
    if command=="TOUCH_TEST":return False
    return not value.startswith("error=")

def report(port:str,command:str,records:list[dict],error:str|None=None,operator:dict|None=None)->dict:
    return {"schema":"vp3.s31-bench-report.v2","expected_board":BOARD,"utc":datetime.now(timezone.utc).isoformat(),
        "port":port,"command":command,"records":records[-500:],"software_response_valid":operation_succeeded(command,records),
        "error":error,"operator_confirmations":operator or {},"physical_acceptance":"unverified",
        "kit_identity_authenticated":False,"cloud_telemetry":False,
        "media_transfer":"none; camera preview and short audio clips remain on the board"}

class SerialBench:
    """One explicit session; `cancel` can write from a second GUI thread."""
    def __init__(self,port:str,timeout:float=10,serial_factory=None,id_factory=None):
        if not port or len(port)>128:raise ValueError("Select a valid port")
        if not (0.2<=timeout<=30):raise ValueError("timeout out of range")
        self.port=port;self.timeout=timeout
        self.factory=serial_factory
        self.id_factory=id_factory or (lambda:uuid.uuid4().hex[:16].upper())
        self.device=None
        self.lock=threading.Lock()
    def __enter__(self):
        if self.factory is None:
            from serial import Serial
            self.factory=Serial
        # Nothing is opened before the user explicitly invokes a command.
        self.device=self.factory(self.port,baudrate=115200,timeout=0.10,write_timeout=2)
        self.device.reset_input_buffer()
        return self
    def __exit__(self,*args):
        self.device.close();self.device=None
    def write(self,command:str,req:str)->None:
        if command not in COMMANDS:raise ValueError("Unknown command")
        if not re.fullmatch(r'[A-Z0-9_-]{6,20}',req):raise ValueError("Invalid request id")
        with self.lock:self.device.write(f"REQ|{req}|{command}\n".encode('ascii'))
    def cancel(self):
        if self.device:
            self.write("CANCEL",self.id_factory())
    def execute(self,command:str)->list[dict]:
        if not self.device:raise RuntimeError("Port not connected")
        req=self.id_factory();self.write(command,req)
        records=[];last_seq=-1
        deadline=time.monotonic()+self.timeout
        while time.monotonic()<deadline:
            line=self.device.readline().decode('ascii','replace')
            event=parse(line)
            if not event or event["request_id"]!=req:continue
            if event["sequence"]<=last_seq:continue
            last_seq=event["sequence"]
            records.append(event)
            if is_terminal(command,event):
                if command=="TOUCH_TEST" and event["result"]=="awaiting_touch":continue
                return records
            if command=="TOUCH_TEST" and event["event"]=="TOUCH":return records
        raise ProtocolError(f"No terminal {command} response for the current request; received {len(records)} accepted events")

def safe_report_write(path:Path,payload:dict)->None:
    # Exclusive create; never overwrite a previous report, including races.
    with path.open('x',encoding='utf-8') as dest:
        json.dump(payload,dest,indent=2)
        dest.write('\n')

def main(argv=None):
    parser=argparse.ArgumentParser(description="Local VP3 S31 bench v2; does not upload media")
    parser.add_argument('--list-ports',action='store_true')
    parser.add_argument('--port')
    parser.add_argument('--command',choices=COMMANDS,default='HELLO')
    parser.add_argument('--timeout',type=float,default=10)
    parser.add_argument('--report',type=Path)
    opts=parser.parse_args(argv)
    if opts.list_ports:
        from serial.tools.list_ports import comports
        for p in comports():print(f"{p.device}: {p.description}")
        return 0
    if not opts.port:parser.error('--port is required')
    if not .2<=opts.timeout<=30:parser.error('timeout must be 0.2..30 seconds')
    records=[];error=None
    try:
        with SerialBench(opts.port,opts.timeout) as dev:
            records=dev.execute(opts.command)
    except Exception as exc:
        error=str(exc)
    result=report(opts.port,opts.command,records,error)
    if opts.report:
        try:safe_report_write(opts.report,result)
        except FileExistsError:
            print('Report exists; choose a different filename',file=sys.stderr);return 2
    for event in records:print(json.dumps(event,separators=(',',':')))
    if error:print(f'Device test failed: {error}',file=sys.stderr);return 2
    if not operation_succeeded(opts.command,records):
        print('No successful verified software response; physical acceptance unverified',file=sys.stderr);return 1
    return 0
if __name__=='__main__':raise SystemExit(main())

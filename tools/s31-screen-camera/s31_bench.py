"""Explicit local S31 bench. Session fences do not authenticate a purchased kit."""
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

sys.dont_write_bytecode=True
PROTO="vp3.s31-bench.v3"
BOARD="espressif.s31-korvo-1.1_1"
FIRMWARE="0.3.1"
COMMANDS=("HELLO","STATUS","SCREEN_TEST","TOUCH_TEST","CAMERA_SHOT","CAMERA_OFF",
          "AUDIO_RECORD","AUDIO_PLAY","AUDIO_TONE","AUDIO_CLEAR","CANCEL","HELP")
ASYNC={"CAMERA_SHOT","AUDIO_RECORD","AUDIO_PLAY","AUDIO_TONE"}
READONLY={"HELLO","STATUS","HELP"}
STOP_COMMANDS={"CANCEL","CAMERA_OFF","AUDIO_CLEAR"}
WIRE_RE=re.compile(r"VP3\|vp3\.s31-bench\.v3\|([A-F0-9]{32})\|([A-Z0-9_-]{6,20})\|([A-Z_]{2,31})\|([0-9]{1,10})\|([A-Za-z0-9_=;,.-]{1,179})",re.ASCII)
MAX_LINE=380

class ProtocolError(RuntimeError):
    def __init__(self,message,records=()):
        super().__init__(message);self.records=list(records)

def parse(text:str)->dict|None:
    if not isinstance(text,str) or len(text)>MAX_LINE:return None
    match=WIRE_RE.fullmatch(text.removesuffix('\n').removesuffix('\r'))
    if not match or int(match[4])>4294967295:return None
    return {
        "boot_id":match[1],"request_id":match[2],"event":match[3],"sequence":int(match[4]),"result":match[5]}

def fields(value:str)->dict|None:
    result={}
    for item in value.split(';'):
        if item.count('=')!=1:return None
        key,data=item.split('=')
        if key in result or not key or not data:return None
        result[key]=data
    return result

def hello_details(value:str)->dict|None:
    data=fields(value)
    if not data or set(data)!={'board','firmware','last'} or data['board']!=BOARD or data['firmware']!=FIRMWARE:return None
    if not re.fullmatch(r'0|[1-9][0-9]{0,9}',data['last']) or int(data['last'])>2147483647:return None
    return data

def is_terminal(command:str,event:dict)->bool:
    if command=='TOUCH_TEST' and event['event']=='TOUCH':return True
    if event['event']!=command:return False
    if command in ASYNC and event['result']=='started_local_only':return False
    if command=='TOUCH_TEST' and event['result']=='awaiting_touch':return False
    if command in {'CANCEL','CAMERA_OFF'} and event['result']=='requested_not_quiescent':return False
    return True

def operation_succeeded(command:str,records:list[dict])->bool:
    answers=[e['result'] for e in records if is_terminal(command,e)]
    if not answers:return False
    value=answers[-1]
    if command=='HELLO':return hello_details(value) is not None
    if command=='STATUS':
        data=fields(value)
        return bool(data and set(data)=={'display','touch','audio','camera','busy','clip','last','fault'}
            and all(data[k] in {'0','1'} for k in ('display','touch','audio','camera','busy','fault'))
            and re.fullmatch(r'0|[1-9][0-9]{0,9}',data['last']) and int(data['last'])<=2147483647
            and re.fullmatch(r'0|[1-9][0-9]{0,4}',data['clip']) and int(data['clip'])<=96000 and int(data['clip'])%2==0)
    expected={'CAMERA_SHOT':'frame_preview_shown','AUDIO_RECORD':'recorded_bytes=96000',
              'AUDIO_PLAY':'complete','AUDIO_TONE':'complete','SCREEN_TEST':'shown_operator_must_confirm',
              'TOUCH_TEST':'observed','CANCEL':'quiescent','CAMERA_OFF':'done_no_preview','AUDIO_CLEAR':'cleared',
              'HELP':','.join(COMMANDS)}
    return command in expected and value==expected[command]

def report(port:str,command:str,records:list[dict],error:str|None=None,operator:dict|None=None)->dict:
    return {'schema':'vp3.s31-bench-report.v3','expected_board':BOARD,'expected_firmware':FIRMWARE,
        'utc':datetime.now(timezone.utc).isoformat(),'port':port,'command':command,'records':records[-500:],
        'software_response_valid':not error and operation_succeeded(command,records),
        'error':error,'operator_confirmations':operator or {},'physical_acceptance':'unverified',
        'kit_identity_authenticated':False,'cloud_telemetry':False,
        'media_transfer':'none; camera preview and short audio clips remain on the board'}

class SerialBench:
    """One reader, bounded framing, serialised writes, no mutation retries."""
    def __init__(self,port:str,timeout:float=10,serial_factory=None,id_factory=None):
        if not isinstance(port,str) or not re.fullmatch(r'COM[1-9][0-9]{0,2}|/dev/(?:tty(?:USB|ACM|S)[0-9]+|cu[.](?:usbserial|usbmodem|wchusbserial)[A-Za-z0-9_.-]{1,60}|pts/[0-9]+|serial/by-id/[A-Za-z0-9_:.-]{1,100})',port):
            raise ValueError('Select an explicit local serial port')
        if not (0.2<=timeout<=30):raise ValueError('timeout out of range')
        self.port=port;self.timeout=timeout;self.factory=serial_factory
        self.id_factory=id_factory or (lambda:uuid.uuid4().hex[:16].upper())
        self.device=None;self.lock=threading.RLock();self.buffer=bytearray();self.discard=False
        self.boot=None;self.command_sequence=0;self.last_event=-1;self.uncertain=False
        self.cancel_requested=threading.Event();self.cancel_request_id=None
        self.cancel_records=[];self.cancel_write_error=None
        self.mutation_revision=0
    def __enter__(self):
        if self.factory is None:
            from serial import Serial
            self.device=Serial(port=None,baudrate=115200,timeout=.05,write_timeout=1)
            self.device.dtr=False;self.device.rts=False;self.device.port=self.port
            self.device.open()
        else:self.device=self.factory(self.port,baudrate=115200,timeout=.05,write_timeout=1)
        self.device.reset_input_buffer()
        return self
    def __exit__(self,*args):
        if self.device:self.device.close()
        self.device=None;self.boot=None
    def write(self,command:str,req:str)->None:
        if command not in COMMANDS:raise ValueError('Unknown command')
        if not re.fullmatch(r'[A-Z0-9_-]{6,20}',req):raise ValueError('Invalid request id')
        with self.lock:
            if not self.device:raise ProtocolError('Serial port is closed')
            if self.cancel_requested.is_set() and command not in READONLY|STOP_COMMANDS:
                raise ProtocolError('Cancellation is latched; open a fresh bench session before new media or actions')
            if command=='HELLO':wire=f'REQ|{req}|HELLO\n'
            else:
                if self.boot is None:raise ProtocolError('A compatible current HELLO is required')
                if command not in READONLY:
                    if self.uncertain:raise ProtocolError('Read STATUS to reconcile before another command; no automatic retry')
                    if self.command_sequence>=2147483647:raise ProtocolError('Command sequence exhausted; reset and reconnect')
                    self.command_sequence+=1
                    self.mutation_revision+=1
                number=0 if command in READONLY else self.command_sequence
                wire=f'REQ|{req}|{command}|{self.boot}|{number}\n'
            data=wire.encode('ascii')
            try:
                if self.device.write(data)!=len(data):raise ProtocolError('Incomplete serial write; outcome unknown')
            except Exception:
                self.uncertain=True;raise
    def cancel(self):
        # Retain user intent even before HELLO identifies a compatible board.
        # One request ID is reserved before writing, so concurrent/late callers
        # never replay a cancellation after an uncertain transport outcome.
        self.cancel_requested.set()
        with self.lock:
            if self.cancel_write_error is not None:
                raise ProtocolError('CANCEL write outcome is unknown; no automatic retry') from self.cancel_write_error
            if not self.device or self.boot is None:return False
            if self.cancel_request_id is None:
                self.cancel_request_id=self.id_factory()
                try:self.write('CANCEL',self.cancel_request_id)
                except Exception as exc:
                    self.cancel_write_error=exc;raise
            return True
    def _line(self,deadline):
        while time.monotonic()<deadline:
            if b'\n' in self.buffer:
                at=self.buffer.index(10);line=bytes(self.buffer[:at+1]);del self.buffer[:at+1]
                if self.discard:self.discard=False;continue
                if len(line)<=MAX_LINE:return line.decode('ascii','replace')
                continue
            chunk=self.device.read(128)
            if not isinstance(chunk,bytes) or len(chunk)>128:raise ProtocolError('Invalid serial read boundary')
            self.buffer.extend(chunk)
            if len(self.buffer)>MAX_LINE and b'\n' not in self.buffer:
                self.buffer.clear();self.discard=True
        return None
    def _exchange(self,command):
        req=self.id_factory()
        with self.lock:
            self.write(command,req);revision=self.mutation_revision
        return self._response(command,req,revision)
    def _response(self,command,req,revision=None):
        records=list(self.cancel_records) if command=='CANCEL' else []
        if records and any(is_terminal(command,event) for event in records):return records
        deadline=time.monotonic()+self.timeout
        while time.monotonic()<deadline:
            event=parse(self._line(deadline))
            if not event:continue
            if self.boot is not None and event['boot_id']!=self.boot:
                self.boot=None;self.uncertain=True
                raise ProtocolError('Device restarted; reconnect and review its new session',records)
            if self.boot is not None and event['sequence']<=self.last_event:continue
            if event['request_id']==self.cancel_request_id and event['event']=='CANCEL':
                self.cancel_records.append(event)
                if len(self.cancel_records)>500:raise ProtocolError('CANCEL response event limit exceeded',self.cancel_records)
            if event['request_id']!=req:continue
            self.last_event=event['sequence'];records.append(event)
            if len(records)>500:raise ProtocolError('Response event limit exceeded',records)
            if is_terminal(command,event):
                if command=='HELLO':
                    details=hello_details(event['result'])
                    if not details:raise ProtocolError('Incompatible board, firmware or HELLO response',records)
                    with self.lock:
                        self.boot=event['boot_id']
                        if revision==self.mutation_revision:
                            self.command_sequence=int(details['last']);self.uncertain=False
                elif command=='STATUS' and operation_succeeded(command,records):
                    # A read started before another write cannot reconcile
                    # that later mutation or roll its sequence backward.
                    with self.lock:
                        if revision==self.mutation_revision:
                            self.command_sequence=int(fields(event['result'])['last']);self.uncertain=False
                return records
        self.uncertain=True
        raise ProtocolError(f'No terminal {command} response; outcome unknown; never automatically replay a command',records)
    def execute(self,command:str)->list[dict]:
        if command not in COMMANDS:raise ValueError('Unknown command')
        if not self.device:raise ProtocolError('Port not connected')
        if command!='HELLO' and self.boot is None:self._exchange('HELLO')
        if command=='CANCEL':
            self.cancel()
            return self._response('CANCEL',self.cancel_request_id)
        if self.cancel_requested.is_set() and command not in READONLY|STOP_COMMANDS:
            self.cancel()
            records=self._response('CANCEL',self.cancel_request_id)
            raise ProtocolError('Operation cancelled before dispatch; open a fresh bench session before new media',records)
        return self._exchange(command)

def safe_report_write(path:Path,payload:dict)->None:
    with path.open('x',encoding='utf-8') as dest:
        json.dump(payload,dest,indent=2);dest.write('\n')

def main(argv=None):
    parser=argparse.ArgumentParser(description='Local VP3 S31 bench v3; no media upload or authenticated enrollment')
    parser.add_argument('--list-ports',action='store_true');parser.add_argument('--port')
    parser.add_argument('--command',choices=COMMANDS,default='HELLO')
    parser.add_argument('--timeout',type=float,default=10);parser.add_argument('--report',type=Path)
    opts=parser.parse_args(argv)
    if opts.list_ports:
        from serial.tools.list_ports import comports
        for p in comports():print(f'{p.device}: {p.description}')
        return 0
    if not opts.port:parser.error('--port is required')
    records=[];error=None
    try:
        with SerialBench(opts.port,opts.timeout) as dev:records=dev.execute(opts.command)
    except Exception as exc:
        records=getattr(exc,'records',records);error=str(exc)
    result=report(opts.port,opts.command,records,error)
    if opts.report:
        try:safe_report_write(opts.report,result)
        except FileExistsError:
            print('Report exists; choose a different filename',file=sys.stderr);return 2
    for event in records:print(json.dumps(event,separators=(',',':')))
    if error:print(f'Device test failed: {error}',file=sys.stderr);return 2
    if not operation_succeeded(opts.command,records):
        print('No successful software response; physical acceptance unverified',file=sys.stderr);return 1
    return 0
if __name__=='__main__':raise SystemExit(main())

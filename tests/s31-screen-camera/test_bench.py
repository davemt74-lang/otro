import importlib.util
from pathlib import Path
import tempfile
import unittest
BOOT="0123456789ABCDEF0123456789ABCDEF"
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
if not (ROOT/'hardware'/'s31-screen-camera').is_dir():ROOT=ROOT.parent
spec=importlib.util.spec_from_file_location('s31_bench',(ROOT/'tools/s31_bench.py' if (ROOT/'tools/s31_bench.py').is_file() else ROOT/'tools/s31-screen-camera/s31_bench.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
class FakeSerial:
    def __init__(self,port,baudrate,timeout,write_timeout):
        self.data=[];self.port=port;self.closed=False;self.seq=0;self.pending=b""
    def reset_input_buffer(self):pass
    def write(self,data):
        rid=data.decode().split('|')[1];cmd=data.decode().split('|')[2].strip()
        self.data.append(f'VP3|vp3.s31-bench.v3|{BOOT}|STALE99|{cmd}|9|complete\n'.encode())
        def send(event,result):
            self.seq+=1
            self.data.append(f'VP3|vp3.s31-bench.v3|{BOOT}|{rid}|{event}|{self.seq}|{result}\n'.encode())
        if cmd=='HELLO':send(cmd,f'board={m.BOARD};firmware={m.FIRMWARE};last=0')
        elif cmd=='AUDIO_RECORD':
            send(cmd,'started_local_only');send(cmd,'recorded_bytes=96000')
        elif cmd=='TOUCH_TEST':
            send(cmd,'awaiting_touch');send('TOUCH','observed')
        elif cmd=='CANCEL':send(cmd,'quiescent')
        else:send(cmd,'complete')
        return len(data)
    def read(self,size):
        if not self.pending and self.data:self.pending=self.data.pop(0)
        chunk=self.pending[:size];self.pending=self.pending[size:];return chunk
    def close(self):self.closed=True
class Tests(unittest.TestCase):
    def test_parse_positive(self):
        self.assertEqual(m.parse(f'VP3|vp3.s31-bench.v3|{BOOT}|ABCDEF12|STATUS|22|camera=1')['event'],'STATUS')
    def test_parse_rejects(self):
        for x in ('','VP3|vp3.s31-bench.v1|ABCDEF12|STATUS|1|ready',
                  f'VP3|vp3.s31-bench.v3|{BOOT}|ABCDEF12|STATUS|-1|ready',
                  f'VP3|vp3.s31-bench.v3|{BOOT}|ABCDEF12|STATUS|1|<script>',
                  f'VP3|vp3.s31-bench.v3|{BOOT}|ABCDEF12|STATUS|1|a\nVP3|vp3.s31-bench.v2|AAAAAA|STATUS|1|b',
                  'z'*600):
            with self.subTest(x=x):self.assertIsNone(m.parse(x))
    def test_ignores_stale_request_and_start_ack(self):
        with m.SerialBench('COM9',1,FakeSerial,lambda:'ABCDEF12') as session:
            records=session.execute('AUDIO_RECORD')
        self.assertEqual(len(records),2)
        self.assertTrue(m.operation_succeeded('AUDIO_RECORD',records))
        self.assertFalse(m.operation_succeeded('AUDIO_RECORD',records[:1]))
    def test_touch_requires_touch_event(self):
        with m.SerialBench('COM9',1,FakeSerial,lambda:'ABCDEF12') as session:
            self.assertTrue(m.operation_succeeded('TOUCH_TEST',session.execute('TOUCH_TEST')))
        self.assertFalse(m.operation_succeeded('TOUCH_TEST',[{'event':'TOUCH_TEST','result':'awaiting_touch'}]))
    def test_cannot_claim_camera_on_init(self):
        self.assertFalse(m.operation_succeeded('CAMERA_SHOT',[{'event':'CAMERA_SHOT','result':'started_local_only'}]))
        self.assertTrue(m.operation_succeeded('CAMERA_SHOT',[{'event':'CAMERA_SHOT','result':'frame_preview_shown'}]))
        self.assertFalse(m.operation_succeeded('CAMERA_SHOT',[{'event':'CAMERA_SHOT','result':'error=frame_unavailable'}]))
    def test_hello_identity(self):
        self.assertFalse(m.operation_succeeded('HELLO',[{'event':'HELLO','result':'board=other;firmware=0.2.0;boot=1234'}]))
        self.assertTrue(m.operation_succeeded('HELLO',[{'event':'HELLO','result':f'board={m.BOARD};firmware={m.FIRMWARE};last=0'}]))
    def test_report_unverified_physical(self):
        result=m.report('COM9','CAMERA_SHOT',[{'event':'CAMERA_SHOT','result':'frame_preview_shown'}])
        self.assertEqual(result['physical_acceptance'],'unverified')
        self.assertFalse(result['kit_identity_authenticated'])
        self.assertFalse(result['cloud_telemetry'])
    def test_no_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'report.json'
            m.safe_report_write(p,{'x':1})
            with self.assertRaises(FileExistsError):m.safe_report_write(p,{'x':2})
            self.assertIn('1',p.read_text())
    def test_no_automatic_open(self):
        client=m.SerialBench('COM9',1,FakeSerial,lambda:'ABCDEF12')
        self.assertIsNone(client.device)
    def test_input_validation(self):
        for v in ('', 'x'*129):
            with self.assertRaises(ValueError):m.SerialBench(v)
        with self.assertRaises(ValueError):m.SerialBench('COM9',0)
    def test_cancel_on_open_session(self):
        with m.SerialBench('COM9',1,FakeSerial,lambda:'ABCDEF12') as s:
            s.execute('HELLO')
            s.cancel()
            self.assertIsNotNone(s.device)
            self.assertFalse(s.device.closed)
        self.assertTrue(s.device is None)
    def test_success_does_not_mean_listened(self):
        self.assertTrue(m.operation_succeeded('SCREEN_TEST',[{'event':'SCREEN_TEST','result':'shown_operator_must_confirm'}]))
        self.assertEqual(m.report('COM9','SCREEN_TEST',[])['physical_acceptance'],'unverified')
if __name__=='__main__':unittest.main()

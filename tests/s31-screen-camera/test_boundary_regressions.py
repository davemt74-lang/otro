"""Behavioral regressions found by the independent bench-boundary review."""
import importlib.util
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location("boundary_bench",ROOT/"tools/s31-screen-camera/s31_bench.py")
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class UntrustedSerial:
    instances=[]
    def __init__(self,*args,**kwargs):
        self.writes=[];self.lines=[];self.closed=False
        self.__class__.instances.append(self)
    def reset_input_buffer(self):pass
    def write(self,data):
        self.writes.append(data)
        rid=data.decode().split("|")[1]
        cmd=data.decode().split("|")[2].strip()
        # A different board can claim success using the old protocol.
        self.lines.append(f"VP3|vp3.s31-bench.v2|{rid}|{cmd}|1|recorded_bytes=96000\n".encode())
        return len(data)
    def read(self,size):
        if not self.lines:return b""
        line=self.lines.pop(0);chunk=line[:size]
        if line[size:]:self.lines.insert(0,line[size:])
        return chunk
    def close(self):self.closed=True

class BoundaryTests(unittest.TestCase):
    def test_media_requires_current_known_board_handshake(self):
        with m.SerialBench("COM9",.2,UntrustedSerial,lambda:"ABCDEF12") as session:
            try:session.execute("AUDIO_RECORD")
            except m.ProtocolError:pass
        self.assertFalse(any(b"|AUDIO_RECORD" in wire for wire in UntrustedSerial.instances[-1].writes),
                         "Never send media commands before a compatible fresh handshake")
    def test_reports_with_errors_cannot_claim_software_success(self):
        records=[{"event":"AUDIO_RECORD","result":"recorded_bytes=96000"}]
        result=m.report("COM9","AUDIO_RECORD",records,error="Lost connection before reconciliation")
        self.assertFalse(result["software_response_valid"])
    def test_status_requires_recognized_state_not_arbitrary_result(self):
        self.assertFalse(m.operation_succeeded("STATUS",[{"event":"STATUS","result":"anything"}]))
    def test_only_explicit_local_serial_targets_are_accepted(self):
        for port in ('/dev/../../tmp/file','/dev/zero','/dev/sda','socket://host:23','COM5\\evil'):
            with self.subTest(port=port),self.assertRaises(ValueError):m.SerialBench(port)
    def test_bad_pcm_count_never_passes(self):
        for n in (1,3199,3201,96001):
            self.assertFalse(m.operation_succeeded("AUDIO_RECORD",[{"event":"AUDIO_RECORD","result":f"recorded_bytes={n}"}]))

if __name__=="__main__":unittest.main()

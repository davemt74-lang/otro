"""A requested host cancellation cannot turn into a later sensor command."""
import importlib.util
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('s31_cancel',ROOT/'tools/s31-screen-camera/s31_bench.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class CompatibleWire:
    def __init__(self,*args,**kwargs):self.writes=[];self.buffer=bytearray();self.sequence=0;self.on_read=None;self.compatible=True
    def reset_input_buffer(self):pass
    def close(self):pass
    def write(self,raw):
        self.writes.append(raw);parts=raw.decode().strip().split('|');request,command=parts[1:3];self.sequence+=1
        result={'HELLO':f'board={m.BOARD};firmware={m.FIRMWARE if self.compatible else "unknown"};last=0',
                'CANCEL':'quiescent','AUDIO_RECORD':'recorded_bytes=96000'}.get(command,'complete')
        self.buffer.extend(f'VP3|{m.PROTO}|{"A"*32}|{request}|{command}|{self.sequence}|{result}\n'.encode())
        return len(raw)
    def read(self,size):
        if self.on_read:
            callback=self.on_read;self.on_read=None;callback()
        result=bytes(self.buffer[:size]);del self.buffer[:size];return result
    def commands(self):return [raw.decode().split('|')[2].strip() for raw in self.writes]

class CancelHandshake(unittest.TestCase):
    def test_cancel_before_handshake_is_latched_without_sending_to_unknown_board(self):
        with m.SerialBench('COM9',.2,CompatibleWire) as session:
            session.cancel();self.assertEqual(session.device.writes,[])
            with self.assertRaises(m.ProtocolError):session.execute('AUDIO_RECORD')
            self.assertNotIn('AUDIO_RECORD',session.device.commands())
            self.assertEqual(session.device.commands(),['HELLO','CANCEL'])

    def test_cancel_during_hello_never_dispatches_media(self):
        errors=[]
        with m.SerialBench('COM9',.2,CompatibleWire) as session:
            def cancel():
                try:session.cancel()
                except Exception as exc:errors.append(exc)
            session.device.on_read=cancel
            try:session.execute('AUDIO_RECORD')
            except m.ProtocolError:pass
            self.assertNotIn('AUDIO_RECORD',session.device.commands())
            self.assertFalse(errors)

    def test_cancel_is_sent_once_and_cannot_be_undone_by_a_new_media_call(self):
        with m.SerialBench('COM9',.2,CompatibleWire) as session:
            session.execute('HELLO');session.cancel()
            with self.assertRaises(m.ProtocolError):session.execute('AUDIO_RECORD')
            self.assertTrue(m.operation_succeeded('CANCEL',session.execute('CANCEL')))
            self.assertEqual(session.device.commands(),['HELLO','CANCEL'])

    def test_incompatible_handshake_never_receives_queued_cancel_or_media(self):
        with m.SerialBench('COM9',.2,CompatibleWire) as session:
            session.device.compatible=False;session.cancel()
            with self.assertRaises(m.ProtocolError):session.execute('AUDIO_RECORD')
            self.assertEqual(session.device.commands(),['HELLO'])

    def test_direct_mutation_cannot_bypass_latched_cancel(self):
        with m.SerialBench('COM9',.2,CompatibleWire) as session:
            session.execute('HELLO');session.cancel()
            with self.assertRaises(m.ProtocolError):session.write('AUDIO_RECORD','MANUAL01')
            self.assertNotIn('AUDIO_RECORD',session.device.commands())

    def test_uncertain_cancel_write_is_never_retried(self):
        class PartialCancel(CompatibleWire):
            def write(self,raw):
                count=super().write(raw)
                return count-1 if b'|CANCEL|' in raw else count
        with m.SerialBench('COM9',.2,PartialCancel) as session:
            session.execute('HELLO')
            with self.assertRaises(m.ProtocolError):session.cancel()
            with self.assertRaises(m.ProtocolError):session.cancel()
            with self.assertRaises(m.ProtocolError):session.execute('AUDIO_RECORD')
            self.assertTrue(session.uncertain)
            self.assertEqual(session.device.commands(),['HELLO','CANCEL'])

    def test_status_started_before_a_failed_cancel_cannot_clear_uncertainty(self):
        class StatusAndPartial(CompatibleWire):
            def write(self,raw):
                count=super().write(raw)
                if b'|STATUS|' in raw:
                    self.buffer=self.buffer.replace(b'|complete\n',b'|display=1;touch=1;audio=1;camera=1;busy=0;clip=0;last=0;fault=0\n')
                return count-1 if b'|CANCEL|' in raw else count
        with m.SerialBench('COM9',.2,StatusAndPartial) as session:
            session.execute('HELLO')
            def failed_cancel():
                try:session.cancel()
                except m.ProtocolError:pass
            session.device.on_read=failed_cancel
            session.execute('STATUS')
            self.assertTrue(session.uncertain)
            self.assertEqual(session.command_sequence,1)

if __name__=='__main__':unittest.main()

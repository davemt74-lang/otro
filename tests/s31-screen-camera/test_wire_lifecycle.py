"""Real pyserial/PTY to compiled firmware logic; peripherals are hardware doubles."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('s31_wire',ROOT/'tools/s31-screen-camera/s31_bench.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

@unittest.skipUnless(os.name=='posix' and shutil.which('gcc'),'Linux PTY and C compiler; Windows host behavior tested separately')
class WireLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import serial
        cls.serial=serial
        cls.temp=tempfile.TemporaryDirectory();cls.binary=Path(cls.temp.name)/'s31-simulator'
        subprocess.run(['gcc','-std=gnu11','-Wall','-Wextra','-Werror',
            str(ROOT/'tests/s31-screen-camera/serial_simulator.c'),
            str(ROOT/'hardware/s31-screen-camera/main/s31_core.c'),
            '-I'+str(ROOT/'tests/s31-screen-camera'),'-I'+str(ROOT/'hardware/s31-screen-camera/main'),
            '-o',str(cls.binary)],check=True)
    @classmethod
    def tearDownClass(cls):cls.temp.cleanup()
    def test_actual_firmware_commands_and_replay_fences_over_serial(self):
        import pty,tty
        master,slave=pty.openpty();tty.setraw(slave);port=os.ttyname(slave)
        proc=subprocess.Popen([str(self.binary)],stdin=master,stdout=master,stderr=subprocess.PIPE)
        os.close(master)
        try:
            with m.SerialBench(port,1) as session:
                for command in ('HELLO','STATUS','AUDIO_RECORD','AUDIO_PLAY','AUDIO_CLEAR','CAMERA_SHOT','CAMERA_OFF','CANCEL','HELP'):
                    records=session.execute(command)
                    self.assertTrue(m.operation_succeeded(command,records),(command,records))
                self.assertEqual(session.command_sequence,6)
                # Direct stale-boot/replayed wire messages are rejected by the
                # actual C fence without starting another media operation.
                for boot,sequence in (('F'*32,7),(session.boot,6)):
                    wire=f'REQ|NEGATIVE01|AUDIO_RECORD|{boot}|{sequence}\n'.encode()
                    session.device.write(wire)
                    event=m.parse(session.device.readline().decode())
                    self.assertEqual(event['result'],'error=stale_boot_or_sequence')
                self.assertEqual(session.command_sequence,6)
                result=m.report(port,'STATUS',session.execute('STATUS'))
                self.assertFalse(result['kit_identity_authenticated']);self.assertFalse(result['cloud_telemetry'])
        finally:
            proc.terminate();proc.wait(timeout=3);proc.stderr.close();os.close(slave)

if __name__=='__main__':unittest.main()

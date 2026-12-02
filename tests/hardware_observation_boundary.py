"""Hardware-free adversarial checks of real native observation and wire paths."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
data=tempfile.TemporaryDirectory(prefix='vp3-hardware-observation-')
os.environ['HOMESERVER_DATA_DIR']=data.name
os.environ['VP3_OS_HARDWARE_ADAPTER']='disabled'
from app.services import hardware_adapters as adapters, vp3_os

class ObservationBoundary(unittest.TestCase):
    def tearDown(self):vp3_os.clear_reported_hardware()

    def test_controller_boolean_fields_reject_ambiguous_values(self):
        fields={'microphone':['present','ready'],'agent_button':['pressed'],
                'privacy_switch':['engaged','physical_disconnect','microphone_powered'],
                'presence_sensor':['occupied']}
        for component,names in fields.items():
            for name in names:
                for value in ('false','true',0,1,[],{},None):
                    if name=='microphone_powered' and value is None:continue
                    with self.subTest(component=component,field=name,value=value):
                        with self.assertRaises(adapters.HardwareAdapterError):
                            adapters.normalize_controller_message({'type':'state','seq':1,'components':{component:{name:value}}})

    def test_false_stays_false_and_unknown_power_stays_unknown(self):
        for power in (False,True,None):
            result=adapters.normalize_controller_message({'type':'state','seq':1,'components':{
                'privacy_switch':{'present':True,'ready':True,'engaged':False,'physical_disconnect':False,'microphone_powered':power}}})
            row=result['components']['privacy_switch']
            self.assertIs(row['engaged'],False);self.assertIs(row['physical_disconnect'],False)
            self.assertIs(row['microphone_powered'],power)

    def test_driver_hook_cannot_claim_physical_cut_from_text(self):
        for field in ('engaged','physical_disconnect','microphone_powered'):
            with self.subTest(field=field),self.assertRaises(ValueError):
                vp3_os.report_hardware_state('privacy_switch',present=True,ready=True,metadata={field:'false'})
        for present,ready in (('false',True),(True,1)):
            with self.assertRaises(ValueError):vp3_os.report_hardware_state('microphone',present=present,ready=ready)
        self.assertFalse(vp3_os.hardware_inventory()['privacy_switch']['present'])

    def test_complete_frame_is_validated_before_any_observation_changes(self):
        manager=adapters.HardwareAdapterManager()
        manager.handle_message({'type':'hello','protocol':adapters.HARDWARE_PROTOCOL,'controller_id':'fixture',
                               'components':['microphone','privacy_switch'],'capabilities':[]})
        with self.assertRaises(adapters.HardwareAdapterError):
            manager.handle_message({'type':'state','seq':1,'components':{
                'microphone':{'present':True,'ready':True},'privacy_switch':{'physical_disconnect':'false'}}})
        self.assertFalse(vp3_os.hardware_inventory()['microphone']['ready'])

    def test_missing_declared_privacy_state_blocks_microphone_readiness(self):
        manager=adapters.HardwareAdapterManager()
        manager.handle_message({'type':'hello','protocol':adapters.HARDWARE_PROTOCOL,'controller_id':'fixture',
                               'components':['microphone','privacy_switch'],'capabilities':[]})
        manager.handle_message({'type':'state','seq':1,'components':{'microphone':{'present':True,'ready':True}}})
        self.assertFalse(vp3_os.hardware_inventory()['microphone']['ready'])
        self.assertEqual(manager.status()['state'],'hardware_fault')

    def test_ready_privacy_switch_requires_explicit_current_position(self):
        with self.assertRaises(adapters.HardwareAdapterError):
            adapters.normalize_controller_message({'type':'state','seq':1,'components':{'privacy_switch':{'present':True,'ready':True}}})

    def test_duplicate_keys_and_non_json_numbers_rejected_by_actual_reader(self):
        class Wire:
            def __init__(self,line):self.line=line
            def readline(self,size):
                if self.line is None:raise AssertionError('Malformed frame was accepted')
                line=self.line;self.line=None;return line
        hello={'type':'hello','protocol':adapters.HARDWARE_PROTOCOL,'controller_id':'fixture','components':[],'capabilities':[]}
        lines=[json.dumps(hello)[:-1]+',"protocol":"vp3-hw-v1"}',
               json.dumps(hello)[:-1]+',"extra":NaN}',json.dumps(hello)[:-1]+',"extra":Infinity}']
        for line in lines:
            with self.subTest(line=line),self.assertRaises(adapters.HardwareAdapterError):
                adapters.HardwareAdapterManager()._read_loop(Wire(line.encode()+b'\n'))

if __name__=='__main__':unittest.main()

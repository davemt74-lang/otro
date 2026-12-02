from pathlib import Path
import json,unittest
BASE=Path(__file__).resolve().parents[1]
if not (BASE/'hardware'/'s31-screen-camera').is_dir():BASE=BASE.parent
class SourceContract(unittest.TestCase):
  def test_target_and_bsp(self):
    self.assertIn('esp32s31',(BASE/'hardware/s31-screen-camera/sdkconfig.defaults').read_text())
    self.assertIn('==1.1.0',(BASE/'hardware/s31-screen-camera/main/idf_component.yml').read_text())
    self.assertIn('>=6.1.0',(BASE/'hardware/s31-screen-camera/main/idf_component.yml').read_text())
  def test_camera_requires_command(self):
    s=(BASE/'hardware/s31-screen-camera/main/main.c').read_text()
    self.assertIn('CAMERA_SHOT',s);self.assertIn('VIDIOC_DQBUF',s)
    self.assertIn('VIDIOC_STREAMOFF',s);self.assertIn('O_NONBLOCK',s)
    self.assertNotIn('esp_wifi_start(',s)
  def test_audio_real_io(self):
    s=(BASE/'hardware/s31-screen-camera/main/main.c').read_text()
    self.assertIn('esp_codec_dev_read(',s);self.assertIn('esp_codec_dev_write(',s)
    self.assertIn('AUDIO_RECORD',s);self.assertIn('AUDIO_PLAY',s)
  def test_no_cloud_claim(self):
    s=(BASE/'hardware/s31-screen-camera/main/main.c').read_text()
    for bad in ('esp_http_client','cloud_token','tracky_api','cloud_authenticated'):self.assertNotIn(bad,s)
    status=json.loads((BASE/'RELEASE-STATUS.json' if (BASE/'RELEASE-STATUS.json').exists() else BASE/'hardware/s31-screen-camera/RELEASE-STATUS.json').read_text())
    self.assertEqual(status['physical_acceptance'],'unverified')
  def test_board_support(self):
    s=(BASE/'hardware/s31-screen-camera/main/main.c').read_text()
    for name in ('bsp_display_backlight_on','bsp_display_get_input_dev','bsp_audio_codec_microphone_init','bsp_camera_start'):
      self.assertIn(name,s)
if __name__=='__main__':unittest.main()

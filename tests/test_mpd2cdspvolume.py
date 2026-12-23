"""
Unit tests for mpd2cdspvolume.

Run from the repository root with:
    python3 -m pytest tests
"""
import os
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mpd2cdspvolume as m  # noqa: E402


# ----------------------------------------------------------------------------
# Volume curve

# Reference values generated with calcMappedDbVol() from moOde www/inc/cdsp.php
# (dynamic_range, volume %, dB)
MOODE_REFERENCE = [
    (30, 0, -120), (30, 1, -47), (30, 5, -33.020599913279625), (30, 9, -27.915149811213507),
    (30, 10, -27), (30, 11, -26.7), (30, 25, -22.5), (30, 50, -15), (30, 75, -7.5),
    (30, 99, -0.3), (30, 100, 0),
    (60, 0, -120), (60, 1, -74), (60, 5, -60.020599913279625), (60, 9, -54.915149811213496),
    (60, 10, -54), (60, 11, -53.4), (60, 25, -45), (60, 50, -30), (60, 75, -15),
    (60, 99, -0.6), (60, 100, 0),
    (90, 0, -120), (90, 1, -101), (90, 5, -87.02059991327963), (90, 9, -81.91514981121351),
    (90, 10, -81), (90, 11, -80.1), (90, 25, -67.5), (90, 50, -45), (90, 75, -22.5),
    (90, 99, -0.9), (90, 100, 0),
]


@pytest.mark.parametrize('dynamic_range, volume, expected', MOODE_REFERENCE)
def test_lin_vol_curve_matches_moode(dynamic_range, volume, expected):
    assert m.lin_vol_curve(volume, dynamic_range) == pytest.approx(expected, abs=1e-9)


def test_lin_vol_curve_default_dynamic_range():
    assert m.DEFAULT_DYNAMIC_RANGE == 60.0
    assert m.lin_vol_curve(50) == pytest.approx(-30.0)


@pytest.mark.parametrize('dynamic_range', [30, 60, 90])
def test_lin_vol_curve_is_monotonic(dynamic_range):
    values = [m.lin_vol_curve(v, dynamic_range) for v in range(0, 101)]
    assert all(b > a for a, b in zip(values, values[1:]))


# ----------------------------------------------------------------------------
# MPD status handling

class Recorder:
    def __init__(self, result=True):
        self.calls = []
        self.result = result

    def __call__(self, volume_db):
        self.calls.append(volume_db)
        return self.result


def make_monitor(callback=None, **kwargs):
    return m.MPDMixerMonitor(callback=callback, **kwargs)


def test_monitor_default_dynamic_range_and_offset():
    monitor = make_monitor()
    assert monitor._dynamic_range == 60.0
    assert monitor._volume_offset == 0.0


def test_monitor_dynamic_range_zero_is_not_replaced():
    # 0 is rejected by get_config(); the monitor itself must not silently change a given value
    monitor = make_monitor(dynamic_range=45.0, volume_offset=0.0)
    assert monitor._dynamic_range == 45.0


@pytest.mark.parametrize('status', [
    {},                       # MPD >= 0.23 leaves out volume when no mixer is available
    {'volume': '-1'},         # older MPD
    {'volume': 'garbage'},
    {'volume': None},
])
def test_status_without_volume_returns_false(status):
    callback = Recorder()
    monitor = make_monitor(callback)
    assert monitor._handle_mpd_status(status) is False
    assert callback.calls == []


def test_status_volume_change_calls_callback():
    callback = Recorder()
    monitor = make_monitor(callback, dynamic_range=60)
    assert monitor._handle_mpd_status({'volume': '50'}) is True
    assert callback.calls == [pytest.approx(-30.0)]
    assert monitor._volume == 50


def test_status_unchanged_volume_returns_false():
    callback = Recorder()
    monitor = make_monitor(callback)
    monitor._handle_mpd_status({'volume': '50'})
    assert monitor._handle_mpd_status({'volume': '50'}) is False
    assert len(callback.calls) == 1


def test_status_volume_offset_is_subtracted():
    callback = Recorder()
    monitor = make_monitor(callback, dynamic_range=60, volume_offset=6)
    monitor._handle_mpd_status({'volume': '50'})
    assert callback.calls == [pytest.approx(-36.0)]


def test_status_loop_terminates_when_volume_disappears():
    """ The loop in run_monitor() must end when the volume is no longer reported. """
    callback = Recorder()
    monitor = make_monitor(callback)
    statuses = iter([{'volume': '40'}, {}, {'volume': '40'}])
    status = next(statuses)
    loops = 0
    while monitor._handle_mpd_status(status):
        status = next(statuses)
        loops += 1
        assert loops < 10
    assert loops == 1


# ----------------------------------------------------------------------------
# State file handling

VALID_STATE = {
    'config_path': '/usr/share/camilladsp/working_config.yml',
    'mute': [True, False, False, False, False],
    'volume': [-20.0, -6.0, -6.0, -6.0, -6.0],
}


@pytest.fixture
def state_file(tmp_path):
    return tmp_path / 'statefile.yml'


@pytest.fixture
def updater(state_file):
    return m.CamillaDSPVolumeUpdater(state_file, port=1)


def write_yaml(path, data):
    path.write_text(yaml.dump(data, indent=8, explicit_start=True))


def read_yaml(path):
    return yaml.safe_load(path.read_text())


def test_template_is_safe():
    assert m.CamillaDSPVolumeUpdater.CDSP_STATE_TEMPLATE['volume'][0] == m.DEFAULT_STATE_VOLUME
    assert m.DEFAULT_STATE_VOLUME < 0


def test_missing_state_file_is_created_with_safe_volume(updater, state_file):
    assert updater.check_cdsp_statefile() is True
    state = read_yaml(state_file)
    assert state['volume'][0] == m.DEFAULT_STATE_VOLUME
    assert state['mute'] == [False] * 5


@pytest.mark.parametrize('content', ['', 'not: [valid', '- just\n- a list\n', 'foo: bar\n'])
def test_invalid_state_file_is_repaired(updater, state_file, content):
    state_file.write_text(content)
    assert updater.check_cdsp_statefile() is True
    state, valid = updater.read_state()
    assert valid is True
    assert state['volume'][0] == m.DEFAULT_STATE_VOLUME


def test_partial_state_file_keeps_valid_parts(updater, state_file):
    write_yaml(state_file, {'config_path': '/my/config.yml', 'mute': [True, False], 'volume': [-12, -1, -2, -3, -4]})
    assert updater.check_cdsp_statefile() is True
    state = read_yaml(state_file)
    assert state['config_path'] == '/my/config.yml'
    assert state['mute'] == [False] * 5                       # invalid -> template
    assert state['volume'] == [-12.0, -1.0, -2.0, -3.0, -4.0]  # valid -> kept


def test_unknown_keys_are_removed(updater, state_file):
    # CamillaDSP uses deny_unknown_fields, an extra key makes it reject the whole file
    write_yaml(state_file, dict(VALID_STATE, extra='x'))
    assert updater.check_cdsp_statefile() is True
    assert set(read_yaml(state_file).keys()) == {'config_path', 'mute', 'volume'}


@pytest.mark.parametrize('volume', [
    [float('nan'), 0, 0, 0, 0],
    [float('inf'), 0, 0, 0, 0],
    [True, 0, 0, 0, 0],
    ['-10', 0, 0, 0, 0],
    [-10, 0, 0, 0],
])
def test_invalid_volumes_are_rejected(volume):
    state, valid = m.CamillaDSPVolumeUpdater.parse_state(dict(VALID_STATE, volume=volume))
    assert valid is False
    assert state['volume'] == m.CamillaDSPVolumeUpdater.CDSP_STATE_TEMPLATE['volume']


def test_config_path_null_is_valid():
    state, valid = m.CamillaDSPVolumeUpdater.parse_state(dict(VALID_STATE, config_path=None))
    assert valid is True
    assert state['config_path'] is None


def test_valid_state_file_is_not_rewritten(updater, state_file):
    write_yaml(state_file, VALID_STATE)
    mtime = state_file.stat().st_mtime_ns
    inode = state_file.stat().st_ino
    assert updater.check_cdsp_statefile() is True
    assert state_file.stat().st_mtime_ns == mtime
    assert state_file.stat().st_ino == inode


def test_update_keeps_mute_and_other_faders(updater, state_file):
    write_yaml(state_file, VALID_STATE)
    assert updater.update_cdsp_statefile(-42.5) is True
    state = read_yaml(state_file)
    assert state['volume'] == [-42.5, -6.0, -6.0, -6.0, -6.0]
    assert state['mute'] == VALID_STATE['mute']               # mute untouched
    assert state['config_path'] == VALID_STATE['config_path']


def test_update_can_set_mute(updater, state_file):
    write_yaml(state_file, VALID_STATE)
    updater.update_cdsp_statefile(-10.0, main_mute=False)
    assert read_yaml(state_file)['mute'][0] is False


def test_template_is_not_modified(updater, state_file):
    before = [list(m.CamillaDSPVolumeUpdater.CDSP_STATE_TEMPLATE['volume']),
              list(m.CamillaDSPVolumeUpdater.CDSP_STATE_TEMPLATE['mute'])]
    updater.update_cdsp_statefile(-3.0, main_mute=True)       # file doesn't exist -> template is used
    after = [m.CamillaDSPVolumeUpdater.CDSP_STATE_TEMPLATE['volume'],
             m.CamillaDSPVolumeUpdater.CDSP_STATE_TEMPLATE['mute']]
    assert before == after


def test_write_is_atomic_and_leaves_no_temp_files(updater, state_file):
    write_yaml(state_file, VALID_STATE)
    inode = state_file.stat().st_ino
    updater.update_cdsp_statefile(-1.0)
    assert state_file.stat().st_ino != inode                  # replaced, not rewritten in place
    assert [p.name for p in state_file.parent.iterdir()] == [state_file.name]
    assert oct(state_file.stat().st_mode & 0o777) == oct(0o644)


def test_written_format_is_compatible_with_moode(updater, state_file):
    """ moOde getCDSPVol()/setCDSPVolTo0dB() use grep/sed on '- <value>' lines below 'volume:' """
    updater.update_cdsp_statefile(-23.5)
    lines = state_file.read_text().splitlines()
    assert lines[0] == '---'
    idx = lines.index('volume:')
    assert lines[idx + 1] == '- -23.5'


@pytest.mark.skipif(os.geteuid() == 0, reason='root ignores directory permissions')
def test_write_without_permission_returns_false(tmp_path):
    readonly = tmp_path / 'ro'
    readonly.mkdir()
    readonly.chmod(0o555)
    try:
        updater = m.CamillaDSPVolumeUpdater(readonly / 'statefile.yml', port=1)
        assert updater.check_cdsp_statefile() is False
        assert updater.update_cdsp_statefile(-10.0) is False
    finally:
        readonly.chmod(0o755)


def test_missing_directory_returns_false(tmp_path):
    updater = m.CamillaDSPVolumeUpdater(tmp_path / 'missing' / 'statefile.yml', port=1)
    assert updater.check_cdsp_statefile() is False
    assert updater.update_cdsp_statefile(-10.0) is False


def test_no_state_file_configured():
    updater = m.CamillaDSPVolumeUpdater(None, port=1)
    assert updater.check_cdsp_statefile() is True
    assert updater.update_cdsp_statefile(-10.0) is False


def test_cdsp_not_running_writes_state_file(updater, state_file):
    # port 1: nothing listens, connect fails with ConnectionRefusedError
    write_yaml(state_file, VALID_STATE)
    assert updater.update_cdsp_volume(-17.0) is False
    assert read_yaml(state_file)['volume'][0] == -17.0


# ----------------------------------------------------------------------------
# CamillaDSP version check

class FakeCdsp:
    def __init__(self, version):
        self._version = version
        self.connected = False
        self.set_volumes = []
        outer = self

        class Versions:
            def camilladsp(self):
                return outer._version

        class Volume:
            def set_main_volume(self, value):
                outer.set_volumes.append(value)

        self.versions = Versions()
        self.volume = Volume()

    def connect(self):
        self.connected = True

    def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected


@pytest.mark.parametrize('version', [('4', '0', '0'), ('5', '0', '0-beta.3')])
def test_supported_cdsp_version_sets_volume(updater, version):
    updater._cdsp = FakeCdsp(version)
    assert updater.update_cdsp_volume(-12.0) is True
    assert updater._cdsp.set_volumes == [-12.0]


@pytest.mark.parametrize('version', [('3', '1', '0'), ('2', '0', '3'), None, ('x', '', '')])
def test_unsupported_cdsp_version_is_refused(updater, state_file, version):
    updater._cdsp = FakeCdsp(version)
    assert updater.update_cdsp_volume(-12.0) is True
    assert updater._cdsp.set_volumes == []
    assert updater._cdsp.connected is False
    assert not state_file.exists()


def test_camilla_error_is_handled(updater, state_file):
    fake = FakeCdsp(('5', '0', '0'))

    def refuse(value):
        raise m.CamillaError('refused')
    fake.volume.set_main_volume = refuse
    updater._cdsp = fake
    assert updater.update_cdsp_volume(-12.0) is False
    assert not state_file.exists()


# ----------------------------------------------------------------------------
# Config file

def write_config(tmp_path, body):
    path = tmp_path / 'mpd2cdspvolume.config'
    path.write_text('[default]\n' + body)
    return path


def test_config_values(tmp_path):
    path = write_config(tmp_path, 'dynamic_range = 60.5\nvolume_offset = 3\n')
    assert m.get_config(path) == (60.5, 3.0)


def test_config_missing_values(tmp_path):
    path = write_config(tmp_path, '')
    assert m.get_config(path) == (None, None)


@pytest.mark.parametrize('body', ['dynamic_range = 0\n', 'dynamic_range = -10\n',
                                  'dynamic_range = abc\n', 'volume_offset = nan\n'])
def test_config_invalid_values(tmp_path, body):
    path = write_config(tmp_path, body)
    with pytest.raises(ValueError):
        m.get_config(path)


def test_shipped_config_is_valid():
    path = Path(__file__).resolve().parent.parent / 'etc' / 'mpd2cdspvolume.config'
    assert m.get_config(path) == (60.0, 0.0)


def test_camilladsp_library_supported():
    assert m.check_camilladsp_library() is True

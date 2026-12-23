"""
Tests for the sync from CamillaDSP to MPD (reverse sync).

Run from the repository root with:
    python3 -m pytest tests
"""
import asyncio
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mpd2cdspvolume as m  # noqa: E402
from fake_mpd import FakeMPD  # noqa: E402


async def async_wait_for(condition, timeout=5.0, interval=0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        await asyncio.sleep(interval)
    return condition()


# ----------------------------------------------------------------------------
# Inverse volume curve

@pytest.mark.parametrize('dynamic_range', [10, 30, 45.5, 60, 90])
def test_inverse_curve_round_trip(dynamic_range):
    for volume in range(0, 101):
        volume_db = m.lin_vol_curve(volume, dynamic_range)
        assert round(m.inv_vol_curve(volume_db, dynamic_range)) == volume


@pytest.mark.parametrize('dynamic_range', [30, 60, 90])
def test_inverse_curve_is_exact_inverse(dynamic_range):
    for volume in (0.5, 5, 9.99, 10, 10.01, 33.3, 50, 99.9):
        assert m.inv_vol_curve(m.lin_vol_curve(volume, dynamic_range), dynamic_range) == pytest.approx(volume)


@pytest.mark.parametrize('volume_db, expected', [
    (0.0, 100.0), (3.0, 100.0), (50.0, 100.0),     # at or above 0 dB
    (-150.0, 0.0), (-500.0, 0.0),                  # below the range
    (float('nan'), 0.0), (float('-inf'), 0.0), (float('inf'), 100.0),
])
def test_inverse_curve_clamps(volume_db, expected):
    assert m.inv_vol_curve(volume_db, 60) == pytest.approx(expected, abs=0.01)


@pytest.mark.parametrize('volume_offset', [0, 3, 10.5])
def test_db_to_mpd_round_trip_with_offset(volume_offset):
    sync = m.VolumeSync(dynamic_range=60, volume_offset=volume_offset)
    for volume in range(0, 101):
        assert sync.db_to_mpd(sync.mpd_to_db(volume)) == volume


# ----------------------------------------------------------------------------
# VolumeSync.on_cdsp_volume

def synced(volume=67, state='play', **kwargs):
    sync = m.VolumeSync(dynamic_range=60, **kwargs)
    sync.on_mpd_status({'volume': str(volume), 'state': state})     # MPD 67 % -> -19.8 dB sent to CamillaDSP
    return sync


def test_cdsp_change_gives_mpd_volume():
    sync = synced()
    assert sync.on_cdsp_volume(-30.0) == 50


def test_cdsp_echo_of_own_volume_is_ignored():
    sync = synced()
    assert sync.on_cdsp_volume(-19.8) is None
    assert sync.on_cdsp_volume(-19.78) is None      # float32 rounding by CamillaDSP


def test_cdsp_volume_mapping_to_same_mpd_volume_is_ignored():
    sync = synced()
    # -19.6 dB maps to 67 % (like -19.8 dB): MPD stays, CamillaDSP keeps its exact value
    assert sync.db_to_mpd(-19.6) == 67
    assert sync.on_cdsp_volume(-19.6) is None


def test_mpd_event_after_reverse_sync_is_not_sent_back():
    sync = synced()
    assert sync.on_cdsp_volume(-23.3) == 61
    # MPD reports the volume that was just set: nothing to send to CamillaDSP, so -23.3 dB stays
    assert sync.on_mpd_status({'volume': '61', 'state': 'play'}) is None


def test_cdsp_save_after_reverse_sync_is_ignored():
    sync = synced()
    sync.on_cdsp_volume(-23.3)
    assert sync.on_cdsp_volume(-23.3) is None       # CamillaDSP saves the state file again


def test_mpd_change_after_reverse_sync_is_sent():
    sync = synced()
    sync.on_cdsp_volume(-23.3)
    assert sync.on_mpd_status({'volume': '62', 'state': 'play'}) == pytest.approx(-22.8)


def test_cdsp_volume_ignored_when_mpd_volume_unknown():
    sync = m.VolumeSync()
    assert sync.on_cdsp_volume(-30.0) is None
    sync.on_mpd_status({'volume': '50', 'state': 'play'})
    sync.reset()                                    # MPD reconnect
    assert sync.on_cdsp_volume(-20.0) is None


def test_cdsp_volume_with_offset():
    sync = synced(volume=67, volume_offset=6)       # 67 % -> -25.8 dB
    assert sync.on_cdsp_volume(-36.0) == 50         # -36 dB + 6 dB offset = -30 dB = 50 %


def test_cdsp_volume_above_range_gives_100():
    sync = synced()
    assert sync.on_cdsp_volume(5.0) == 100


@pytest.mark.parametrize('state', ['stop', 'pause', None])
def test_cdsp_volume_ignored_when_mpd_not_playing(state):
    """ Another source (e.g. Bluetooth with its own CamillaDSP volume) must not change the MPD volume """
    sync = synced(state=state)
    assert sync.on_cdsp_volume(-10.0) is None


def test_cdsp_volume_synced_again_when_mpd_plays():
    sync = synced(state='stop')
    assert sync.on_cdsp_volume(-30.0) is None
    sync.on_mpd_status({'volume': '67', 'state': 'play'})      # player event, volume unchanged
    assert sync.on_cdsp_volume(-30.0) == 50


def test_mpd_state_is_updated_without_volume_change():
    sync = synced(state='play')
    assert sync.on_mpd_status({'volume': '67', 'state': 'stop'}) is None
    assert sync.on_cdsp_volume(-30.0) is None


def test_cdsp_volume_not_finite_is_ignored():
    sync = synced()
    assert sync.on_cdsp_volume(float('nan')) is None


# ----------------------------------------------------------------------------
# FileWatcher (inotify)

class Counter:
    def __init__(self):
        self.count = 0

    def __call__(self):
        self.count += 1


def run_watcher(path, scenario):
    async def main():
        counter = Counter()
        watcher = m.FileWatcher(path, counter)
        watcher.start()
        try:
            await scenario(counter)
        finally:
            watcher.stop()
    asyncio.run(main())


def test_file_watcher_sees_write_in_place(tmp_path):
    """ CamillaDSP opens the file with truncate and writes it """
    path = tmp_path / 'statefile.yml'
    path.write_text('a')

    async def scenario(counter):
        with open(path, 'w') as f:
            f.write('b')
        assert await async_wait_for(lambda: counter.count == 1)

    run_watcher(path, scenario)


def test_file_watcher_sees_atomic_replace(tmp_path):
    path = tmp_path / 'statefile.yml'
    path.write_text('a')

    async def scenario(counter):
        tmp = tmp_path / '.statefile.yml.tmp'
        tmp.write_text('b')
        os.replace(tmp, path)
        assert await async_wait_for(lambda: counter.count == 1)

    run_watcher(path, scenario)


def test_file_watcher_sees_state_file_update(tmp_path):
    path = tmp_path / 'statefile.yml'
    updater = m.CamillaDSPVolumeUpdater(path, port=1)
    updater.check_cdsp_statefile()

    async def scenario(counter):
        updater.update_cdsp_statefile(-12.0)
        assert await async_wait_for(lambda: counter.count >= 1)

    run_watcher(path, scenario)


def test_file_watcher_ignores_other_files_and_reads(tmp_path):
    path = tmp_path / 'statefile.yml'
    path.write_text('a')

    async def scenario(counter):
        (tmp_path / 'other.yml').write_text('x')
        path.read_text()
        await asyncio.sleep(0.2)
        assert counter.count == 0

    run_watcher(path, scenario)


def test_file_watcher_missing_directory_raises(tmp_path):
    async def main():
        watcher = m.FileWatcher(tmp_path / 'missing' / 'statefile.yml', Counter())
        with pytest.raises(OSError):
            watcher.start()
    asyncio.run(main())


def test_file_watcher_parse_names():
    def event(name: bytes, padded: int):
        return m.FileWatcher._EVENT.pack(1, 8, 0, padded) + name.ljust(padded, b'\0')
    data = event(b'statefile.yml', 16) + event(b'other', 16) + event(b'', 0)
    assert m.FileWatcher.parse_names(data) == [b'statefile.yml', b'other', b'']


# ----------------------------------------------------------------------------
# CamillaDSPVolumeWatcher

def test_volume_watcher_reads_once_after_burst(tmp_path):
    path = tmp_path / 'statefile.yml'
    path.write_text('a')
    reads, volumes = [], []

    def read_volume():
        reads.append(time.monotonic())
        return -25.0

    async def main():
        watcher = m.CamillaDSPVolumeWatcher(path, read_volume, volumes.append, debounce=0.1)
        task = asyncio.create_task(watcher.run())
        await asyncio.sleep(0.1)
        for i in range(5):
            path.write_text(str(i))
            await asyncio.sleep(0.02)
        assert await async_wait_for(lambda: volumes == [-25.0])
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(main())
    assert len(reads) == 1


def test_volume_watcher_ignores_unreadable_cdsp(tmp_path):
    path = tmp_path / 'statefile.yml'
    path.write_text('a')
    volumes = []

    async def main():
        watcher = m.CamillaDSPVolumeWatcher(path, lambda: None, volumes.append, debounce=0.05)
        task = asyncio.create_task(watcher.run())
        await asyncio.sleep(0.1)
        path.write_text('b')
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(main())
    assert volumes == []


def test_volume_watcher_without_directory_keeps_running(tmp_path):
    async def main():
        watcher = m.CamillaDSPVolumeWatcher(tmp_path / 'missing' / 'statefile.yml', lambda: None, print)
        task = asyncio.create_task(watcher.run())
        await asyncio.sleep(0.2)
        assert not task.done()          # one-way sync must continue
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(main())


# ----------------------------------------------------------------------------
# Complete two-way sync with a fake MPD and a fake CamillaDSP

class FakeCamillaDSP(m.CamillaDSPVolumeUpdater):
    """ CamillaDSPVolumeUpdater with a simulated CamillaDSP that saves the state file like the real one """
    def __init__(self, state_file: Path, volume: float = -30.0):
        super().__init__(state_file, port=1)
        self.running = True
        self.volume = volume
        self.set_calls = []
        self.update_delay = 0.0
        self.check_cdsp_statefile()
        self.save()

    def save(self):
        """ CamillaDSP writes the state file in place """
        state, _ = self.read_state()
        state['volume'][0] = self.volume
        import yaml
        with open(self.volume_state_file, 'w') as f:
            f.write(yaml.dump(state))

    def user_sets_volume(self, volume_db: float):
        """ Volume change in CamillaDSP by someone else (e.g. CamillaGUI) """
        self.volume = volume_db
        self.save()

    def read_cdsp_volume(self):
        return self.volume if self.running else None

    def update_cdsp_volume(self, volume_db, write_state=True):
        time.sleep(self.update_delay)
        if not self.running:
            if write_state:
                self.update_cdsp_statefile(volume_db)
            return False
        self.set_calls.append(volume_db)
        self.volume = volume_db
        self.save()
        return True


@pytest.fixture
def fake_mpd():
    server = FakeMPD(volume=67)
    server.start()
    yield server
    server.close()


def run_two_way(tmp_path, fake_mpd, scenario, sync_direction=m.SYNC_BOTH, cdsp_volume=-30.0):
    cdsp = FakeCamillaDSP(tmp_path / 'statefile.yml', volume=cdsp_volume)
    sync = m.VolumeSync(dynamic_range=60)

    async def main():
        stop = asyncio.Event()
        app = asyncio.create_task(m.run_app(cdsp, sync, mpd_port=fake_mpd.port, sync_direction=sync_direction,
                                            stop=stop, monitor_options={'reconnect_delay_min': 0.1}))
        try:
            await scenario(cdsp)
        finally:
            stop.set()
            assert await asyncio.wait_for(app, 5) == 0

    asyncio.run(main())
    return cdsp


def test_two_way_start_syncs_mpd_to_cdsp(tmp_path, fake_mpd):
    async def scenario(cdsp):
        assert await async_wait_for(lambda: cdsp.set_calls == [pytest.approx(-19.8)])
        await asyncio.sleep(0.5)            # state file event of our own volume
        assert fake_mpd.setvol_requests == []

    run_two_way(tmp_path, fake_mpd, scenario)


def test_two_way_cdsp_change_is_synced_to_mpd_without_echo(tmp_path, fake_mpd):
    async def scenario(cdsp):
        assert await async_wait_for(lambda: len(cdsp.set_calls) == 1)
        await asyncio.sleep(0.3)
        cdsp.user_sets_volume(-23.3)
        assert await async_wait_for(lambda: fake_mpd.volume == 61)
        await asyncio.sleep(0.5)
        assert fake_mpd.setvol_requests == [61]
        assert cdsp.set_calls == [pytest.approx(-19.8)]     # -23.3 dB is not overwritten by -23.4 dB
        assert cdsp.volume == -23.3

    run_two_way(tmp_path, fake_mpd, scenario)


def test_two_way_mpd_change_after_cdsp_change(tmp_path, fake_mpd):
    async def scenario(cdsp):
        assert await async_wait_for(lambda: len(cdsp.set_calls) == 1)
        await asyncio.sleep(0.3)
        cdsp.user_sets_volume(-30.0)
        assert await async_wait_for(lambda: fake_mpd.volume == 50)
        await asyncio.sleep(0.3)
        fake_mpd.set_volume(75)
        assert await async_wait_for(lambda: cdsp.volume == pytest.approx(-15.0))
        await asyncio.sleep(0.5)
        assert fake_mpd.volume == 75
        assert fake_mpd.setvol_requests == [50]

    run_two_way(tmp_path, fake_mpd, scenario)


def test_two_way_small_cdsp_change_keeps_mpd(tmp_path, fake_mpd):
    async def scenario(cdsp):
        assert await async_wait_for(lambda: len(cdsp.set_calls) == 1)
        await asyncio.sleep(0.3)
        cdsp.user_sets_volume(-19.6)        # still 67 %
        await asyncio.sleep(0.5)
        assert fake_mpd.setvol_requests == []
        assert cdsp.volume == -19.6

    run_two_way(tmp_path, fake_mpd, scenario)


def test_two_way_ignores_state_file_changes_while_cdsp_down(tmp_path, fake_mpd):
    async def scenario(cdsp):
        assert await async_wait_for(lambda: len(cdsp.set_calls) == 1)
        cdsp.running = False
        await asyncio.sleep(0.3)
        cdsp.update_cdsp_statefile(0.0)     # e.g. moOde setCDSPVolTo0dB() while CamillaDSP is stopped
        fake_mpd.set_volume(60)             # our own fallback write
        await asyncio.sleep(0.5)
        assert fake_mpd.setvol_requests == []
        assert fake_mpd.volume == 60

    run_two_way(tmp_path, fake_mpd, scenario)


def test_two_way_ignores_cdsp_changes_when_mpd_not_playing(tmp_path, fake_mpd):
    """ e.g. Bluetooth: moOde stops MPD and sets the CamillaDSP volume to the Bluetooth maximum """
    async def scenario(cdsp):
        assert await async_wait_for(lambda: len(cdsp.set_calls) == 1)
        fake_mpd.set_state('stop')
        await asyncio.sleep(0.3)
        cdsp.user_sets_volume(0.0)
        await asyncio.sleep(0.6)
        assert fake_mpd.setvol_requests == []
        assert fake_mpd.volume == 67
        fake_mpd.set_state('play')
        await asyncio.sleep(0.3)
        cdsp.user_sets_volume(-30.0)
        assert await async_wait_for(lambda: fake_mpd.volume == 50)

    run_two_way(tmp_path, fake_mpd, scenario)


def test_one_way_ignores_cdsp_changes(tmp_path, fake_mpd):
    async def scenario(cdsp):
        assert await async_wait_for(lambda: len(cdsp.set_calls) == 1)
        await asyncio.sleep(0.3)
        cdsp.user_sets_volume(-30.0)
        await asyncio.sleep(0.6)
        assert fake_mpd.setvol_requests == []
        assert fake_mpd.volume == 67

    run_two_way(tmp_path, fake_mpd, scenario, sync_direction=m.SYNC_MPD2CDSP)


def test_two_way_mpd_wins_when_both_change(tmp_path, fake_mpd):
    """ A CamillaDSP change that is read while a MPD volume is being sent must not undo the MPD change """
    async def scenario(cdsp):
        assert await async_wait_for(lambda: len(cdsp.set_calls) == 1)
        await asyncio.sleep(0.3)
        cdsp.update_delay = 0.4             # sending the MPD volume to CamillaDSP takes a while
        # MPD change and CamillaDSP change at the same moment: the CamillaDSP change is read
        # (after the debounce) while the MPD volume is still being sent
        fake_mpd.set_volume(80)
        cdsp.user_sets_volume(-40.0)
        assert await async_wait_for(lambda: cdsp.volume == pytest.approx(-12.0))
        await asyncio.sleep(0.6)
        assert fake_mpd.volume == 80
        assert cdsp.volume == pytest.approx(-12.0)
        assert fake_mpd.setvol_requests == []      # no flip-flop of the MPD volume (80 -> 33 -> 80)

    run_two_way(tmp_path, fake_mpd, scenario)


def test_two_way_without_state_file_is_one_way(tmp_path, fake_mpd):
    cdsp = m.CamillaDSPVolumeUpdater(None, port=1)
    sync = m.VolumeSync(dynamic_range=60)

    async def main():
        stop = asyncio.Event()
        app = asyncio.create_task(m.run_app(cdsp, sync, mpd_port=fake_mpd.port, sync_direction=m.SYNC_BOTH,
                                            stop=stop))
        await asyncio.sleep(0.5)
        assert not app.done()
        stop.set()
        assert await asyncio.wait_for(app, 5) == 0

    asyncio.run(main())

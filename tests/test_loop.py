"""
Tests for the event loop: CamillaDSPPusher, MPDVolumeMonitor and the complete process.

Run from the repository root with:
    python3 -m pytest tests
"""
import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mpd2cdspvolume as m  # noqa: E402
from fake_mpd import FakeMPD  # noqa: E402

SCRIPT = Path(__file__).resolve().parent.parent / 'mpd2cdspvolume.py'


def wait_for(condition, timeout=5.0, interval=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(interval)
    return condition()


async def async_wait_for(condition, timeout=5.0, interval=0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        await asyncio.sleep(interval)
    return condition()


@pytest.fixture
def fake_mpd():
    server = FakeMPD(volume=50)
    server.start()
    yield server
    server.close()


# ----------------------------------------------------------------------------
# CamillaDSPPusher

class FakeUpdate:
    """ Records calls of update(volume_db, write_state); results are taken from a list, last one repeats """
    def __init__(self, results=(True,), delay=0.0):
        self.calls = []
        self.results = list(results)
        self.delay = delay
        self.lock = threading.Lock()

    def __call__(self, volume_db, write_state):
        time.sleep(self.delay)
        with self.lock:
            self.calls.append((volume_db, write_state))
            index = min(len(self.calls), len(self.results)) - 1
            return self.results[index]


async def run_pusher(pusher, scenario):
    task = asyncio.create_task(pusher.run())
    try:
        await scenario()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_pusher_sends_volume():
    update = FakeUpdate()
    pusher = m.CamillaDSPPusher(update)

    async def scenario():
        pusher.push(-20.0)
        assert await async_wait_for(lambda: update.calls == [(-20.0, True)])

    asyncio.run(run_pusher(pusher, scenario))


def test_pusher_combines_changes_during_send():
    update = FakeUpdate(delay=0.2)
    pusher = m.CamillaDSPPusher(update)

    async def scenario():
        pusher.push(-10.0)
        await asyncio.sleep(0.05)       # first send in progress
        for v in (-11.0, -12.0, -13.0):
            pusher.push(v)
        assert await async_wait_for(lambda: len(update.calls) == 2)
        await asyncio.sleep(0.3)
        assert update.calls == [(-10.0, True), (-13.0, True)]

    asyncio.run(run_pusher(pusher, scenario))


def test_pusher_retries_without_writing_state_until_success():
    update = FakeUpdate(results=[False, False, True])
    pusher = m.CamillaDSPPusher(update, retry_interval=0.05, retry_duration=1.0)

    async def scenario():
        pusher.push(-30.0)
        assert await async_wait_for(lambda: len(update.calls) == 3)
        await asyncio.sleep(0.2)
        assert update.calls == [(-30.0, True), (-30.0, False), (-30.0, False)]

    asyncio.run(run_pusher(pusher, scenario))


def test_pusher_stops_retrying_after_duration():
    update = FakeUpdate(results=[False])
    pusher = m.CamillaDSPPusher(update, retry_interval=0.05, retry_duration=0.3)

    async def scenario():
        pusher.push(-30.0)
        await asyncio.sleep(0.6)
        count = len(update.calls)
        assert 3 <= count <= 9
        assert update.calls[0] == (-30.0, True)
        assert all(call == (-30.0, False) for call in update.calls[1:])
        await asyncio.sleep(0.3)
        assert len(update.calls) == count       # no more retries

    asyncio.run(run_pusher(pusher, scenario))


def test_pusher_new_volume_ends_retries_of_old_volume():
    update = FakeUpdate(results=[False, True])
    pusher = m.CamillaDSPPusher(update, retry_interval=0.5, retry_duration=2.0)

    async def scenario():
        pusher.push(-30.0)
        assert await async_wait_for(lambda: len(update.calls) == 1)
        pusher.push(-25.0)                      # arrives during the retry wait
        assert await async_wait_for(lambda: len(update.calls) == 2)
        await asyncio.sleep(0.7)
        assert update.calls == [(-30.0, True), (-25.0, True)]

    asyncio.run(run_pusher(pusher, scenario))


# ----------------------------------------------------------------------------
# MPDVolumeMonitor with a fake MPD

def make_monitor(port, statuses, connects):
    return m.MPDVolumeMonitor('127.0.0.1', port,
                              on_status=statuses.append,
                              on_connected=lambda: connects.append(time.monotonic()),
                              timeout=2.0, reconnect_delay_min=0.1, reconnect_delay_max=0.4)


async def run_monitor(monitor, scenario):
    task = asyncio.create_task(monitor.run())
    try:
        await scenario()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def volumes(statuses):
    return [s.get('volume') for s in statuses]


def test_monitor_reads_status_after_connect_and_on_change(fake_mpd):
    statuses, connects = [], []
    monitor = make_monitor(fake_mpd.port, statuses, connects)

    async def scenario():
        assert await async_wait_for(lambda: volumes(statuses) == ['50'])
        await asyncio.sleep(0.3)        # monitor is in idle now
        fake_mpd.set_volume(60)
        assert await async_wait_for(lambda: volumes(statuses)[-1:] == ['60'])
        fake_mpd.set_volume(None)       # no mixer: volume left out
        assert await async_wait_for(lambda: len(statuses) == 3)
        assert 'volume' not in statuses[-1]
        assert len(connects) == 1

    asyncio.run(run_monitor(monitor, scenario))


def test_monitor_reconnects_and_resyncs_after_connection_loss(fake_mpd):
    statuses, connects = [], []
    monitor = make_monitor(fake_mpd.port, statuses, connects)

    async def scenario():
        assert await async_wait_for(lambda: len(connects) == 1 and len(statuses) == 1)
        await asyncio.sleep(0.3)
        fake_mpd.drop_clients()
        assert await async_wait_for(lambda: len(connects) == 2 and len(statuses) == 2)
        fake_mpd.set_volume(70)
        assert await async_wait_for(lambda: volumes(statuses)[-1:] == ['70'])

    asyncio.run(run_monitor(monitor, scenario))


def test_monitor_waits_for_mpd_to_come_back(fake_mpd):
    statuses, connects = [], []
    port = fake_mpd.port
    monitor = make_monitor(port, statuses, connects)

    async def scenario():
        assert await async_wait_for(lambda: len(connects) == 1)
        fake_mpd.stop()
        await asyncio.sleep(1.0)        # several failed reconnects
        assert len(connects) == 1
        fake_mpd.set_volume(80)
        fake_mpd.start(port)
        assert await async_wait_for(lambda: len(connects) == 2)
        assert await async_wait_for(lambda: volumes(statuses)[-1:] == ['80'])

    asyncio.run(run_monitor(monitor, scenario))


def test_monitor_status_timeout_causes_reconnect():
    """ A server that accepts but never answers status must not hang the monitor """
    async def scenario():
        async def handle(reader, writer):
            writer.write(b'OK MPD 0.25.0\n')
            await writer.drain()
            await reader.read()         # never answer
            writer.close()

        server = await asyncio.start_server(handle, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        statuses, connects = [], []
        monitor = m.MPDVolumeMonitor('127.0.0.1', port, on_status=statuses.append,
                                     on_connected=lambda: connects.append(1),
                                     timeout=0.2, reconnect_delay_min=0.05, reconnect_delay_max=0.05)
        task = asyncio.create_task(monitor.run())
        try:
            assert await async_wait_for(lambda: len(connects) >= 3, timeout=3)
            assert statuses == []
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            server.close()

    asyncio.run(scenario())


# ----------------------------------------------------------------------------
# Complete process

def read_main_volume(path: Path):
    try:
        return yaml.safe_load(path.read_text())['volume'][0]
    except (OSError, TypeError, KeyError, yaml.YAMLError):
        return None


def start_process(tmp_path, mpd_port, extra=()):
    state_file = tmp_path / 'statefile.yml'
    pid_file = tmp_path / 'pid'
    cmd = [sys.executable, '-I', str(SCRIPT), '-v', '--mpd_port', str(mpd_port), '--cdsp_port', '1',
           '-s', str(state_file), '-p', str(pid_file), *extra]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return proc, state_file, pid_file


def stop_process(proc, sig=signal.SIGTERM, timeout=5):
    start = time.monotonic()
    proc.send_signal(sig)
    out, _ = proc.communicate(timeout=timeout)
    return proc.returncode, time.monotonic() - start, out


def test_process_syncs_volume_and_stops_cleanly(tmp_path, fake_mpd):
    proc, state_file, pid_file = start_process(tmp_path, fake_mpd.port)
    try:
        # MPD 50 % -> -30 dB at 60 dB range, CamillaDSP not reachable -> state file
        assert wait_for(lambda: read_main_volume(state_file) == pytest.approx(-30.0))
        assert pid_file.read_text() == str(proc.pid)
        fake_mpd.set_volume(75)
        assert wait_for(lambda: read_main_volume(state_file) == pytest.approx(-15.0))
        fake_mpd.set_volume(None)       # no mixer: nothing happens, no busy loop
        time.sleep(0.5)
        assert read_main_volume(state_file) == pytest.approx(-15.0)
    finally:
        code, duration, out = stop_process(proc)
    assert code == 0, out
    assert duration < 3, out
    assert 'close the shop' in out
    assert 'Traceback' not in out
    assert not pid_file.exists()


def test_process_resyncs_after_mpd_restart(tmp_path, fake_mpd):
    port = fake_mpd.port
    proc, state_file, _ = start_process(tmp_path, port)
    try:
        assert wait_for(lambda: read_main_volume(state_file) == pytest.approx(-30.0))
        fake_mpd.stop()
        fake_mpd.set_volume(75)
        time.sleep(0.5)
        fake_mpd.start(port)
        assert wait_for(lambda: read_main_volume(state_file) == pytest.approx(-15.0), timeout=8)
    finally:
        code, _, out = stop_process(proc)
    assert code == 0, out
    assert 'lost connection to MPD' in out


@pytest.mark.parametrize('sig', [signal.SIGTERM, signal.SIGINT])
def test_process_stops_cleanly_while_mpd_is_down(tmp_path, sig):
    proc, _, pid_file = start_process(tmp_path, 1)       # nothing listens on port 1
    try:
        assert wait_for(lambda: pid_file.exists())
        time.sleep(1.5)                                  # in reconnect wait
    finally:
        code, duration, out = stop_process(proc, sig)
    assert code == 0, out
    assert duration < 2, out
    assert 'Traceback' not in out
    assert "couldn't connect to MPD" in out
    assert not pid_file.exists()


def test_process_without_state_file(tmp_path, fake_mpd):
    cmd = [sys.executable, '-I', str(SCRIPT), '-v', '--mpd_port', str(fake_mpd.port), '--cdsp_port', '1']
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        assert wait_for(lambda: fake_mpd.status_requests >= 1)
        time.sleep(0.3)
    finally:
        code, _, out = stop_process(proc)
    assert code == 0, out
    assert 'Traceback' not in out


def test_default_sync_direction_is_both():
    assert m.DEFAULT_SYNC_DIRECTION == m.SYNC_BOTH


@pytest.mark.parametrize('config, expected', [
    (None, 'both'),                                 # no config file
    ('', 'both'),                                   # config file without sync_direction (as shipped)
    ('sync_direction = mpd2cdsp\n', 'mpd2cdsp'),
    ('sync_direction = both\n', 'both'),
])
def test_process_sync_direction(tmp_path, fake_mpd, config, expected):
    extra = []
    if config is not None:
        config_file = tmp_path / 'mpd2cdspvolume.config'
        config_file.write_text('[default]\ndynamic_range = 60\nvolume_offset = 0\n' + config)
        extra = ['-c', str(config_file)]
    proc, state_file, _ = start_process(tmp_path, fake_mpd.port, extra)
    try:
        assert wait_for(lambda: read_main_volume(state_file) == pytest.approx(-30.0))
    finally:
        code, _, out = stop_process(proc)
    assert code == 0, out
    assert 'sync direction: {}'.format(expected) in out
    assert ('watching state file' in out) == (expected == 'both')


def test_process_command_line_overrides_config(tmp_path, fake_mpd):
    config_file = tmp_path / 'mpd2cdspvolume.config'
    config_file.write_text('[default]\nsync_direction = both\n')
    proc, state_file, _ = start_process(tmp_path, fake_mpd.port,
                                        ['-c', str(config_file), '--sync_direction', 'mpd2cdsp'])
    try:
        assert wait_for(lambda: read_main_volume(state_file) == pytest.approx(-30.0))
    finally:
        code, _, out = stop_process(proc)
    assert code == 0, out
    assert 'sync direction: mpd2cdsp' in out

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# Script for updating the CamillaDSP volume on MPD volume changes.
#
#
# The MIT License
#
# Copyright (c) 2023 bitkeeper @ github
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.


import os
import copy
import math
import struct
import asyncio
import ctypes
import ctypes.util
import tempfile
import threading
from typing import Callable, Optional, Tuple
import argparse
import signal
import logging
import yaml
import configparser
from pathlib import Path
from math import log10, exp, log

import mpd
from mpd.asyncio import MPDClient as MPDAsyncClient

import websocket
import camilladsp
from camilladsp import CamillaError

VERSION = "3.0.0"

MIN_CDSP_MAJOR_VERSION = 4
""" Minimal supported major version of CamillaDSP and of the Python package camilladsp """

DEFAULT_DYNAMIC_RANGE = 60.0
""" Default dynamic range (dB) of the volume curve """

DEFAULT_VOLUME_OFFSET = 0.0
""" Default volume offset (dB) """

DEFAULT_STATE_VOLUME = -30.0
""" Main volume (dB) used when a new state file is created. Never 0 dB (full volume). """

CDSP_NUM_FADERS = 5
""" Number of faders in the CamillaDSP state file (main + 4 aux) """

MPD_TIMEOUT = 10.0
""" Timeout (s) for connecting to MPD and for MPD commands (not for idle) """

MPD_RECONNECT_DELAY_MIN = 1.0
MPD_RECONNECT_DELAY_MAX = 5.0
""" Delay (s) between MPD reconnect attempts, doubles after each failure """

CDSP_TIMEOUT = 2.0
""" Timeout (s) for the CamillaDSP websocket (connect and each command) """

CDSP_RETRY_INTERVAL = 0.3
CDSP_RETRY_DURATION = 2.0
""" When CamillaDSP isn't reachable, retry the websocket every CDSP_RETRY_INTERVAL s during CDSP_RETRY_DURATION s.
    Covers the start of CamillaDSP by alsa_cdsp: it can read the state file just before it was updated. """

SYNC_MPD2CDSP = 'mpd2cdsp'
SYNC_BOTH = 'both'
SYNC_DIRECTIONS = (SYNC_MPD2CDSP, SYNC_BOTH)
DEFAULT_SYNC_DIRECTION = SYNC_BOTH
""" mpd2cdsp: MPD -> CamillaDSP only. both: also CamillaDSP -> MPD. """

CDSP_WATCH_DEBOUNCE = 0.15
""" Wait (s) after the last change of the state file before reading the volume from CamillaDSP """

CDSP_ECHO_TOLERANCE = 0.05
""" A CamillaDSP volume within this distance (dB) of the last known CamillaDSP volume is not a new change """


def lin_vol_curve(perc: float, dynamic_range: float = DEFAULT_DYNAMIC_RANGE) -> float:
    '''
    Generates from a percentage a dBA, based on a curve with a dynamic_range.
    Curve calculations coming from: https://www.dr-lex.be/info-stuff/volumecontrols.html

    @perc (int) : linair value between 0-100
    @dynamic_range (float) : dynamic range of the curve
    return (float): Value in dBA
    '''
    x = perc/100.0
    y = pow(10, dynamic_range/20)
    a = 1/y
    b = log(y)
    y=a*exp(b*(x))
    if x < .1:
        y = x*10*a*exp(0.1*b)
    if y <= 0:
        y = 0.000001     # NOTE: Must be same value as in moOde cdsp.php calcMappedDbVol()
    return 20* log10(y)


def inv_vol_curve(volume_db: float, dynamic_range: float = DEFAULT_DYNAMIC_RANGE) -> float:
    '''
    Inverse of lin_vol_curve(): from dBA to a percentage.

    @volume_db (float) : volume in dBA
    @dynamic_range (float) : dynamic range of the curve
    return (float): percentage between 0-100 (not rounded), values outside the curve are clamped
    '''
    if math.isnan(volume_db):
        return 0.0
    if volume_db >= 0:
        return 100.0
    g = pow(10, dynamic_range/20)
    a = 1/g
    b = log(g)
    knee = a*exp(0.1*b)             # value of the curve at 10 %
    y = pow(10, volume_db/20)
    if y >= knee:
        x = log(y/a)/b
    else:
        x = y/(10*knee)             # linear part below 10 %
    return min(max(x*100, 0.0), 100.0)


def _error_text(e: BaseException) -> str:
    return str(e) or type(e).__name__


def get_mpd_volume(status: dict) -> Optional[float]:
    """ Get the volume from the MPD status.

    MPD leaves out 'volume' when no mixer is available (and older versions report -1).
    @return volume (0-100) or None when not available
    """
    try:
        volume = float(status['volume'])
    except (KeyError, TypeError, ValueError):
        return None
    if volume < 0 or math.isfinite(volume) is False:
        return None
    return volume


class VolumeSync:
    """ Decides which volume has to be synchronised. Contains no I/O.

    Converts the MPD volume to dB and suppresses values that are already synchronised.
    """
    def __init__(self, dynamic_range: Optional[float] = None, volume_offset: Optional[float] = None):
        self._dynamic_range: float = DEFAULT_DYNAMIC_RANGE if dynamic_range is None else dynamic_range
        self._volume_offset: float = DEFAULT_VOLUME_OFFSET if volume_offset is None else volume_offset

        self._volume: Optional[float] = None
        """ Last synchronised MPD volume """

        self._cdsp_db: Optional[float] = None
        """ Last known CamillaDSP main volume (sent to or read from CamillaDSP) """

        self._mpd_state: Optional[str] = None
        """ Last known MPD player state (play, pause or stop) """

        logging.info('dynamic_range = %.1f dB', self._dynamic_range)
        logging.info('volume_offset = -%.1f dB', abs(self._volume_offset))

    @property
    def dynamic_range(self) -> float:
        return self._dynamic_range

    @property
    def volume_offset(self) -> float:
        return self._volume_offset

    def mpd_to_db(self, volume: float) -> float:
        return lin_vol_curve(volume, self._dynamic_range) - abs(self._volume_offset)

    def db_to_mpd(self, volume_db: float) -> int:
        return int(round(inv_vol_curve(volume_db + abs(self._volume_offset), self._dynamic_range)))

    def reset(self):
        """ Forget the last synchronised volume, the next MPD volume is always synchronised (e.g. after a reconnect) """
        self._volume = None
        self._mpd_state = None

    def on_mpd_status(self, status: dict) -> Optional[float]:
        """ Handle a MPD status.

        @return the volume in dB to send to CamillaDSP, or None when there is nothing to do
                (no volume available or the volume is unchanged)
        """
        self._mpd_state = status.get('state')
        volume = get_mpd_volume(status)
        if volume is None or volume == self._volume:
            return None
        self._volume = volume
        volume_db = self.mpd_to_db(volume)
        self._cdsp_db = volume_db
        logging.info('vol update = %d : %.2f dB', volume, volume_db)
        return volume_db

    def on_cdsp_volume(self, volume_db: float) -> Optional[int]:
        """ Handle the main volume read from CamillaDSP (reverse sync).

        Only while MPD is playing: then CamillaDSP processes the audio of MPD. When another source is active
        (e.g. Bluetooth or a renderer, MPD is stopped), its CamillaDSP volume must not change the MPD volume.

        Echo suppression:
        - a volume within CDSP_ECHO_TOLERANCE of the last known CamillaDSP volume is not a change
          (e.g. CamillaDSP saving the state file after a volume that was sent by us)
        - a volume that maps to the current MPD volume doesn't change MPD, so CamillaDSP keeps
          its exact value (MPD has whole percentages only)
        - the new MPD volume is remembered before it is set, so the MPD mixer event that follows
          is not sent back to CamillaDSP

        @return the MPD volume (0-100) to set, or None when there is nothing to do
        """
        if self._volume is None or math.isfinite(volume_db) is False:
            return None    # MPD volume not known (yet)
        if self._cdsp_db is not None and abs(volume_db - self._cdsp_db) < CDSP_ECHO_TOLERANCE:
            return None
        if self._mpd_state != 'play':
            logging.info('cdsp vol %.2f dB not synced to MPD: MPD is not playing (%s)', volume_db, self._mpd_state)
            return None
        self._cdsp_db = volume_db
        volume = self.db_to_mpd(volume_db)
        if volume == self._volume:
            return None
        self._volume = volume
        logging.info('cdsp vol update = %.2f dB : %d', volume_db, volume)
        return volume


class CamillaDSPPusher:
    """ Sends volume changes to CamillaDSP, without blocking the event loop.

    Only the most recent volume is sent: changes that arrive while a send is in progress are combined.
    When CamillaDSP isn't reachable, the update function writes the state file, after that the websocket is
    retried for a short time without writing the state file again.

    @update : function(volume_db, write_state) -> bool, True when done. Called in a worker thread.
    """
    def __init__(self, update: Callable[[float, bool], bool],
                 retry_interval: float = CDSP_RETRY_INTERVAL, retry_duration: float = CDSP_RETRY_DURATION):
        self._update = update
        self._retry_interval = retry_interval
        self._retry_duration = retry_duration
        self._pending: Optional[float] = None
        self._event = asyncio.Event()
        self._active = False

    @property
    def busy(self) -> bool:
        """ True while a volume is waiting, being sent or retried """
        return self._event.is_set() or self._active

    def push(self, volume_db: float):
        """ Request to set the volume. Replaces a request that isn't sent yet. """
        self._pending = volume_db
        self._event.set()

    async def run(self):
        loop = asyncio.get_running_loop()
        while True:
            await self._event.wait()
            self._event.clear()
            volume_db = self._pending
            self._active = True
            try:
                done = await asyncio.to_thread(self._update, volume_db, True)
                deadline = loop.time() + self._retry_duration
                while not done and loop.time() < deadline:
                    try:
                        # a new volume ends the retries of the old one
                        await asyncio.wait_for(self._event.wait(), self._retry_interval)
                        break
                    except asyncio.TimeoutError:
                        done = await asyncio.to_thread(self._update, volume_db, False)
            finally:
                self._active = False


class MPDVolumeMonitor:
    """ Monitors MPD for mixer and player changes and passes the MPD status to on_status.

    Reconnects when the connection is lost. After each (re)connect on_connected is called and the
    status is read once, so the volume is synchronised again.
    """
    def __init__(self, host: str = '127.0.0.1', port: int = 6600,
                 on_status: Callable[[dict], None] = None, on_connected: Optional[Callable[[], None]] = None,
                 timeout: float = MPD_TIMEOUT,
                 reconnect_delay_min: float = MPD_RECONNECT_DELAY_MIN,
                 reconnect_delay_max: float = MPD_RECONNECT_DELAY_MAX):
        self._host = host
        self._port = port
        self._on_status = on_status
        self._on_connected = on_connected
        self._timeout = timeout
        self._reconnect_delay_min = reconnect_delay_min
        self._reconnect_delay_max = reconnect_delay_max
        self._connected = False
        """ True when the current connection attempt succeeded """
        self._client: Optional[MPDAsyncClient] = None
        """ Connected client, None when not connected """

    async def set_volume(self, volume: int) -> bool:
        """ Set the MPD volume. @return True when done """
        client = self._client
        if client is None:
            logging.info('not connected to MPD, volume %d not set', volume)
            return False
        try:
            await asyncio.wait_for(client.setvol(int(volume)), self._timeout)
            logging.info('MPD volume set to %d', volume)
            return True
        except (mpd.MPDError, OSError, asyncio.TimeoutError) as e:
            logging.warning('couldn\'t set MPD volume to %d: %s', volume, _error_text(e))
            return False

    async def _sync(self, client: MPDAsyncClient):
        status = await asyncio.wait_for(client.status(), self._timeout)
        if self._on_status:
            self._on_status(status)

    async def _monitor(self, client: MPDAsyncClient):
        await asyncio.wait_for(client.connect(self._host, self._port), self._timeout)
        self._connected = True
        self._client = client
        logging.info('connected to MPD')
        if self._on_connected:
            self._on_connected()
        await self._sync(client)
        # player: the play state is needed for the sync from CamillaDSP to MPD
        async for _ in client.idle(['mixer', 'player']):
            await self._sync(client)

    async def run(self):
        delay = self._reconnect_delay_min
        while True:
            client = MPDAsyncClient()
            self._connected = False
            try:
                await self._monitor(client)
            except (mpd.MPDError, OSError, asyncio.TimeoutError) as e:
                if self._connected:
                    logging.warning('lost connection to MPD (%s), reconnecting', _error_text(e))
                else:
                    logging.info('couldn\'t connect to MPD (%s), retrying', _error_text(e))
            finally:
                self._client = None
                client.disconnect()
            if self._connected:
                delay = self._reconnect_delay_min
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._reconnect_delay_max)


class FileWatcher:
    """ Calls on_change() in the event loop when a file is written or replaced, using Linux inotify.

    The directory is watched, so both a write in place (IN_CLOSE_WRITE, as CamillaDSP does) and an atomic
    replacement (IN_MOVED_TO, as mpd2cdspvolume and 'sed -i' do) are seen. Other files in the directory are ignored.
    """
    IN_CLOSE_WRITE = 0x00000008
    IN_MOVED_TO = 0x00000080
    _EVENT = struct.Struct('iIII')      # struct inotify_event: wd, mask, cookie, len (+ name)

    _libc = None

    def __init__(self, path: Path, on_change: Callable[[], None]):
        self._path = Path(path)
        self._name = os.fsencode(self._path.name)
        self._on_change = on_change
        self._fd: Optional[int] = None
        self._loop = None

    @classmethod
    def _get_libc(cls):
        if cls._libc is None:
            libc = ctypes.CDLL(ctypes.util.find_library('c') or 'libc.so.6', use_errno=True)
            libc.inotify_init1.argtypes = [ctypes.c_int]
            libc.inotify_init1.restype = ctypes.c_int
            libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            libc.inotify_add_watch.restype = ctypes.c_int
            cls._libc = libc
        return cls._libc

    def start(self):
        """ Start watching. Raises OSError when inotify isn't available or the directory can't be watched. """
        try:
            libc = self._get_libc()
        except (OSError, AttributeError) as e:
            raise OSError('inotify not available: {}'.format(_error_text(e)))
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, 'inotify_init1: ' + os.strerror(err))
        directory = os.fsencode(str(self._path.parent))
        if libc.inotify_add_watch(fd, directory, self.IN_CLOSE_WRITE | self.IN_MOVED_TO) < 0:
            err = ctypes.get_errno()
            os.close(fd)
            raise OSError(err, 'inotify_add_watch "{}": {}'.format(self._path.parent, os.strerror(err)))
        self._fd = fd
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(fd, self._read)

    def stop(self):
        if self._fd is not None:
            self._loop.remove_reader(self._fd)
            os.close(self._fd)
            self._fd = None

    @classmethod
    def parse_names(cls, data: bytes) -> list:
        """ Get the file names of the events in a buffer read from inotify """
        names = []
        offset = 0
        while offset + cls._EVENT.size <= len(data):
            _, _, _, length = cls._EVENT.unpack_from(data, offset)
            offset += cls._EVENT.size
            names.append(data[offset:offset + length].rstrip(b'\0'))
            offset += length
        return names

    def _read(self):
        try:
            data = os.read(self._fd, 64 * 1024)
        except BlockingIOError:
            return
        except OSError as e:
            logging.warning('reading inotify events failed: %s', _error_text(e))
            return
        if self._name in self.parse_names(data):
            self._on_change()


class CamillaDSPVolumeWatcher:
    """ Detects volume changes in CamillaDSP (reverse sync).

    CamillaDSP has no volume event, but it saves its state file after each volume change (at most once per second).
    After a change of the state file, and no further change during the debounce time, the volume is read from
    CamillaDSP over the websocket. When CamillaDSP isn't running nothing can be read, so changes of the file by
    others (our own fallback writes, moOde) are ignored.

    @read_volume : function() -> Optional[float], main volume in dB or None. Called in a worker thread.
    @on_volume : function(volume_db), called in the event loop
    """
    def __init__(self, state_file: Path, read_volume: Callable[[], Optional[float]],
                 on_volume: Callable[[float], None], debounce: float = CDSP_WATCH_DEBOUNCE):
        self._state_file = state_file
        self._read_volume = read_volume
        self._on_volume = on_volume
        self._debounce = debounce
        self._event = asyncio.Event()

    async def run(self):
        watcher = FileWatcher(self._state_file, self._event.set)
        try:
            watcher.start()
        except OSError as e:
            logging.error('can\'t watch state file "%s", sync from CamillaDSP to MPD is disabled: %s',
                          self._state_file, _error_text(e))
            await asyncio.Future()      # keep running (one-way sync continues) until cancelled
        logging.info('watching state file "%s" for CamillaDSP volume changes', self._state_file)
        try:
            while True:
                await self._event.wait()
                while True:     # debounce
                    self._event.clear()
                    try:
                        await asyncio.wait_for(self._event.wait(), self._debounce)
                    except asyncio.TimeoutError:
                        break
                volume_db = await asyncio.to_thread(self._read_volume)
                if volume_db is not None:
                    self._on_volume(volume_db)
        finally:
            watcher.stop()


class UnsupportedCamillaDSPVersion(Exception):
    """ Connected CamillaDSP version is not supported """


class CamillaDSPVolumeUpdater:
    """Updates CamillaDSP volume
       When cdsp isn't running and a volume state file for alsa_cdsp is provided that one is updated
    """

    CDSP_STATE_TEMPLATE = {
            'config_path': '/usr/share/camilladsp/working_config.yml',
            'mute': [False] * CDSP_NUM_FADERS,
            'volume': [DEFAULT_STATE_VOLUME] + [-6.0] * (CDSP_NUM_FADERS - 1)
    }
    """ Used as default statefile value, when not present or invalid. Always use a deep copy. """

    def __init__(self, volume_state_file: Optional[Path] = None, host: str='127.0.0.1', port:int=1234):
        self._volume_state_file: Optional[Path]= volume_state_file
        self._cdsp = camilladsp.CamillaClient(host, port)
        self._lock = threading.Lock()
        """ Serialises the use of the CamillaDSP connection (called from worker threads) """
        if volume_state_file:
            logging.info('volume state file: "%s"', volume_state_file )

    @property
    def volume_state_file(self) -> Optional[Path]:
        return self._volume_state_file

    # ------------------------------------------------------------------------
    # State file handling

    @staticmethod
    def _is_valid_volume(value) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    @classmethod
    def parse_state(cls, data) -> Tuple[dict, bool]:
        """ Validate the content of a state file and repair it when needed.

        The format must match what CamillaDSP accepts: exactly the keys config_path, mute (5 bools)
        and volume (5 finite numbers). Valid parts of the data are kept, invalid parts are taken from the template.

        @data : the loaded yaml content
        @return (state, valid) : a valid state, and True when the data was already valid
        """
        state = copy.deepcopy(cls.CDSP_STATE_TEMPLATE)
        if not isinstance(data, dict):
            return state, False

        valid = set(data.keys()) == set(state.keys())

        config_path = data.get('config_path')
        if config_path is None or isinstance(config_path, str):
            state['config_path'] = config_path
        else:
            valid = False

        mute = data.get('mute')
        if isinstance(mute, list) and len(mute) == CDSP_NUM_FADERS and all(isinstance(m, bool) for m in mute):
            state['mute'] = list(mute)
        else:
            valid = False

        volume = data.get('volume')
        if isinstance(volume, list) and len(volume) == CDSP_NUM_FADERS and all(cls._is_valid_volume(v) for v in volume):
            state['volume'] = [float(v) for v in volume]
        else:
            valid = False

        return state, valid

    def read_state(self) -> Tuple[dict, bool]:
        """ Read the state file.

        @return (state, valid) : a valid state (from the file, repaired or the template),
                and True when the file exists and its content was valid
        """
        try:
            data = yaml.safe_load(self._volume_state_file.read_text())
        except FileNotFoundError:
            return copy.deepcopy(self.CDSP_STATE_TEMPLATE), False
        except (yaml.YAMLError, UnicodeDecodeError) as e:
            logging.warning('state file "%s" is not valid yaml: %s', self._volume_state_file, e)
            return copy.deepcopy(self.CDSP_STATE_TEMPLATE), False
        return self.parse_state(data)

    def write_state(self, state: dict):
        """ Write the state file atomically, so CamillaDSP never reads a half written file.

        Raises OSError on failure.
        """
        state_file = self._volume_state_file
        content = yaml.dump(state, indent=8, explicit_start=True)
        fd, tmp_name = tempfile.mkstemp(dir=state_file.parent, prefix='.' + state_file.name + '.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w') as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, state_file)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def check_cdsp_statefile(self) -> bool:
        """ Check if the state file exists and is valid. If not, create or repair it.

        @return False when the state file couldn't be written, else True
        """
        if not self._volume_state_file:
            return True

        try:
            if self._volume_state_file.is_file() is False:
                logging.info('Create statefile %s', self._volume_state_file)
                self.write_state(copy.deepcopy(self.CDSP_STATE_TEMPLATE))
            else:
                state, valid = self.read_state()
                if valid is False:
                    logging.warning('Statefile %s content not valid, repair it', self._volume_state_file)
                    self.write_state(state)
        except FileNotFoundError:
            logging.error('Couldn\'t create state file "%s", prob basedir doesn\'t exists.', self._volume_state_file)
            return False
        except PermissionError:
            logging.error('Couldn\'t write state to "%s", prob incorrect owner rights of dir.', self._volume_state_file)
            return False
        except OSError as e:
            logging.error('Couldn\'t write state to "%s": %s', self._volume_state_file, e)
            return False

        return True

    def update_cdsp_statefile(self, main_volume: float = DEFAULT_STATE_VOLUME, main_mute: Optional[bool] = None) -> bool:
        """ Update the main volume (and optional mute) in the state file of camilladsp.

        @main_mute : None leaves the mute state as it is
        @return True when written
        """
        if not self._volume_state_file:
            return False

        logging.info('update volume state file : %.2f dB, mute: %s', main_volume,
                     'unchanged' if main_mute is None else main_mute)
        state, valid = self.read_state()
        if valid is False:
            logging.warning('no valid state file content, overwrite it')

        state['volume'][0] = float(main_volume)
        if main_mute is not None:
            state['mute'][0] = bool(main_mute)

        try:
            self.write_state(state)
        except FileNotFoundError:
            logging.error('Couldn\'t create state file "%s", prob basedir doesn\'t exists.', self._volume_state_file)
            return False
        except PermissionError:
            logging.error('Couldn\'t write state to "%s", prob incorrect owner rights of dir.', self._volume_state_file)
            return False
        except OSError as e:
            logging.error('Couldn\'t write state to "%s": %s', self._volume_state_file, e)
            return False
        return True

    # ------------------------------------------------------------------------
    # CamillaDSP

    def _connect_cdsp(self):
        """ Connect to CamillaDSP and check the version.

        Raises IOError when CamillaDSP isn't reachable, UnsupportedCamillaDSPVersion on a wrong version.
        """
        self._cdsp.connect()
        version = self._cdsp.versions.camilladsp()
        try:
            major = int(version[0])
        except (TypeError, IndexError, ValueError):
            major = None
        if major is None or major < MIN_CDSP_MAJOR_VERSION:
            self._cdsp.disconnect()
            raise UnsupportedCamillaDSPVersion(
                'CamillaDSP version {} is not supported, requires {}.x or higher'.format(
                    '.'.join(version) if version else 'unknown', MIN_CDSP_MAJOR_VERSION))

    def read_cdsp_volume(self) -> Optional[float]:
        """ Read the main volume of CamillaDSP.

        @return volume in dB, or None when CamillaDSP isn't reachable or not supported
        """
        with self._lock:
            try:
                if self._cdsp.is_connected() is False:
                    self._connect_cdsp()
                return float(self._cdsp.volume.main_volume())
            except UnsupportedCamillaDSPVersion as e:
                logging.error('%s', e)
            except CamillaError as e:
                logging.info('couldn\'t read CamillaDSP volume: %s', e)
            except (OSError, websocket.WebSocketException):
                self._cdsp.disconnect()
            except (TypeError, ValueError) as e:
                logging.warning('invalid CamillaDSP volume: %s', e)
            return None

    def update_cdsp_volume(self, volume_db: float, write_state: bool = True) -> bool:
        """ Set the main volume of CamillaDSP. When CamillaDSP isn't reachable, write it to the state file.

        @write_state : write the state file when CamillaDSP isn't reachable (False for retries)
        @return True when done, False when CamillaDSP isn't reachable or refused the change
        """
        with self._lock:
            return self._update_cdsp_volume(volume_db, write_state)

    def _update_cdsp_volume(self, volume_db: float, write_state: bool) -> bool:
        try:
            if self._cdsp.is_connected() is False:
                self._connect_cdsp()

            self._cdsp.volume.set_main_volume(volume_db)
            logging.info('volume set to %.2f dB', volume_db)
            return True
        except UnsupportedCamillaDSPVersion as e:
            logging.error('%s', e)
            return True    # nothing to retry
        except CamillaError as e:
            logging.warning('CamillaDSP refused the volume change: %s', e)
            return False
        except (OSError, websocket.WebSocketException):    # OSError: also IOError and ConnectionRefusedError
            self._cdsp.disconnect()
            if write_state:
                logging.info('no cdsp')
                self.update_cdsp_statefile(volume_db)
            return False


def get_cmdline_arguments():
    parser = argparse.ArgumentParser(description = 'Synchronize MPD volume to CamillaDSP (and optionally back)')

    parser.add_argument('-V', '--version', action='version', version='%(prog)s {}'.format(VERSION))
    parser.add_argument('-v', '--verbose', action='store_true',
                        help = 'Show debug output.')
    parser.add_argument('--mpd_host', default = '127.0.0.1',
                   help = 'Host running MPD. (default: 127.0.0.1)')
    parser.add_argument('--mpd_port', default = 6600, type=int,
                   help = 'Port user by MPD. (default: 6600)')
    parser.add_argument('--cdsp_host', default = '127.0.0.1',
                   help = 'Host running CamillaDSP. (default: 127.0.0.1)')
    parser.add_argument('--cdsp_port', default = 1234, type=int,
                   help = 'Port used by CamillaDSP. (default: 1234)')

    parser.add_argument('-s', '--volume_state_file', type=Path, default = None,
                   help = 'File where to store the volume state. (default: None)')
    parser.add_argument('-p', '--pid_file', type=Path, default = None,
                   help = 'Write PID of process to this file. (default: None)')
    parser.add_argument('-c', '--config', type=Path,
                   help = 'Load config from a file (default: None)')
    parser.add_argument('--sync_direction', choices=SYNC_DIRECTIONS, default=None,
                   help = 'mpd2cdsp: MPD -> CamillaDSP, both: also CamillaDSP -> MPD (requires --volume_state_file). '
                          'Overrides the config file. (default: {})'.format(DEFAULT_SYNC_DIRECTION))


    args = parser.parse_args()
    return args


def _parse_float(config: configparser.SectionProxy, key: str) -> Optional[float]:
    if key not in config:
        return None
    raw = config[key].split('#')[0].strip()
    try:
        value = float(raw)
    except ValueError:
        raise ValueError('{} = "{}" is not a number'.format(key, config[key]))
    if math.isfinite(value) is False:
        raise ValueError('{} = "{}" is not a finite number'.format(key, config[key]))
    return value


def _parse_choice(config: configparser.SectionProxy, key: str, choices) -> Optional[str]:
    if key not in config:
        return None
    value = config[key].split('#')[0].strip().lower()
    if value not in choices:
        raise ValueError('{} = "{}" is not valid, use one of: {}'.format(key, config[key], ', '.join(choices)))
    return value


def get_config(config_file: Path) -> Tuple[Optional[float], Optional[float], Optional[str]]:
    """ Read dynamic_range, volume_offset and sync_direction from the config file.

    @return (dynamic_range, volume_offset, sync_direction), None for values that are not present
    Raises ValueError on invalid values, configparser.Error on an invalid file.
    """
    dynamic_range = None
    volume_offset = None
    sync_direction = None

    if config_file and config_file.is_file():
        config = configparser.ConfigParser()
        config.read(config_file)

        if 'default' in config:
            dynamic_range = _parse_float(config['default'], 'dynamic_range')
            volume_offset = _parse_float(config['default'], 'volume_offset')
            sync_direction = _parse_choice(config['default'], 'sync_direction', SYNC_DIRECTIONS)

    if dynamic_range is not None and dynamic_range <= 0:
        raise ValueError('dynamic_range = {} must be larger than 0'.format(dynamic_range))

    return dynamic_range, volume_offset, sync_direction


def check_camilladsp_library() -> bool:
    """ Check that the installed Python package camilladsp is supported """
    try:
        version = camilladsp.CamillaClient('127.0.0.1', 1234).versions.library()
        return int(version[0]) >= MIN_CDSP_MAJOR_VERSION
    except (AttributeError, TypeError, IndexError, ValueError):
        return False


async def run_app(cdsp: CamillaDSPVolumeUpdater, sync: VolumeSync,
                  mpd_host: str = '127.0.0.1', mpd_port: int = 6600,
                  sync_direction: str = DEFAULT_SYNC_DIRECTION,
                  stop: Optional[asyncio.Event] = None,
                  monitor_options: Optional[dict] = None) -> int:
    """ Run the volume synchronisation until SIGINT or SIGTERM (or until stop is set).

    @sync_direction : SYNC_MPD2CDSP or SYNC_BOTH (requires a state file)
    @stop : optional event to stop (for tests), signals are handled when not given
    @monitor_options : optional extra arguments for MPDVolumeMonitor (for tests)
    @return exit code: 0 on a stop signal, 1 when a task stopped unexpectedly
    """
    loop = asyncio.get_running_loop()
    if stop is None:
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)

    pusher = CamillaDSPPusher(cdsp.update_cdsp_volume)

    def on_status(status: dict):
        volume_db = sync.on_mpd_status(status)
        if volume_db is not None:
            pusher.push(volume_db)

    monitor = MPDVolumeMonitor(mpd_host, mpd_port, on_status=on_status, on_connected=sync.reset,
                               **(monitor_options or {}))

    tasks = [asyncio.create_task(monitor.run(), name='mpd'),
             asyncio.create_task(pusher.run(), name='cdsp')]

    if sync_direction == SYNC_BOTH:
        if cdsp.volume_state_file is None:
            logging.warning('sync from CamillaDSP to MPD requires a volume state file, only MPD -> CamillaDSP is used')
        else:
            mpd_requests = set()

            def on_cdsp_volume(volume_db: float):
                if pusher.busy:
                    return      # a MPD volume is waiting or being sent to CamillaDSP: the MPD volume wins
                volume = sync.on_cdsp_volume(volume_db)
                if volume is not None:
                    request = asyncio.create_task(monitor.set_volume(volume))
                    mpd_requests.add(request)
                    request.add_done_callback(mpd_requests.discard)

            watcher = CamillaDSPVolumeWatcher(cdsp.volume_state_file, cdsp.read_cdsp_volume, on_cdsp_volume)
            tasks.append(asyncio.create_task(watcher.run(), name='cdsp-watch'))
    logging.info('sync direction: %s', sync_direction)

    stop_task = asyncio.create_task(stop.wait(), name='stop')

    await asyncio.wait(tasks + [stop_task], return_when=asyncio.FIRST_COMPLETED)

    exit_code = 0
    if stop.is_set():
        logging.info('close the shop')
    else:
        exit_code = 1
        for task in tasks:
            if task.done() and not task.cancelled():
                logging.error('task %s stopped unexpectedly', task.get_name(), exc_info=task.exception())

    for task in tasks + [stop_task]:
        task.cancel()
    await asyncio.gather(*tasks, stop_task, return_exceptions=True)
    return exit_code


if __name__ == "__main__":
    args = get_cmdline_arguments()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)

    if check_camilladsp_library() is False:
        logging.error('No or wrong version of Python package camilladsp installed, requires version %d or higher.', MIN_CDSP_MAJOR_VERSION)
        exit(1)

    logging.info('start-up mpd2cdspvolume')

    dynamic_range : Optional[float]= None
    volume_offset : Optional[float]= None
    sync_direction : Optional[str]= None

    config_file = args.config
    if config_file and config_file.is_file() is False:
        logging.error('Supplied config file "%s" can\'t be read.', config_file)
        exit(1)
    elif config_file:
        logging.info('config file: "%s"', config_file )
        try:
            dynamic_range, volume_offset, sync_direction = get_config(config_file)
        except (ValueError, configparser.Error) as e:
            logging.error('Invalid config file "%s": %s', config_file, e)
            exit(1)


    pid_file=args.pid_file
    if pid_file:
        logging.info('pid file: "%s"', pid_file )
        try:
            pid_file.write_text('{}'.format(os.getpid()))
        except FileNotFoundError as e:
            logging.error('Couldn\'t write PID file "%s", prob basedir doesn\'t exists.', pid_file)
            exit(1)
        except PermissionError as e:
            logging.error('Couldn\'t write PID file to "%s", prob incorrect owner rights of dir.', pid_file)
            exit(1)


    state_file = args.volume_state_file
    cdsp = CamillaDSPVolumeUpdater(state_file, host = args.cdsp_host, port = args.cdsp_port)
    if cdsp.check_cdsp_statefile() is False:
        exit(1)
    sync = VolumeSync(dynamic_range=dynamic_range, volume_offset=volume_offset)

    # limit blocking websocket calls of the camilladsp package (runs in a worker thread)
    websocket.setdefaulttimeout(CDSP_TIMEOUT)

    try:
        exit_code = asyncio.run(run_app(cdsp, sync, mpd_host=args.mpd_host, mpd_port=args.mpd_port,
                                        sync_direction=args.sync_direction or sync_direction or DEFAULT_SYNC_DIRECTION))
    finally:
        if pid_file and pid_file.exists():
            pid_file.unlink()
    exit(exit_code)

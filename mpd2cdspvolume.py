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
import tempfile
from typing import Callable, Optional, Tuple
import argparse
import time
import signal
import logging
import yaml
import configparser
from pathlib import Path
from math import log10, exp, log

import mpd
from mpd import MPDClient

import camilladsp
from camilladsp import CamillaError

VERSION = "2.1.0"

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


class MPDMixerMonitor:
    """ Monitors MPD for mixer changes and callback when so
        callback receives as argument the volume in dbs.
    """
    def __init__(self, host: str= "127.0.0.1", port: int = 6600, callback: Callable= None, dynamic_range: Optional[float] = None, volume_offset : Optional[float]= None):
        self._host = host
        self._port = port
        self._callback = callback

        self._client = MPDClient()               # create client object
        self._client.timeout = 10                # network timeout in seconds (floats allowed), default: None
        self._client.idletimeout = None          # timeout for fetching the result of the idle command is handled seperately, default: None

        self._kill_now = False
        """ Indicates if signal to close app is received"""

        self._volume = None
        """ Last synced volume """

        self._dynamic_range: float = DEFAULT_DYNAMIC_RANGE if dynamic_range is None else dynamic_range
        self._volume_offset: float = DEFAULT_VOLUME_OFFSET if volume_offset is None else volume_offset

        logging.info('dynamic_range = %.1f dB', self._dynamic_range)
        logging.info('volume_offset = -%.1f dB', abs(self._volume_offset))

    def exit_gracefully(self, signum, frame):
        logging.info('close the shop')
        self._kill_now = True
        try:
            # sends the MPD 'close' command, MPD closes the connection which ends a blocking idle()
            self._client.close()
        except (mpd.MPDError, OSError):
            # not connected (e.g. while reconnecting): nothing to interrupt, the loop sees _kill_now
            pass

    @staticmethod
    def _get_volume(status: dict) -> Optional[float]:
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

    def _handle_mpd_status(self, status: dict):
        """

        @return False when the volume was the same as the previous one or not available, else True
        """

        volume = self._get_volume(status)
        if volume is None or volume == self._volume:
            return False

        volume_db = lin_vol_curve(volume, self._dynamic_range) - abs(self._volume_offset)
        logging.info('vol update = %d : %.2f dB', volume, volume_db)

        if self._callback:
            if self._callback(volume_db) == False and (self._volume == 0 or volume == 0):
                # when unmute fails, give cdsp a little more time to start
                time.sleep(0.4)
                self._callback(volume_db)
        self._volume = volume

        return True

    def _disconnect(self):
        try:
            self._client.disconnect()
        except (mpd.MPDError, OSError):
            pass

    def _connect(self):
        """ (Re)connect to MPD, retry until connected or stopped. Syncs the volume once after connecting. """
        while self._kill_now is False:
            try:
                self._client.connect(self._host, self._port)
                logging.info('connected to MPD')
                # force a sync after a (re)connect, MPD or CamillaDSP could be changed meanwhile
                self._volume = None
                self._handle_mpd_status(self._client.status())
                return
            except (mpd.ConnectionError, mpd.CommandError, OSError) as e:
                logging.info('couldn\'t connect to MPD (%s), retrying', e)
                self._disconnect()
                time.sleep(1)

    def run_monitor(self):
        self._connect()
        while self._kill_now is False:
            try:
                changed = self._client.idle('mixer')
                if 'mixer' in changed:
                    status= self._client.status()
                    # make sure that it is in sync with the latest state of the volume, by repeating untill we get the same volume
                    while self._handle_mpd_status(status):
                        status= self._client.status()

            except (mpd.ConnectionError, mpd.CommandError, OSError) as e:
                if self._kill_now:
                    break
                logging.warning('lost connection to MPD (%s), reconnecting', e)
                self._disconnect()
                self._connect()

        self._disconnect()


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
        if volume_state_file:
            logging.info('volume state file: "%s"', volume_state_file )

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

    def update_cdsp_volume(self, volume_db: float):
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
        except OSError:    # also IOError and ConnectionRefusedError
            logging.info('no cdsp')
            self.update_cdsp_statefile(volume_db)
            return False


def get_cmdline_arguments():
    parser = argparse.ArgumentParser(description = 'Synchronize MPD volume to CamillaDSP')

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


def get_config(config_file: Path) -> Tuple[Optional[float], Optional[float]]:
    """ Read dynamic_range and volume_offset from the config file.

    @return (dynamic_range, volume_offset), None for values that are not present
    Raises ValueError on invalid values, configparser.Error on an invalid file.
    """
    dynamic_range = None
    volume_offset = None

    if config_file and config_file.is_file():
        config = configparser.ConfigParser()
        config.read(config_file)

        if 'default' in config:
            dynamic_range = _parse_float(config['default'], 'dynamic_range')
            volume_offset = _parse_float(config['default'], 'volume_offset')

    if dynamic_range is not None and dynamic_range <= 0:
        raise ValueError('dynamic_range = {} must be larger than 0'.format(dynamic_range))

    return dynamic_range, volume_offset


def check_camilladsp_library() -> bool:
    """ Check that the installed Python package camilladsp is supported """
    try:
        version = camilladsp.CamillaClient('127.0.0.1', 1234).versions.library()
        return int(version[0]) >= MIN_CDSP_MAJOR_VERSION
    except (AttributeError, TypeError, IndexError, ValueError):
        return False


if __name__ == "__main__":
    args = get_cmdline_arguments()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)

    if check_camilladsp_library() is False:
        logging.error('No or wrong version of Python package camilladsp installed, requires version %d or higher.', MIN_CDSP_MAJOR_VERSION)
        exit(1)

    logging.info('start-up mpd2cdspvolume')

    dynamic_range : Optional[float]= None
    volume_offset : Optional[float]= None

    config_file = args.config
    if config_file and config_file.is_file() is False:
        logging.error('Supplied config file "%s" can\'t be read.', config_file)
        exit(1)
    elif config_file:
        logging.info('config file: "%s"', config_file )
        try:
            dynamic_range, volume_offset = get_config(config_file)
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
    monitor = MPDMixerMonitor(host = args.mpd_host, port = args.mpd_port, callback = cdsp.update_cdsp_volume, dynamic_range=dynamic_range, volume_offset=volume_offset)

    signal.signal(signal.SIGINT, monitor.exit_gracefully)
    signal.signal(signal.SIGTERM, monitor.exit_gracefully)

    monitor.run_monitor()

    if pid_file and pid_file.exists():
        pid_file.unlink()

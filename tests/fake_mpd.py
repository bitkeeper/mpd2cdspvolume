"""
Minimal fake MPD server for tests.

Supports the commands used by mpd2cdspvolume: idle, noidle, status, setvol and close.
Runs its own asyncio loop in a background thread, so it can be used from synchronous tests
and from tests that run their own event loop.
"""
import asyncio
import threading
from typing import Optional


class _Client:
    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer
        self.changed: set = set()
        self.event = asyncio.Event()

    def notify(self, subsystem: str):
        self.changed.add(subsystem)
        self.event.set()

    def take_changes(self) -> bytes:
        lines = ''.join('changed: {}\n'.format(c) for c in sorted(self.changed))
        self.changed.clear()
        self.event.clear()
        return lines.encode()


class FakeMPD:
    def __init__(self, volume: Optional[int] = 50, state: str = 'play'):
        self._volume = volume
        self._state = state
        self._clients: set = set()
        self._server = None
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self.port: Optional[int] = None
        self.connections = 0
        self.status_requests = 0
        self.setvol_requests = []

    # ------------------------------------------------------------------
    # control from the test thread

    def _call(self, coro_or_func, *args):
        if asyncio.iscoroutinefunction(coro_or_func):
            return asyncio.run_coroutine_threadsafe(coro_or_func(*args), self._loop).result(5)
        fut = asyncio.run_coroutine_threadsafe(self._run_sync(coro_or_func, *args), self._loop)
        return fut.result(5)

    @staticmethod
    async def _run_sync(func, *args):
        return func(*args)

    def start(self, port: int = 0) -> int:
        self._call(self._start, port)
        return self.port

    def stop(self):
        """ Stop listening and drop all clients """
        self._call(self._stop)

    def drop_clients(self):
        """ Close all client connections, keep listening """
        self._call(self._drop_clients)

    def set_volume(self, volume: Optional[int]):
        """ Set the volume (None: no mixer, volume is left out of status) and notify idle clients """
        self._call(self._set_volume, volume)

    def set_state(self, state: str):
        """ Set the player state (play, pause, stop) and notify idle clients """
        self._call(self._set_state, state)

    def close(self):
        try:
            self.stop()
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(5)

    @property
    def volume(self) -> Optional[int]:
        return self._volume

    # ------------------------------------------------------------------
    # server side

    async def _start(self, port):
        self._server = await asyncio.start_server(self._handle, '127.0.0.1', port, reuse_address=True)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _stop(self):
        if self._server:
            self._server.close()
            # since Python 3.12 wait_closed() waits for all connections: close the clients first
            self._drop_clients()
            await self._server.wait_closed()
            self._server = None
        self._drop_clients()

    def _drop_clients(self):
        for client in list(self._clients):
            client.writer.close()
        self._clients.clear()

    def _set_volume(self, volume):
        self._volume = volume
        for client in self._clients:
            client.notify('mixer')

    def _set_state(self, state):
        self._state = state
        for client in self._clients:
            client.notify('player')

    def _status(self) -> bytes:
        self.status_requests += 1
        lines = ''
        if self._volume is not None:
            lines += 'volume: {}\n'.format(self._volume)
        lines += 'repeat: 0\nrandom: 0\nstate: {}\nOK\n'.format(self._state)
        return lines.encode()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        client = _Client(writer)
        self._clients.add(client)
        self.connections += 1
        read_task = None
        try:
            writer.write(b'OK MPD 0.25.0\n')
            await writer.drain()
            while True:
                if read_task is None:
                    read_task = asyncio.ensure_future(reader.readline())
                line = await read_task
                read_task = None
                if not line:
                    break
                cmd = line.decode().strip()

                if cmd.startswith('idle'):
                    if not client.changed:
                        event_task = asyncio.ensure_future(client.event.wait())
                        read_task = asyncio.ensure_future(reader.readline())
                        done, _ = await asyncio.wait({event_task, read_task}, return_when=asyncio.FIRST_COMPLETED)
                        if event_task not in done:
                            event_task.cancel()
                            line = read_task.result()
                            read_task = None
                            if not line:
                                break
                            # noidle (or anything else) ends the idle
                    writer.write(client.take_changes() + b'OK\n')
                elif cmd == 'noidle':
                    pass        # MPD ignores noidle outside idle
                elif cmd == 'status':
                    writer.write(self._status())
                elif cmd.startswith('setvol'):
                    value = int(cmd.split(None, 1)[1].strip('"'))
                    self.setvol_requests.append(value)
                    if self._volume is None:
                        writer.write(b'ACK [52@0] {setvol} problems setting volume\n')
                    else:
                        self._set_volume(value)     # notifies all clients, also this one
                        writer.write(b'OK\n')
                elif cmd == 'close':
                    break
                else:
                    writer.write('ACK [5@0] {{}} unknown command "{}"\n'.format(cmd).encode())
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if read_task is not None:
                read_task.cancel()
            self._clients.discard(client)
            writer.close()

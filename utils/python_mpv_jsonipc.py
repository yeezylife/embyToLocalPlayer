import threading
import socket
import json
import os
import time
import subprocess
import random
import queue
import logging
import math

log = logging.getLogger('mpv-jsonipc')

if os.name == "nt":
    import _winapi
    from multiprocessing.connection import PipeConnection

TIMEOUT = 120

# Largest timeout handed to socket.settimeout / monotonic arithmetic.
# inf is the natural spelling of the documented timeout=None (wait
# indefinitely); nan and absurd magnitudes used to reach settimeout,
# raise OverflowError/ValueError inside send(), and tear down a healthy
# connection as if the peer had died.
_MAX_TIMEOUT = 1e9


def _normalize_timeout(timeout):
    """None/inf -> None (indefinite); nan -> ValueError; huge -> capped.

    Raises before anything is sent, so a bad timeout never desyncs or
    kills the stream. Only real numbers are accepted: strings such as
    "5"/"inf" used to be silently coerced by float(), and a huge int
    (10**400) raised OverflowError from float() instead of capping.
    A non-positive result means "already expired"; callers decide
    whether that is a TimeoutError or (unbind) a documented skip.
    """
    if timeout is None:
        return None
    if isinstance(timeout, bool):
        raise ValueError("timeout must be a number, not bool")
    if not isinstance(timeout, (int, float)):
        raise TypeError("timeout must be a number, not {0}".format(
            type(timeout).__name__))
    if isinstance(timeout, int):
        if timeout > _MAX_TIMEOUT:
            return _MAX_TIMEOUT
        if timeout < -1:
            return -1.0
        return float(timeout)
    value = timeout
    if math.isnan(value):
        raise ValueError("timeout must not be nan")
    if math.isinf(value):
        return None if value > 0 else -1.0
    return min(value, _MAX_TIMEOUT)

# Upper bound for one IPC line, terminated or not; a peer streaming an
# endless (or merely enormous) message must not grow the receive buffer
# or the JSON parser without limit.
_MAX_IPC_LINE = 16 * 1024 * 1024


class _IpcLineBuffer:
    """Incremental newline framing for the IPC byte stream.

    ``feed(chunk)`` returns ``(lines, overflow)``: complete lines are
    returned even when the chunk ends mid-message, so a reply followed by
    a partial event in the same chunk is not held hostage until the rest
    of the event arrives. ``overflow`` means one line (terminated or
    still residual) exceeded _MAX_IPC_LINE: that line is not returned and
    the stream is unusable, so the caller closes the connection.

    The scan position is remembered between chunks, so a long line
    arriving in many small chunks (Windows pipe reads) costs linear, not
    quadratic, copying/scanning.
    """

    def __init__(self):
        self._buffer = bytearray()
        self._searched = 0  # prefix already known to contain no newline

    def feed(self, chunk):
        self._buffer += chunk
        lines = []
        start = 0
        while True:
            newline = self._buffer.find(b'\n', max(start, self._searched))
            if newline < 0:
                break
            if newline - start > _MAX_IPC_LINE:
                return lines, True
            lines.append(bytes(self._buffer[start:newline]))
            start = newline + 1
        residual = len(self._buffer) - start
        if residual > _MAX_IPC_LINE:
            return lines, True
        del self._buffer[:start]
        self._searched = residual
        return lines, False


def _split_ipc_lines(buffer):
    """Split *buffer* into (complete lines, residual, overflow).

    Kept for compatibility; the socket threads use _IpcLineBuffer.
    Semantics match _IpcLineBuffer.feed: lines before the first
    overlong line are returned, the overlong line and everything after
    it are discarded (the stream is unusable), and ``overflow`` is set.
    Previously valid lines after an overlong one were still returned,
    so a caller dispatching them would act on a desynchronized stream.
    """
    parts = buffer.split(b'\n')
    residual = parts.pop()
    lines = []
    for part in parts:
        if len(part) > _MAX_IPC_LINE:
            return lines, b'', True
        lines.append(part)
    if len(residual) > _MAX_IPC_LINE:
        return lines, b'', True
    return lines, residual, False


class _QuitGate:
    """Atomically decide whether a socket thread fires quit_callback.

    Peer death and intentional stop() race: whichever claims the gate
    first wins. If stop() claims first, the callback is suppressed; if
    the peer-death path claims first, the callback fires exactly once
    even if stop() runs while it is being delivered. Checking a flag in
    ``run``'s finally and setting it in ``stop`` without a common lock
    allowed both double-firing and swallowing.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._decided = False
        self._stop_requested = False
        # Cleared the moment quit is claimed, set when delivery
        # finishes: terminate(join=True) can wait (bounded) for an
        # async-dispatched callback instead of returning before it
        # runs and letting it resurrect a stopped player.
        self._delivery_done = threading.Event()
        self._delivery_done.set()
        self._delivery_thread = None
        self._quit_fired = False

    def request_stop(self):
        with self._lock:
            self._stop_requested = True

    @property
    def stop_requested(self):
        with self._lock:
            return self._stop_requested

    def claim_quit(self):
        """True exactly once, and only if stop() did not claim first."""
        with self._lock:
            if self._decided:
                return False
            self._decided = True
            if self._stop_requested:
                return False
            self._delivery_done.clear()
            return True

    @property
    def quit_claimed(self):
        # True from the claim instant (before async delivery runs),
        # so is_alive() stops reporting a dead connection as alive
        # during the dispatch window.
        with self._lock:
            return self._quit_fired or not self._delivery_done.is_set()

    def finish_delivery(self):
        with self._lock:
            self._quit_fired = True
            self._delivery_thread = None
        self._delivery_done.set()

    def wait_delivery(self, timeout=2):
        """Bounded wait for a claimed quit callback to finish.

        No-op when nothing was claimed, and when called from the
        delivery thread itself (user callback calling terminate()).
        """
        if threading.current_thread() is self._delivery_thread:
            return True
        return self._delivery_done.wait(timeout)


def _notify_quit(owner, async_dispatch=False):
    """Claim the quit gate and deliver quit_callback exactly once.

    Delivery never raises into the caller: a callback raising even
    BaseException must not mask the send error that discovered the
    death, nor kill the recv thread before it closes its end.
    ``async_dispatch`` is for the send path, where the caller holds
    MPVInter.socket_lock: a callback that blocks (or issues its own
    command, deadlocking on that lock) must not stall every other
    command behind it, so it runs on its own daemon thread.

    The claim itself is synchronous: an optional
    ``owner._quit_claimed_callback`` runs immediately (MPVInter marks
    itself closed / wakes waiters), so is_alive() and in-flight
    commands see the death even while delivery is still queued.
    If the dispatch thread cannot start (resource exhaustion -- the
    process is already under pressure), delivery falls back to
    synchronous instead of losing the quit entirely (exactly-once
    must not become exactly-zero) or masking the send error.
    """
    callback = getattr(owner, "quit_callback", None)
    if callback is None or not owner._quit_gate.claim_quit():
        return False
    claimed_hook = getattr(owner, "_quit_claimed_callback", None)
    if claimed_hook is not None:
        try:
            claimed_hook()
        except BaseException:
            log.error("quit claimed hook failed.", exc_info=1)

    def deliver():
        try:
            callback()
        except BaseException:
            log.error("quit_callback failed.", exc_info=1)
        finally:
            owner._quit_gate.finish_delivery()

    if async_dispatch:
        try:
            thread = threading.Thread(target=deliver, daemon=True)
            owner._quit_gate._delivery_thread = thread
            thread.start()
        except BaseException:
            # Construction can fail too (resource exhaustion), not just
            # start(): it must not mask the send error that discovered
            # the death, lose the callback, or leave the gate claimed
            # with delivery never finishing.
            log.error("quit dispatch thread failed to start; "
                      "delivering synchronously.", exc_info=1)
            owner._quit_gate._delivery_thread = threading.current_thread()
            deliver()
    else:
        owner._quit_gate._delivery_thread = threading.current_thread()
        deliver()
    return True


def _dispatch_ipc_lines(lines, callback):
    for item in lines:
        if not item:
            continue
        try:
            callback(json.loads(item.decode('utf-8', 'ignore')))
        except Exception:
            # One malformed message must not kill the connection thread.
            log.warning('Ignoring malformed IPC message.', exc_info=1)

# Older MPV versions do not allow us to dynamically retrieve the command list.
FALLBACK_COMMAND_LIST = [
    'ignore', 'seek', 'revert-seek', 'quit', 'quit-watch-later', 'stop', 'frame-step', 'frame-back-step',
    'playlist-next', 'playlist-prev', 'playlist-shuffle', 'playlist-unshuffle', 'sub-step', 'sub-seek',
    'print-text', 'show-text', 'expand-text', 'expand-path', 'show-progress', 'sub-add', 'audio-add',
    'video-add', 'sub-remove', 'audio-remove', 'video-remove', 'sub-reload', 'audio-reload', 'video-reload',
    'rescan-external-files', 'screenshot', 'screenshot-to-file', 'screenshot-raw', 'loadfile', 'loadlist',
    'playlist-clear', 'playlist-remove', 'playlist-move', 'run', 'subprocess', 'set', 'change-list', 'add',
    'cycle', 'multiply', 'cycle-values', 'enable-section', 'disable-section', 'define-section', 'ab-loop',
    'drop-buffers', 'af', 'vf', 'af-command', 'vf-command', 'ao-reload', 'script-binding', 'script-message',
    'script-message-to', 'overlay-add', 'overlay-remove', 'osd-overlay', 'write-watch-later-config',
    'hook-add', 'hook-ack', 'mouse', 'keybind', 'keypress', 'keydown', 'keyup', 'apply-profile',
    'load-script', 'dump-cache', 'ab-loop-dump-cache', 'ab-loop-align-cache']

class MPVError(Exception):
    """An error originating from MPV or due to a problem with MPV."""
    def __init__(self, *args, **kwargs):
        super(MPVError, self).__init__(*args, **kwargs)

class WindowsSocket(threading.Thread):
    """
    Wraps a Windows named pipe in a high-level interface. (Internal)

    Data is automatically encoded and decoded as JSON. The callback
    function will be called for each inbound message.
    """
    def __init__(self, ipc_socket, callback=None, quit_callback=None, quit_gate=None):
        """Create the wrapper.

        *ipc_socket* is the pipe name. (Not including \\\\.\\pipe\\)
        *callback(json_data)* is the function for recieving events.
        *quit_callback* is called when the socket connection dies.
        """
        ipc_socket = "\\\\.\\pipe\\" + ipc_socket
        self.callback = callback
        self.quit_callback = quit_callback
        # An intentional shutdown is not a peer death and must not fire
        # quit_callback; the gate makes that decision atomic with run().
        self._quit_gate = quit_gate if quit_gate is not None else _QuitGate()

        access = _winapi.GENERIC_READ | _winapi.GENERIC_WRITE
        # Connection may fail at first. Poll for the same ~5 seconds as before,
        # but more often, so a pipe that appears early is connected to early.
        for _ in range(20):
            try:
                pipe_handle = _winapi.CreateFile(
                    ipc_socket, access, 0, _winapi.NULL, _winapi.OPEN_EXISTING,
                    _winapi.FILE_FLAG_OVERLAPPED, _winapi.NULL
                    )
                break
            except OSError:
                time.sleep(0.25)
        else:
            raise MPVError("Cannot connect to pipe.")
        try:
            self.socket = PipeConnection(pipe_handle)
        except BaseException:
            # PipeConnection takes ownership of the handle only on
            # success; a failed construction must not leak it.
            try:
                _winapi.CloseHandle(pipe_handle)
            except BaseException:
                pass
            raise
        try:
            if self.callback is None:
                self.callback = lambda data: None
            # Daemon: a pipe whose peer never answers must not keep the
            # whole process (or a failed MPV.__init__) alive forever.
            threading.Thread.__init__(self, daemon=True)
        except BaseException:
            self._close_pipe(self.socket)
            raise

    def stop(self, join=True):
        """Terminate the thread.

        Closing a Windows pipe does not reliably wake a thread blocked in
        ``recv_bytes`` when the peer stays silent, so the join is bounded
        (the thread is a daemon) instead of hanging the caller forever.
        """
        self._quit_gate.request_stop()
        sock, self.socket = self.socket, None
        # Same contract as UnixSocket.stop: close errors never skip
        # the join; an ordinary Exception is swallowed, a
        # BaseException (Ctrl-C during close) is re-raised after it.
        pending = self._close_pipe(sock) if sock is not None else None
        if join and self.ident is not None and threading.current_thread() is not self:
            self.join(timeout=2)
            if self.is_alive():
                log.warning("Windows pipe thread did not stop within 2s; leaving it as daemon.")
        if pending is not None and not isinstance(pending, Exception):
            raise pending

    def send(self, data, timeout=None):
        """Send *data* to the pipe, encoded as JSON.

        *timeout* cannot be honoured here: PipeConnection.send_bytes has
        no timeout knob and a blocking WriteFile on a full pipe is not
        interruptible from Python (unverified on real Windows). Callers
        still bound their lock acquisition and reply wait by deadline,
        so one stuck pipe write cannot hang every other command past
        its timeout -- only the writer itself. Whether send_bytes can
        partial-write a large line is likewise unverified; chunking
        below keeps each WriteFile modest, which is harmless on a byte
        stream either way.
        """
        # Validate (nan) / normalize (inf, huge) even though the pipe
        # cannot honour a timeout: same contract as Unix, and a bad
        # timeout must not be mistaken for a dead pipe. An expired
        # timeout sends nothing (the stream stays healthy), exactly
        # as on Unix; it used to discard the normalized value and
        # write anyway.
        timeout = _normalize_timeout(timeout)
        if timeout is not None and timeout <= 0:
            raise TimeoutError("timed out sending to MPV")
        sock = self.socket
        if sock is None:
            raise BrokenPipeError("pipe is closed")
        payload = json.dumps(data).encode('utf-8') + b'\n'
        try:
            for offset in range(0, len(payload), 65536):
                sock.send_bytes(payload[offset:offset + 65536])
        except BaseException as ex:
            # A failed chunk may have partial-written the JSON line, so
            # the stream is desynchronized exactly as on the Unix path:
            # close the pipe instead of letting the next command glue
            # onto the truncated line and every later command wait out
            # its deadline with quit never firing. Closing should give
            # the recv thread EOF; claim the quit gate here as well in
            # case a blocked recv_bytes does not wake on close (the
            # gate keeps quit_callback exactly-once and stop() wins).
            # Async: the sender holds MPVInter.socket_lock, and the
            # callback must neither block behind it nor re-enter it.
            self._close_pipe(sock)
            _notify_quit(self, async_dispatch=True)
            if isinstance(ex, OSError) and len(ex.args) == 1 \
                    and ex.args[0] == "handle is closed":
                raise BrokenPipeError("handle is closed") from ex
            raise

    def _close_pipe(self, sock):
        """Close *sock*; return the close error instead of raising it.

        Send/run cleanup paths ignore the return value so a close
        failure never masks the original error or suppresses quit;
        stop() re-raises a BaseException from it after joining.
        """
        if self.socket is sock:
            self.socket = None
        try:
            sock.close()
        except BaseException as ex:
            return ex
        return None

    def run(self):
        """Process pipe events. Do not run this directly. Use *start*."""
        sock = self.socket
        framing = _IpcLineBuffer()
        try:
            while True:
                # 64K reads: 2K made large replies (playlist/property-list)
                # arrive in hundreds of chunks. Unverified on real
                # Windows, but ReadFile with a bigger buffer is the same
                # call recv_bytes already made.
                current_data = sock.recv_bytes(65536)
                if current_data == b'':
                    break
                lines, overflow = framing.feed(current_data)
                _dispatch_ipc_lines(lines, self.callback)
                if overflow:
                    log.error("Pipe message exceeded %d bytes; closing.", _MAX_IPC_LINE)
                    break
        except EOFError:
            pass
        except BaseException:
            # Includes Exception and a BaseException landing in
            # recv_bytes: the finally below closes our end and fires
            # quit either way; dying silently with is_alive() stale
            # (or propagating out of the thread) helps nobody.
            if not self._quit_gate.stop_requested:
                log.error("Pipe connection died.", exc_info=1)
        finally:
            # Overflow/EOF/death: close our end too. With no
            # quit_callback nobody else would, and the fd (and a sender
            # still holding the pipe) would linger on a dead stream.
            if sock is not None:
                self._close_pipe(sock)
            _notify_quit(self)

class UnixSocket(threading.Thread):
    """
    Wraps a Unix/Linux socket in a high-level interface. (Internal)
    
    Data is automatically encoded and decoded as JSON. The callback
    function will be called for each inbound message.
    """
    def __init__(self, ipc_socket, callback=None, quit_callback=None, quit_gate=None):
        """Create the wrapper.

        *ipc_socket* is the path to the socket.
        *callback(json_data)* is the function for recieving events.
        *quit_callback* is called when the socket connection dies.
        """
        self.ipc_socket = ipc_socket
        self.callback = callback
        self.quit_callback = quit_callback
        self._quit_gate = quit_gate if quit_gate is not None else _QuitGate()
        self.socket = socket.socket(socket.AF_UNIX)
        try:
            self.socket.connect(self.ipc_socket)
            if self.callback is None:
                self.callback = lambda data: None
            # Daemon: a peer that connects but never answers must not
            # keep the whole process (or a failed MPV.__init__) alive
            # forever.
            threading.Thread.__init__(self, daemon=True)
        except BaseException:
            # Ctrl-C/SystemExit during connect (or thread setup) must
            # close the socket too, not just ordinary connect errors.
            self._close_socket(self.socket)
            self.socket = None
            raise

    def stop(self, join=True):
        """Terminate the thread.

        ``SHUT_WR`` alone does not wake a thread blocked in ``recv`` when
        the peer stays silent; shutting down both directions does. The
        join is still bounded as a backstop (the thread is a daemon), so
        cleanup of a half-built MPV can never hang indefinitely.
        """
        self._quit_gate.request_stop()
        sock, self.socket = self.socket, None
        # Same contract as WindowsSocket.stop: close errors never
        # skip the join; an ordinary Exception is swallowed, a
        # BaseException (Ctrl-C during shutdown/close, previously
        # swallowed inside _close_socket) is re-raised after it.
        pending = self._close_socket(sock) if sock is not None else None
        if join and self.ident is not None and threading.current_thread() is not self:
            self.join(timeout=2)
            if self.is_alive():
                log.warning("Unix socket thread did not stop within 2s; leaving it as daemon.")
        if pending is not None and not isinstance(pending, Exception):
            raise pending

    def send(self, data, timeout=None):
        """Send *data* to the socket, encoded as JSON.

        *timeout* bounds the write itself. It is applied with
        ``settimeout``, which also affects the recv thread sharing this
        socket; that thread treats a recv timeout as "keep waiting"
        (see run()), and the timeout is restored to blocking afterwards.
        Senders are serialized by MPVInter.socket_lock, so no second
        sender can observe the temporary timeout. A write that fails or
        times out may have partial-written the JSON line, so the stream
        is desynchronized: shut the socket down (waking recv, which
        reports the death through quit_callback) instead of letting the
        next command glue onto the truncated line.
        """
        # Normalize before touching the socket: inf means indefinite
        # (like None), huge is capped, nan raises here -- none of
        # them may reach settimeout and tear down a healthy stream.
        timeout = _normalize_timeout(timeout)
        if timeout is not None and timeout <= 0:
            # Expired before sending: write nothing, keep the healthy
            # stream (same as Windows). Previously the write went out
            # with a 1ms settimeout floor.
            raise TimeoutError("timed out sending to MPV")
        sock = self.socket
        if sock is None:
            raise BrokenPipeError("socket is closed")
        # sendall: a short write would silently truncate the JSON line
        # and glue the remainder onto the next command.
        payload = json.dumps(data).encode('utf-8') + b'\n'
        if timeout is not None:
            try:
                sock.settimeout(max(timeout, 0.001))
            except BaseException:
                # No byte was written, but whether the timeout was
                # applied is unknown (Ctrl-C mid-call): the recv
                # thread could be left spinning on a timed socket
                # and later sends inherit the state. Treat the
                # stream as unusable, like a failed restore below.
                self._fail_send(sock)
                raise
        try:
            sock.sendall(payload)
        except (socket.timeout, TimeoutError) as ex:
            self._fail_send(sock)
            raise TimeoutError("timed out sending to MPV") from ex
        except BaseException:
            # Includes KeyboardInterrupt/SystemExit landing mid-write:
            # a partial JSON line may be on the wire, so the stream is
            # desynchronized exactly as for an OSError. Close + quit,
            # then let the BaseException propagate.
            self._fail_send(sock)
            raise
        if timeout is not None:
            try:
                sock.settimeout(None)
            except BaseException:
                # Restore failed (e.g. Ctrl-C, concurrent close): the
                # socket is left with a send timeout the recv thread
                # would spin on, so treat the stream as unusable
                # rather than silently keeping it.
                self._fail_send(sock)
                raise

    def _fail_send(self, sock):
        # Symmetric with the Windows path: mark the socket gone and
        # claim quit here instead of relying solely on the recv
        # thread waking from the shutdown -- if that thread already
        # exited (or never wakes), quit would never fire and later
        # sends would keep writing into a desynchronized stream.
        # Async delivery: the sender holds MPVInter.socket_lock.
        if self.socket is sock:
            self.socket = None
        self._close_socket(sock)
        _notify_quit(self, async_dispatch=True)

    @staticmethod
    def _shutdown(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except BaseException as ex:
            return ex # Already disconnected; caller decides.
        return None

    @classmethod
    def _close_socket(cls, sock):
        """Shut down and close *sock*; return the first error, if any.

        Each step is isolated even for BaseException: a Ctrl-C in
        shutdown must not skip close (and vice versa). Send/run
        cleanup paths ignore the return value so it never masks the
        original error; stop() re-raises a BaseException from it
        after joining (the unified stop() contract).
        """
        pending = cls._shutdown(sock)
        try:
            sock.close()
        except BaseException as ex:
            if pending is None:
                pending = ex
        return pending

    def run(self):
        """Process socket events. Do not run this directly. Use *start*."""
        sock = self.socket
        framing = _IpcLineBuffer()
        try:
            while True:
                try:
                    current_data = sock.recv(65536)
                except (socket.timeout, TimeoutError):
                    # A sender temporarily set a socket timeout (see
                    # send()); that is not a peer death.
                    if self._quit_gate.stop_requested:
                        break
                    continue
                if current_data == b'':
                    break
                lines, overflow = framing.feed(current_data)
                _dispatch_ipc_lines(lines, self.callback)
                if overflow:
                    log.error("Socket message exceeded %d bytes; closing.", _MAX_IPC_LINE)
                    break
        except BaseException:
            if not self._quit_gate.stop_requested:
                log.error("Socket connection died.", exc_info=1)
        finally:
            # Overflow/EOF/death: close our end too. With no
            # quit_callback nobody else would, and the fd would linger
            # while senders keep writing into a dead stream.
            if sock is not None:
                if self.socket is sock:
                    self.socket = None
                self._close_socket(sock)
            _notify_quit(self)

class MPVProcess:
    """
    Manages an MPV process, ensuring the socket or pipe is available. (Internal)
    """
    def __init__(self, ipc_socket, mpv_location=None, **kwargs):
        """
        Create and start the MPV process. Will block until socket/pipe is available.

        *ipc_socket* is the path to the Unix/Linux socket or name of the Windows pipe.
        *mpv_location* is the path to mpv. If left unset it tries the one in the PATH.

        All other arguments are forwarded to MPV as command-line arguments.
        """
        if mpv_location is None:
            if os.name == 'nt':
                mpv_location = "mpv.exe"
            else:
                mpv_location = "mpv"
        
        log.debug("Staring MPV from {0}.".format(mpv_location))
        ipc_socket_name = ipc_socket
        if os.name == 'nt':
            ipc_socket = "\\\\.\\pipe\\" + ipc_socket

        if os.name != 'nt' and os.path.exists(ipc_socket):
            os.remove(ipc_socket)

        log.debug("Using IPC socket {0} for MPV.".format(ipc_socket))
        self.ipc_socket = ipc_socket
        args = [mpv_location]
        self._set_default(kwargs, "idle", True)
        self._set_default(kwargs, "input_ipc_server", ipc_socket_name)
        self._set_default(kwargs, "input_terminal", False)
        self._set_default(kwargs, "terminal", False)
        args.extend("--{0}={1}".format(v[0].replace("_", "-"), self._mpv_fmt(v[1]))
                    for v in kwargs.items())
        self.process = subprocess.Popen(args)
        ipc_exists = False
        try:
            for _ in range(100): # Give MPV 10 seconds to start.
                time.sleep(0.1)
                self.process.poll()
                if os.path.exists(ipc_socket):
                    ipc_exists = True
                    log.debug("Found MPV socket.")
                    break
                if self.process.returncode is not None:
                    log.error("MPV failed with returncode {0}.".format(self.process.returncode))
                    break
            else:
                self.process.terminate()
                raise MPVError("MPV start timed out.")
        except MPVError:
            raise # Already terminated above; do not terminate twice.
        except BaseException:
            # Ctrl-C during the start poll: nobody else owns this
            # process yet, so terminate it instead of orphaning an
            # mpv holding the IPC socket. The original exception
            # (not a terminate failure) propagates.
            try:
                self.process.terminate()
            except BaseException:
                log.error("MPV terminate after interrupted start failed.",
                          exc_info=1)
            raise
        
        if not ipc_exists or self.process.returncode is not None:
            self.process.terminate()
            raise MPVError("MPV not started.")

    def _set_default(self, prop_dict, key, value):
        if key not in prop_dict:
            prop_dict[key] = value

    def _mpv_fmt(self, data):
        if data == True:
            return "yes"
        elif data == False:
            return "no"
        else:
            return data

    def stop(self):
        """Terminate the process."""
        pending = None
        try:
            self.process.terminate()
        except BaseException as ex:
            pending = ex
        if os.name != 'nt':
            try:
                os.remove(self.ipc_socket)
            except OSError:
                pass # Already gone (mpv or a concurrent cleanup removed it).
        if pending is not None:
            raise pending

class MPVInter:
    """
    Low-level interface to MPV. Does NOT manage an mpv process. (Internal)
    """
    def __init__(self, ipc_socket, callback=None, quit_callback=None, quit_gate=None):
        """Create the wrapper.

        *ipc_socket* is the path to the Unix/Linux socket or name of the Windows pipe.
        *callback(event_name, data)* is the function for recieving events.
        *quit_callback* is called when the socket connection to MPV dies.
        """
        Socket = UnixSocket
        if os.name == 'nt':
            Socket = WindowsSocket

        self.callback = callback
        self.quit_callback = quit_callback
        if self.callback is None:
            self.callback = lambda event, data: None

        # Command bookkeeping must exist before the socket thread starts:
        # a fast reply (or an immediate disconnect) would otherwise race
        # the attribute assignments below.
        self.command_id = 1
        self.rid_lock = threading.Lock()
        self.socket_lock = threading.Lock()
        self.cid_lock = threading.Lock()
        self.cid_result = {}
        self.cid_wait = {}
        # Set when the connection dies or stop() is called: every in-flight
        # command waiter is woken and fails with BrokenPipeError instead of
        # sleeping until its (default 120s) timeout.
        self._closed = threading.Event()
        self.socket = Socket(ipc_socket, self.event_callback,
                             self._socket_quit, quit_gate=quit_gate)
        # Synchronous at quit-claim time, before async delivery:
        # mark closed and wake waiters immediately so is_alive() and
        # in-flight commands do not see a live connection during the
        # dispatch window.
        self.socket._quit_claimed_callback = self._close
        try:
            self.socket.start()
        except BaseException:
            # The caller never receives this object, so nobody else
            # can close the connected socket: clean up here instead
            # of leaking the connection (and the peer's end of it).
            self._close()
            sock, self.socket = self.socket, None
            try:
                sock.stop(join=False)
            except BaseException:
                log.error("socket cleanup after failed thread start "
                          "failed.", exc_info=1)
            raise

    def _close(self):
        """Mark closed and wake all command waiters. Idempotent."""
        with self.cid_lock:
            self._closed.set()
            waiters = list(self.cid_wait.values())
        for event in waiters:
            event.set()

    def _socket_quit(self):
        # Peer died on its own (intentional stop suppresses this at the
        # socket layer): wake waiters first, then notify the owner, whose
        # terminate() will call stop() and find everything already closed.
        self._close()
        if self.quit_callback:
            self.quit_callback()

    def stop(self, join=True):
        """Terminate the underlying connection."""
        # Wake waiters before the (bounded) socket join so in-flight
        # commands fail fast even if the socket thread is slow to die.
        self._close()
        sock, self.socket = self.socket, None
        if sock is not None:
            sock.stop(join)

    def event_callback(self, data):
        """Internal callback for recieving events from MPV."""
        if not isinstance(data, dict):
            return
        if "request_id" in data:
            request_id = data["request_id"]
            if not isinstance(request_id, int) or isinstance(request_id, bool):
                # Malformed reply (e.g. request_id is a list): ignore it
                # instead of raising in the socket thread and tearing
                # down an otherwise healthy connection.
                log.warning("Ignoring IPC reply with malformed request_id %r.", request_id)
                return
            # Claim the waiter atomically: a reply racing the command's
            # timeout cleanup must neither KeyError here (which the socket
            # thread would treat as a dead connection) nor resurrect an
            # entry nobody will pop. A late reply simply finds no waiter.
            with self.cid_lock:
                event = self.cid_wait.get(data["request_id"])
                if event is not None and data["request_id"] not in self.cid_result:
                    # First reply wins: a duplicate/early second reply
                    # must not overwrite the result the waiter is
                    # about to read.
                    self.cid_result[data["request_id"]] = data
                    event.set()
        elif isinstance(data.get("event"), str):
            self.callback(data["event"], data)
    
    def command(self, command, *args, timeout=TIMEOUT):
        """
        Issue a command to MPV. Will block until completed or timeout is reached.

        *command* is the name of the MPV command

        All further arguments are forwarded to the MPV command.
        Throws TimeoutError if *timeout* seconds (default 120) is reached.
        The timeout is a total budget: registering the waiter, acquiring
        the send lock, writing the command and waiting for the reply all
        share one deadline, so a stuck sender cannot make other commands
        hang past their own timeouts waiting for the lock (their timeout
        used to start only once the reply wait began). ``timeout=None``
        waits indefinitely. A connection that closes at any stage raises
        BrokenPipeError promptly instead of at the deadline.
        """
        timeout = _normalize_timeout(timeout)
        if timeout is not None and timeout <= 0:
            # Expired before anything is registered or sent; range
            # validation precedes the closed-connection check so a
            # bad timeout reports the same error either way.
            raise TimeoutError("No response from MPV.")
        deadline = None if timeout is None else time.monotonic() + timeout

        def remaining():
            return None if deadline is None else deadline - time.monotonic()

        with self.rid_lock:
            command_id = self.command_id
            self.command_id += 1

        event = threading.Event()
        with self.cid_lock:
            if self._closed.is_set():
                raise BrokenPipeError("connection is closed")
            self.cid_wait[command_id] = event

        def discard_waiter():
            with self.cid_lock:
                self.cid_wait.pop(command_id, None)
                self.cid_result.pop(command_id, None)

        command_list = [command]
        command_list.extend(args)
        try:
            # Acquire the send lock in slices so both the deadline and a
            # connection close interrupt the wait for a stuck sender.
            while True:
                if self._closed.is_set():
                    raise BrokenPipeError("connection is closed")
                wait = remaining()
                if wait is not None and wait <= 0:
                    raise TimeoutError("No response from MPV.")
                slice_wait = 0.05 if wait is None else min(0.05, wait)
                if self.socket_lock.acquire(timeout=slice_wait):
                    break
            try:
                if self._closed.is_set():
                    raise BrokenPipeError("connection is closed")
                wait = remaining()
                if wait is not None and wait <= 0:
                    raise TimeoutError("No response from MPV.")
                sock = self.socket
                if sock is None:
                    raise BrokenPipeError("connection is closed")
                sock.send({"command": command_list, "request_id": command_id},
                          timeout=wait)
            finally:
                self.socket_lock.release()
        except BaseException:
            # A failed/timed-out send (mpv already gone, lock convoy)
            # must not leak the waiter.
            discard_waiter()
            raise

        wait = remaining()
        try:
            has_event = event.wait(timeout=None if wait is None else max(wait, 0))
            with self.cid_lock:
                data = self.cid_result.pop(command_id, None)
                self.cid_wait.pop(command_id, None)
                closed = self._closed.is_set()
        except BaseException:
            # Ctrl-C/SystemExit during the wait (or the lock) must
            # not leak the waiter/result entries; a reply landing
            # afterwards finds no waiter and is ignored.
            discard_waiter()
            raise
        if data is not None:
            # A reply that arrived before the connection closed still counts.
            has_event = True
        if has_event and data is not None:
            if data.get("error") != "success":
                if data.get("error") == "property unavailable":
                    return None
                raise MPVError(data.get("error"))
            else:
                return data.get("data")
        if closed:
            raise BrokenPipeError("connection closed while waiting for MPV response")
        raise TimeoutError("No response from MPV.")

class EventHandler(threading.Thread):
    """Event handling thread. (Internal)"""
    def __init__(self):
        """Create an instance of the thread."""
        self.queue = queue.Queue()
        self._dead = threading.Event()
        threading.Thread.__init__(self, daemon=True)
    
    def put_task(self, func, *args):
        """
        Put a new task to the thread.
        
        *func* is the function to call
        
        All further arguments are forwarded to *func*.
        """
        dead = getattr(self, "_dead", None)
        if dead is not None and dead.is_set():
            # Handler already exited (stop()): queueing would leak
            # the task and silently never run it.
            log.warning("EventHandler is stopped; dropping task %r.", func)
            return
        self.queue.put((func, args))

    def stop(self, join=True):
        """Terminate the thread."""
        dead = getattr(self, "_dead", None)
        if dead is None:
            dead = self._dead = threading.Event()
        dead.set() # put_task drops from here on; quit is queued last.
        pending = None
        try:
            self.queue.put("quit")
        except BaseException as ex:
            pending = ex
        if join and self.ident is not None and threading.current_thread() is not self:
            # A user callback may block; cleanup must stay bounded.
            self.join(timeout=2)
        if pending is not None:
            raise pending

    def run(self):
        """Process socket events. Do not run this directly. Use *start*."""
        try:
            while True:
                event = self.queue.get()
                if event == "quit":
                    break
                try:
                    event[0](*event[1])
                except BaseException:
                    # A callback raising SystemExit/KeyboardInterrupt
                    # used to kill this thread silently while queued
                    # tasks said otherwise, and no quit ever fired.
                    # Log and keep handling events, exactly like an
                    # ordinary Exception (and like quit delivery).
                    log.error("EventHandler caught exception from {0}.".format(event), exc_info=1)
        finally:
            dead = getattr(self, "_dead", None)
            if dead is not None:
                dead.set()

class MPV:
    """
    The main MPV interface class. Use this to control MPV.
    
    This will expose all mpv commands as callable methods and all properties.
    You can set properties and call the commands directly.
    
    Please note that if you are using a really old MPV version, a fallback command
    list is used. Not all commands may actually work when this fallback is used.
    """
    def __init__(self, start_mpv=True, ipc_socket=None, mpv_location=None,
                 log_handler=None, loglevel=None, quit_callback=None, **kwargs):
        """
        Create the interface to MPV and process instance.

        *start_mpv* will start an MPV process if true. (Default: True)
        *ipc_socket* is the path to the Unix/Linux socket or name of Windows pipe. (Default: Random Temp File)
        *mpv_location* is the location of MPV for *start_mpv*. (Default: Use MPV in PATH)
        *log_handler(level, prefix, text)* is an optional handler for log events. (Default: Disabled)
        *loglevel* is the level for log messages. Levels are fatal, error, warn, info, v, debug, trace. (Default: Disabled)
        *quit_callback* is called when the socket connection to MPV dies.

        All other arguments are forwarded to MPV as command-line arguments if *start_mpv* is used.

        Construction time is bounded only conditionally: with
        *start_mpv=False* and no *log_handler* a failed attempt costs at
        most the pipe/socket connect poll (~5s on Windows) + the 2s
        property-list command + the 2s command-list command + cleanup
        joins (connection and event handler, 2s each) -- a conservative
        ~13s when every stage is summed, even though some stages are
        mutually exclusive in practice. *log_handler* adds another 2s
        command on top, and *start_mpv=True* adds up to 3 MPVProcess
        starts at 10s each before IPC even begins; callers budgeting
        retries (init_player_instance) must include those stages.
        """
        self.properties = {}
        self.event_bindings = {}
        # Guards event_bindings: bind/unbind happen on caller and handler
        # threads while _callback iterates on the socket thread.
        self._bindings_lock = threading.Lock()
        self.key_bindings = {}
        self.property_bindings = {}
        self.mpv_process = None
        self.mpv_inter = None
        self.quit_callback = quit_callback
        # Guards the mpv_inter/event_handler hand-off between __init__ and
        # terminate(): the socket thread can fire _quit_callback (hence
        # terminate) at any point during construction.
        self._state_lock = threading.Lock()
        self._terminated = False
        # Set by _quit_callback without the state lock, so __init__ can
        # notice a peer death that arrived while handler.start() ran
        # (terminate() itself blocks on the state lock until then).
        self._quit_received = threading.Event()
        # Set when no terminate() cleanup is in flight; a concurrent
        # terminate(join=True) waits on it instead of returning while
        # process/socket teardown is still running.
        self._cleanup_done = threading.Event()
        self._cleanup_done.set()
        self._cleanup_thread = None
        # Created here and handed down to the socket, so terminate()
        # can always find the delivery gate -- even when the quit
        # delivery thread already claimed mpv_inter (terminate
        # join=False inside _quit_callback) and the user callback is
        # still running: a concurrent terminate(join=True) must wait
        # for that delivery, not return immediately.
        self._quit_gate = _QuitGate()
        # Started at the end of __init__: a failed connection must not leak
        # this thread, and tasks queued before start are still processed.
        self.event_handler = EventHandler()
        if ipc_socket is None:
            rand_file = "mpv{0}".format(random.randint(0, 2**48))
            if os.name == "nt":
                ipc_socket = rand_file
            else:
                ipc_socket = "/tmp/{0}".format(rand_file)

        try:
            if start_mpv:
                # Attempt to start MPV 3 times.
                for i in range(3):
                    try:
                        self.mpv_process = MPVProcess(ipc_socket, mpv_location, **kwargs)
                        break
                    except MPVError:
                        log.warning("MPV start failed.", exc_info=1)
                        continue
                else:
                    raise MPVError("MPV process retry limit reached.")

            self.mpv_inter = MPVInter(ipc_socket, self._callback,
                                      self._quit_callback,
                                      quit_gate=self._quit_gate)
            # Bounded: a socket that connects but never answers must fail
            # the connection attempt, not block it for the 120s command
            # timeout. 2s is ample for a local IPC reply; a busy mpv that
            # misses it is retried by the caller's init loop.
            # Older mpv answers "property unavailable" (-> None) for these
            # lists instead of raising; treat that as an empty/fallback
            # list rather than crashing on iterating None.
            property_list = self.command("get_property", "property-list", timeout=2)
            self.properties = set(x.replace("-", "_") for x in property_list
                                  if isinstance(x, str)) if isinstance(property_list, list) else set()
            try:
                raw_commands = self.command("get_property", "command-list", timeout=2)
                command_list = [x["name"] for x in raw_commands
                                if isinstance(x, dict) and isinstance(x.get("name"), str)]
                if not command_list:
                    raise MPVError("empty command list")
            except (MPVError, TimeoutError, TypeError):
                log.warning("Using fallback command list.")
                command_list = FALLBACK_COMMAND_LIST
            for command in command_list:
                object.__setattr__(self, command.replace("-", "_"), self._get_wrapper(command))

            self._dir = list(self.properties)
            self._dir.extend(object.__dir__(self))

            self.observer_id = 1
            self.observer_lock = threading.Lock()
            self.keybind_id = 1
            self.keybind_lock = threading.Lock()

            handler = self.event_handler
            if log_handler is not None and loglevel is not None:
                self.command("request_log_messages", loglevel, timeout=2)
                @self.on_event("log-message")
                def log_handler_event(data):
                    handler.put_task(log_handler, data["level"], data["prefix"], data["text"].strip())

            @self.on_event("property-change")
            def event_handler(data):
                self._dispatch_property_change(data)

            @self.on_event("client-message")
            def client_message_handler(data):
                args = data.get("args") or []
                if len(args) == 2 and args[0] == "custom-bind":
                    callback = self.key_bindings.get(args[1])
                    if callback is not None:
                        handler.put_task(callback)

            # Start under the state lock so terminate() cannot interleave:
            # either it already ran (connection died during construction --
            # fail instead of returning a dead object) or it runs after
            # and stops the started handler.
            with self._state_lock:
                if self._terminated or self._quit_received.is_set():
                    raise ConnectionError("MPV connection closed during initialization")
                handler.start()
                # Re-check after start: an EOF landing during start()
                # fires _quit_callback (user callback already ran) while
                # terminate() waits on this lock. Returning here would
                # hand the caller a dead object it treats as success;
                # fail instead and let the except path clean up.
                if self._terminated or self._quit_received.is_set():
                    raise ConnectionError("MPV connection closed during initialization")
        except BaseException:
            # The caller only sees the exception, never an object it could
            # terminate, so clean up socket/process/handler threads here --
            # for failures at any stage, not just the connection setup.
            try:
                self.terminate()
            except Exception:
                pass
            raise

    def _quit_callback(self):
        """
        Internal handler for quit events.
        """
        quit_received = getattr(self, "_quit_received", None)
        if quit_received is not None:
            quit_received.set()
        # Teardown first: a blocking (or raising) user callback must
        # not delay process/socket cleanup. The connection is already
        # closed at this point, so the callback loses nothing.
        try:
            self.terminate(join=False)
        finally:
            if self.quit_callback is not None:
                self.quit_callback()

    def is_alive(self):
        """Whether the IPC connection is still usable.

        __init__ re-checks for a peer death before returning, but an
        EOF landing after that last check still hands back a dead
        object; callers that retry construction (init_player_instance)
        use this to reject it and try again instead of treating the
        first command's BrokenPipeError as a startup failure.
        """
        inter = getattr(self, "mpv_inter", None)
        quit_received = getattr(self, "_quit_received", None)
        gate = getattr(getattr(inter, "socket", None), "_quit_gate", None)
        return (inter is not None and not inter._closed.is_set()
                and not getattr(self, "_terminated", False)
                and not (gate is not None and gate.quit_claimed)
                and not (quit_received is not None and quit_received.is_set()))

    def _dispatch_property_change(self, data):
        callback = self.property_bindings.get(data.get("id"))
        if callback is None:
            return
        handler = getattr(self, "event_handler", None)
        if handler is None:
            return
        observer_id = data.get("id")
        name, value = data.get("name"), data.get("data")

        def deliver():
            # Re-check at delivery time, not just queue time: an event
            # queued before unbind (or before a failed bind popped the
            # binding) must not call a callback nobody owns any more.
            if self.property_bindings.get(observer_id) is callback:
                callback(name, value)

        handler.put_task(deliver)

    def bind_event(self, name, callback):
        """
        Bind a callback to an MPV event.

        *name* is the MPV event name.
        *callback(event_data)* is the function to call.
        """
        with self._bindings_lock:
            self.event_bindings.setdefault(name, set()).add(callback)

    def unbind_event(self, name, callback=None):
        """Remove *callback* from *name*'s bindings (all of them if omitted)."""
        with self._bindings_lock:
            callbacks = self.event_bindings.get(name)
            if not callbacks:
                return
            if callback is None:
                callbacks.clear()
            else:
                callbacks.discard(callback)
            if not callbacks:
                del self.event_bindings[name]

    def on_event(self, name):
        """
        Decorator to bind a callback to an MPV event.

        @on_event(name)
        def my_callback(event_data):
            pass
        """
        def wrapper(func):
            self.bind_event(name, func)
            return func
        return wrapper

    # Added for compatibility.
    def event_callback(self, name):
        """An alias for on_event to maintain compatibility with python-mpv."""
        return self.on_event(name)

    def on_key_press(self, name):
        """
        Decorator to bind a callback to an MPV keypress event.

        @on_key_press(key_name)
        def my_callback():
            pass
        """
        def wrapper(func):
            self.bind_key_press(name, func)
            return func
        return wrapper

    def bind_key_press(self, name, callback):
        """
        Bind a callback to an MPV keypress event.

        *name* is the key symbol.
        *callback()* is the function to call.
        """
        self.keybind_lock.acquire()
        keybind_id = self.keybind_id
        self.keybind_id += 1
        self.keybind_lock.release()

        bind_name = "bind{0}".format(keybind_id)
        self.key_bindings["bind{0}".format(keybind_id)] = callback
        try:
            self.keybind(name, "script-message custom-bind {0}".format(bind_name))
        except MPVError:
            self.define_section(bind_name, "{0} script-message custom-bind {1}".format(name, bind_name))
            self.enable_section(bind_name)

    def bind_property_observer(self, name, callback, timeout=2):
        """
        Bind a callback to an MPV property change.

        *name* is the property name.
        *callback(name, data)* is the function to call.
        *timeout* bounds the observe_property command (local IPC; the
        old 120s default let a silent-but-connected mpv stall callers
        such as wait_for_property far past their own timeout).

        Returns a unique observer ID needed to destroy the observer.
        On failure no binding is left behind.
        """
        timeout = _normalize_timeout(timeout)
        if timeout is not None and timeout <= 0:
            # Expired before sending: no binding is registered and
            # no observe goes out, so no best-effort unobserve for a
            # never-sent observe is spawned either.
            raise TimeoutError("bind_property_observer timed out")
        with self.observer_lock:
            observer_id = self.observer_id
            self.observer_id += 1

        self.property_bindings[observer_id] = callback
        try:
            self.command("observe_property", observer_id, name, timeout=timeout)
        except BaseException as ex:
            # The handler must not outlive a failed bind: it would be
            # called for every later property change with nobody waiting.
            self.property_bindings.pop(observer_id, None)
            # Any failure after the command may have been sent --
            # including KeyboardInterrupt/SystemExit landing after
            # observe was written --
            # reply timeout, MPVError on a later stage, connection
            # dropping mid-reply -- can leave the observer
            # registered server-side, streaming events for the
            # rest of the session. Only a failure provably before
            # sending would be safe to skip, and command() does
            # not distinguish those, so always best-effort
            # unobserve: for an observer that never registered it
            # is a harmless no-op, and on a dead connection it
            # fails fast in the background. IPC commands on one
            # connection are processed in order, so an unobserve
            # sent now lands after the observe. The caller must
            # not wait another timeout for cleanup.
            try:
                threading.Thread(target=self._best_effort_unobserve,
                                 args=(observer_id,), daemon=True).start()
            except BaseException:
                # Thread creation failed: a short synchronous
                # attempt beats leaking the observer, and must
                # not mask the original bind failure.
                try:
                    self._best_effort_unobserve(observer_id, budget=4)
                except BaseException:
                    log.error("synchronous unobserve fallback failed.",
                              exc_info=1)
            raise
        return observer_id

    def _best_effort_unobserve(self, observer_id, budget=130):
        # The unobserve budget includes acquiring the send lock, so a
        # stuck sender can starve an attempt entirely. The old 2x2s
        # window could not cover its own stated case: a sender stuck
        # in send for >4s that eventually succeeds (connection stays
        # alive, observer streams all session). A default-timeout
        # sender holds the lock up to TIMEOUT seconds, so retry for
        # budget=130s in a daemon thread; a dead connection
        # (BrokenPipeError/MPVError) ends it immediately, as does
        # terminate() closing the inter.
        deadline = time.monotonic() + budget
        base_failures = 0
        while True:
            inter = getattr(self, "mpv_inter", None)
            if inter is None or inter._closed.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                self.command("unobserve_property", observer_id,
                             timeout=min(2, remaining))
                return
            except TimeoutError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                time.sleep(min(1.0, remaining))
            except Exception:
                return # Peer gone / rejected; nothing more can be done.
            except BaseException:
                # A BaseException from command() (mock/SystemExit in
                # this daemon thread) must not kill the retry loop
                # silently on the first hit; retry a bounded number
                # of times, then give up logged.
                base_failures += 1
                log.error("best-effort unobserve interrupted (%d).",
                          base_failures, exc_info=1)
                if base_failures >= 3:
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                time.sleep(min(1.0, remaining))

    def unbind_property_observer(self, observer_id, timeout=2):
        """
        Remove callback to an MPV property change.

        *observer_id* is the id returned by bind_property_observer.
        The local binding is always removed; with ``timeout <= 0`` the
        unobserve command is skipped entirely (mpv keeps the observer,
        whose events then find no binding and are ignored).
        """
        try:
            # Normalize inside the try: a bad timeout (nan/string)
            # used to raise before the finally and leak the binding.
            timeout = _normalize_timeout(timeout)
            if timeout is None or timeout > 0:
                self.command("unobserve_property", observer_id, timeout=timeout)
        finally:
            self.property_bindings.pop(observer_id, None)

    def property_observer(self, name):
        """
        Decorator to bind a callback to an MPV property change.

        @property_observer(property_name)
        def my_callback(name, data):
            pass
        """
        def wrapper(func):
            self.bind_property_observer(name, func)
            return func
        return wrapper

    def wait_for_property(self, name, timeout=30):
        """
        Waits for the value of a property to change.

        *name* is the name of the property. Raises TimeoutError after
        *timeout* seconds (None waits indefinitely) and BrokenPipeError
        if the connection closes first -- a paused player whose property
        never changes must not block the caller forever. *timeout* is a
        total budget covering the initial-value read, the bind, the wait
        and the unbind, not just the wait: bind/unbind used to run with
        the 120s command default outside the deadline.

        The initial value is read before binding and compared with the
        first property-change event. mpv normally sends that event with
        the current value right after observe_property, and it must not
        count as a change; but for an unavailable property there may be
        no initial event, in which case blindly swallowing the first
        event would eat the first real change. Comparing values handles
        both: an initial event equal to the pre-bind value is ignored,
        a different first value is a change that already happened.
        """
        timeout = _normalize_timeout(timeout)
        if timeout is not None and timeout <= 0:
            raise TimeoutError(
                "property {0!r} did not change within {1}s".format(name, timeout))
        deadline = None if timeout is None else time.monotonic() + timeout
        # Reserve a slice of the budget for the unbind so cleanup also
        # finishes inside the deadline.
        reserve = 0 if deadline is None else min(1.0, timeout * 0.1)

        def remaining():
            return None if deadline is None else deadline - time.monotonic()

        # Stage caps scale with the total budget: a fixed 2s cap made
        # wait_for_property(timeout=30) fail at the get/observe stage
        # whenever a busy mpv answered slower than 2s, and callers
        # read that TimeoutError as "paused, add anyway" -- the exact
        # early-add the wait exists to prevent. A third of the budget
        # per stage still leaves the wait itself the largest share.
        stage_cap = 2 if timeout is None else max(2.0, timeout / 3)

        def stage_timeout(cap):
            wait = remaining()
            if wait is None:
                return cap
            return max(min(cap, wait - reserve), 0.001)

        initial = self.command("get_property", name,
                               timeout=stage_timeout(stage_cap))
        event = threading.Event()
        first_event = True
        def handler(_name=None, data=None):
            nonlocal first_event
            if first_event:
                first_event = False
                if data == initial:
                    return
            event.set()
        observer_id = self.bind_property_observer(
            name, handler, timeout=stage_timeout(stage_cap))
        try:
            while not event.is_set():
                inter = getattr(self, "mpv_inter", None)
                if inter is None or inter._closed.is_set():
                    raise BrokenPipeError("MPV connection closed while waiting for property")
                wait = remaining()
                if wait is not None:
                    wait -= reserve
                    if wait <= 0:
                        raise TimeoutError(
                            "property {0!r} did not change within {1}s".format(name, timeout))
                    wait = min(0.05, wait)
                else:
                    wait = 0.05
                event.wait(wait)
        finally:
            wait = remaining()
            try:
                self.unbind_property_observer(
                    observer_id,
                    timeout=stage_cap if wait is None
                    else min(stage_cap, max(wait, 0)))
            except (OSError, MPVError, TimeoutError):
                pass # Connection already gone; the binding is popped anyway.

    def _get_wrapper(self, name):
        def wrapper(*args):
            return self.command(name, *args)
        return wrapper

    def _callback(self, event, data):
        handler = getattr(self, "event_handler", None)
        if handler is None:
            return
        # Snapshot under the lock: a callback binding/unbinding from
        # another thread must not raise "Set changed size during
        # iteration" here and kill the socket thread (hence terminate).
        with self._bindings_lock:
            callbacks = list(self.event_bindings.get(event, ()))
        for callback in callbacks:
            handler.put_task(callback, data)

    def play(self, url):
        """Play the specified URL. An alias to loadfile()."""
        self.loadfile(url)

    def __del__(self):
        try:
            self.terminate()
        except Exception:
            pass

    def terminate(self, join=True):
        """Terminate the connection to MPV and process (if *start_mpv* is used).

        Idempotent, thread-safe and safe on a partially constructed
        instance, so ``__del__`` after a failed ``__init__`` does not raise
        or stop anything twice. References are claimed under the state
        lock first; the (bounded) joins happen outside it so a concurrent
        ``command()`` fails fast instead of waiting on cleanup.

        With ``join=True`` this also waits (bounded, 2s) for a quit
        callback claimed but still being delivered asynchronously, and
        for a concurrent terminate()'s cleanup, so it does not return
        while teardown -- or a callback that could resurrect the
        player -- is still in flight. A blocking user callback past
        that bound is not waited on forever.
        """
        lock = getattr(self, "_state_lock", None)
        if lock is None:  # __init__ did not get far enough to create it
            return
        cleanup_done = getattr(self, "_cleanup_done", None)
        with lock:
            # No early return on _terminated: a quit during __init__ can
            # run terminate() before mpv_inter is even assigned, and the
            # cleanup call after construction fails must still claim the
            # reference assigned in the meantime. Idempotence comes from
            # the references being None after the first claim.
            self._terminated = True
            process, self.mpv_process = self.mpv_process, None
            inter, self.mpv_inter = self.mpv_inter, None
            handler, self.event_handler = self.event_handler, None
            # Prefer the gate stashed at construction: when the quit
            # delivery thread already claimed inter (its terminate
            # join=False) and the user callback is still running,
            # inter is None here and a gate captured only from it
            # would make this join=True return immediately.
            gate = getattr(self, "_quit_gate", None) or getattr(
                getattr(inter, "socket", None), "_quit_gate", None)
            claimed_any = any(x is not None
                              for x in (process, inter, handler))
            if claimed_any and cleanup_done is not None:
                cleanup_done.clear()
                self._cleanup_thread = threading.current_thread()
        pending = None
        try:
            # Each cleanup step is isolated -- even for BaseException:
            # one failing (process.stop raising KeyboardInterrupt)
            # must not skip the rest, whose references are already
            # claimed above and could never be retried. The first
            # BaseException is re-raised after all steps ran.
            for label, cleanup in (("process", process),
                                   ("connection", inter),
                                   ("event handler", handler)):
                if cleanup is None:
                    continue
                try:
                    if cleanup is process:
                        cleanup.stop()
                    else:
                        cleanup.stop(join)
                except BaseException as ex:
                    log.error("MPV terminate: %s cleanup failed.",
                              label, exc_info=1)
                    if pending is None and not isinstance(ex, Exception):
                        pending = ex
            if join and gate is not None:
                gate.wait_delivery(timeout=2)
            if join and not claimed_any and cleanup_done is not None \
                    and threading.current_thread() is not getattr(
                        self, "_cleanup_thread", None):
                # Another thread's cleanup is in flight; do not report
                # teardown complete before it is.
                cleanup_done.wait(timeout=10)
        finally:
            if claimed_any and cleanup_done is not None:
                with lock:
                    if self._cleanup_thread is threading.current_thread():
                        self._cleanup_thread = None
                cleanup_done.set()
        if pending is not None:
            raise pending

    def command(self, command, *args, timeout=TIMEOUT):
        """
        Send a command to MPV. All commands are bound to the class by default,
        except JSON IPC specific commands. This may also be useful to retain
        compatibility with python-mpv, as it does not bind all of the commands. 

        *command* is the command name.

        All further arguments are forwarded to the MPV command. 
        """
        # Validate type/range before the closed check: command(nan)
        # after terminate used to raise BrokenPipeError instead of
        # the ValueError the same call raises on a live connection.
        timeout = _normalize_timeout(timeout)
        if timeout is not None and timeout <= 0:
            raise TimeoutError("No response from MPV.")
        inter = getattr(self, "mpv_inter", None)
        if inter is None:
            # After terminate() (mpv exited) callers expect the same
            # OSError family a dead socket used to raise, not AttributeError
            # on None -- playlist threads catch OSError to exit quietly.
            raise BrokenPipeError("MPV connection is closed")
        return inter.command(command, *args, timeout=timeout)

    def __getattr__(self, name):
        if name in self.__dict__.get("properties", ()):
            return self.command("get_property", name.replace("_", "-"))
        return object.__getattribute__(self, name)

    def __setattr__(self, name, value):
        if name not in {"properties", "command"} and name in self.__dict__.get("properties", ()):
            return self.command("set_property", name.replace("_", "-"), value)
        return object.__setattr__(self, name, value)

    def __hasattr__(self, name):
        if object.__hasattr__(self, name):
            return True
        else:
            try:
                getattr(self, name)
                return True
            except MPVError:
                return False

    def __dir__(self):
        return self._dir

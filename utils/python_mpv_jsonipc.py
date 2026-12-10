import threading
import socket
import json
import os
import time
import subprocess
import random
import queue
import logging

log = logging.getLogger('mpv-jsonipc')

if os.name == "nt":
    import _winapi
    from multiprocessing.connection import PipeConnection

TIMEOUT = 120

# Upper bound for one IPC line without a newline; a peer streaming endless
# non-terminated data must not grow the receive buffer without limit.
_MAX_IPC_LINE = 16 * 1024 * 1024


def _split_ipc_lines(buffer):
    """Split *buffer* into (complete lines, residual, overflow).

    Complete lines are returned even when the chunk ends mid-message, so a
    reply followed by a partial event in the same chunk is not held hostage
    until the rest of the event arrives. ``overflow`` means the residual
    exceeded _MAX_IPC_LINE with no newline: the stream is unusable.
    """
    parts = buffer.split(b'\n')
    residual = parts.pop()
    return parts, residual, len(residual) > _MAX_IPC_LINE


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
    def __init__(self, ipc_socket, callback=None, quit_callback=None):
        """Create the wrapper.

        *ipc_socket* is the pipe name. (Not including \\\\.\\pipe\\)
        *callback(json_data)* is the function for recieving events.
        *quit_callback* is called when the socket connection dies.
        """
        ipc_socket = "\\\\.\\pipe\\" + ipc_socket
        self.callback = callback
        self.quit_callback = quit_callback
        # Set by stop(): an intentional shutdown is not a peer death and
        # must not fire quit_callback.
        self._stop_requested = threading.Event()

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
        self.socket = PipeConnection(pipe_handle)

        if self.callback is None:
            self.callback = lambda data: None

        # Daemon: a pipe whose peer never answers must not keep the whole
        # process (or a failed MPV.__init__) alive forever.
        threading.Thread.__init__(self, daemon=True)

    def stop(self, join=True):
        """Terminate the thread.

        Closing a Windows pipe does not reliably wake a thread blocked in
        ``recv_bytes`` when the peer stays silent, so the join is bounded
        (the thread is a daemon) instead of hanging the caller forever.
        """
        self._stop_requested.set()
        sock, self.socket = self.socket, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass # Ignore socket close failure.
        if join and self.ident is not None and threading.current_thread() is not self:
            self.join(timeout=2)
            if self.is_alive():
                log.warning("Windows pipe thread did not stop within 2s; leaving it as daemon.")

    def send(self, data):
        """Send *data* to the pipe, encoded as JSON."""
        sock = self.socket
        if sock is None:
            raise BrokenPipeError("pipe is closed")
        try:
            sock.send_bytes(json.dumps(data).encode('utf-8') + b'\n')
        except OSError as ex:
            if len(ex.args) == 1 and ex.args[0] == "handle is closed":
                raise BrokenPipeError("handle is closed")
            raise ex

    def run(self):
        """Process pipe events. Do not run this directly. Use *start*."""
        sock = self.socket
        data = b''
        try:
            while True:
                current_data = sock.recv_bytes(2048)
                if current_data == b'':
                    break
                data += current_data
                lines, data, overflow = _split_ipc_lines(data)
                _dispatch_ipc_lines(lines, self.callback)
                if overflow:
                    log.error("Pipe message exceeded %d bytes without a newline; closing.", _MAX_IPC_LINE)
                    break
        except EOFError:
            pass
        except Exception:
            log.error("Pipe connection died.", exc_info=1)
        finally:
            if self.quit_callback and not self._stop_requested.is_set():
                self.quit_callback()

class UnixSocket(threading.Thread):
    """
    Wraps a Unix/Linux socket in a high-level interface. (Internal)
    
    Data is automatically encoded and decoded as JSON. The callback
    function will be called for each inbound message.
    """
    def __init__(self, ipc_socket, callback=None, quit_callback=None):
        """Create the wrapper.

        *ipc_socket* is the path to the socket.
        *callback(json_data)* is the function for recieving events.
        *quit_callback* is called when the socket connection dies.
        """
        self.ipc_socket = ipc_socket
        self.callback = callback
        self.quit_callback = quit_callback
        self._stop_requested = threading.Event()
        self.socket = socket.socket(socket.AF_UNIX)
        try:
            self.socket.connect(self.ipc_socket)
        except Exception:
            self.socket.close()
            raise

        if self.callback is None:
            self.callback = lambda data: None

        # Daemon: a peer that connects but never answers must not keep the
        # whole process (or a failed MPV.__init__) alive forever.
        threading.Thread.__init__(self, daemon=True)

    def stop(self, join=True):
        """Terminate the thread.

        ``SHUT_WR`` alone does not wake a thread blocked in ``recv`` when
        the peer stays silent; shutting down both directions does. The
        join is still bounded as a backstop (the thread is a daemon), so
        cleanup of a half-built MPV can never hang indefinitely.
        """
        self._stop_requested.set()
        sock, self.socket = self.socket, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass # Already disconnected.
            try:
                sock.close()
            except OSError:
                pass # Ignore socket close failure.
        if join and self.ident is not None and threading.current_thread() is not self:
            self.join(timeout=2)
            if self.is_alive():
                log.warning("Unix socket thread did not stop within 2s; leaving it as daemon.")

    def send(self, data):
        """Send *data* to the socket, encoded as JSON."""
        sock = self.socket
        if sock is None:
            raise BrokenPipeError("socket is closed")
        # sendall: a short write would silently truncate the JSON line
        # and glue the remainder onto the next command.
        sock.sendall(json.dumps(data).encode('utf-8') + b'\n')

    def run(self):
        """Process socket events. Do not run this directly. Use *start*."""
        sock = self.socket
        data = b''
        try:
            while True:
                current_data = sock.recv(65536)
                if current_data == b'':
                    break
                data += current_data
                lines, data, overflow = _split_ipc_lines(data)
                _dispatch_ipc_lines(lines, self.callback)
                if overflow:
                    log.error("Socket message exceeded %d bytes without a newline; closing.", _MAX_IPC_LINE)
                    break
        except Exception:
            if not self._stop_requested.is_set():
                log.error("Socket connection died.", exc_info=1)
        finally:
            if self.quit_callback and not self._stop_requested.is_set():
                self.quit_callback()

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
        self.process.terminate()
        if os.name != 'nt':
            try:
                os.remove(self.ipc_socket)
            except OSError:
                pass # Already gone (mpv or a concurrent cleanup removed it).

class MPVInter:
    """
    Low-level interface to MPV. Does NOT manage an mpv process. (Internal)
    """
    def __init__(self, ipc_socket, callback=None, quit_callback=None):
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
        self.socket = Socket(ipc_socket, self.event_callback, self._socket_quit)
        self.socket.start()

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
                if event is not None:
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
        """
        with self.rid_lock:
            command_id = self.command_id
            self.command_id += 1

        event = threading.Event()
        with self.cid_lock:
            if self._closed.is_set():
                raise BrokenPipeError("connection is closed")
            self.cid_wait[command_id] = event

        command_list = [command]
        command_list.extend(args)
        try:
            with self.socket_lock:
                sock = self.socket
                if sock is None:
                    raise BrokenPipeError("connection is closed")
                sock.send({"command":command_list, "request_id": command_id})
        except BaseException:
            # A failed send (mpv already gone) must not leak the waiter.
            with self.cid_lock:
                self.cid_wait.pop(command_id, None)
                self.cid_result.pop(command_id, None)
            raise

        has_event = event.wait(timeout=timeout)
        with self.cid_lock:
            data = self.cid_result.pop(command_id, None)
            self.cid_wait.pop(command_id, None)
            closed = self._closed.is_set()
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
        threading.Thread.__init__(self, daemon=True)
    
    def put_task(self, func, *args):
        """
        Put a new task to the thread.
        
        *func* is the function to call
        
        All further arguments are forwarded to *func*.
        """
        self.queue.put((func, args))

    def stop(self, join=True):
        """Terminate the thread."""
        self.queue.put("quit")
        if join and self.ident is not None and threading.current_thread() is not self:
            # A user callback may block; cleanup must stay bounded.
            self.join(timeout=2)

    def run(self):
        """Process socket events. Do not run this directly. Use *start*."""
        while True:
            event = self.queue.get()
            if event == "quit":
                break
            try:
                event[0](*event[1])
            except Exception:
                log.error("EventHandler caught exception from {0}.".format(event), exc_info=1)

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

            self.mpv_inter = MPVInter(ipc_socket, self._callback, self._quit_callback)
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
                callback = self.property_bindings.get(data.get("id"))
                if callback is not None:
                    handler.put_task(callback, data.get("name"), data.get("data"))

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
                if self._terminated:
                    raise ConnectionError("MPV connection closed during initialization")
                handler.start()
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
        try:
            if self.quit_callback:
                self.quit_callback()
        finally:
            self.terminate(join=False)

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

    def bind_property_observer(self, name, callback):
        """
        Bind a callback to an MPV property change.

        *name* is the property name.
        *callback(name, data)* is the function to call.

        Returns a unique observer ID needed to destroy the observer.
        """
        self.observer_lock.acquire()
        observer_id = self.observer_id
        self.observer_id += 1
        self.observer_lock.release()

        self.property_bindings[observer_id] = callback
        self.command("observe_property", observer_id, name)
        return observer_id

    def unbind_property_observer(self, observer_id):
        """
        Remove callback to an MPV property change.

        *observer_id* is the id returned by bind_property_observer.
        """
        try:
            self.command("unobserve_property", observer_id)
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
        never changes must not block the caller forever.
        """
        event = threading.Event()
        first_event = True
        def handler(*_):
            nonlocal first_event
            if first_event == True:
                first_event = False
            else:
                event.set()
        observer_id = self.bind_property_observer(name, handler)
        try:
            deadline = None if timeout is None else time.monotonic() + timeout
            while not event.is_set():
                inter = getattr(self, "mpv_inter", None)
                if inter is None or inter._closed.is_set():
                    raise BrokenPipeError("MPV connection closed while waiting for property")
                wait = 0.05
                if deadline is not None:
                    wait = min(wait, deadline - time.monotonic())
                    if wait <= 0:
                        raise TimeoutError(
                            "property {0!r} did not change within {1}s".format(name, timeout))
                event.wait(wait)
        finally:
            try:
                self.unbind_property_observer(observer_id)
            except (OSError, MPVError):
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
        """
        lock = getattr(self, "_state_lock", None)
        if lock is None:  # __init__ did not get far enough to create it
            return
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
        # Each cleanup step is isolated: one failing (e.g. process.stop
        # racing socket-file removal) must not skip the rest, whose
        # references are already claimed above and could never be retried.
        for label, cleanup in (("process", process), ("connection", inter),
                               ("event handler", handler)):
            if cleanup is None:
                continue
            try:
                if cleanup is process:
                    cleanup.stop()
                else:
                    cleanup.stop(join)
            except Exception:
                log.error("MPV terminate: %s cleanup failed.", label, exc_info=1)

    def command(self, command, *args, timeout=TIMEOUT):
        """
        Send a command to MPV. All commands are bound to the class by default,
        except JSON IPC specific commands. This may also be useful to retain
        compatibility with python-mpv, as it does not bind all of the commands. 

        *command* is the command name.

        All further arguments are forwarded to the MPV command. 
        """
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

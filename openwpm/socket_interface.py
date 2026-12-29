import asyncio
import errno
import json
import socket
import struct
import threading
import time
import traceback
from queue import Queue
from typing import Any, Tuple

import dill

END = object()


class ServerSocket:
    """
    A server socket to receive and process string messages
    from client sockets to a central queue
    """

    def __init__(self, name=None, verbose=False):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("localhost", 0))
        # A client that finds the queue full is accepted later than its turn, which
        # drain() cannot see. The kernel caps this at net.core.somaxconn.
        self.sock.listen(1024)
        self.verbose = verbose
        self.name = name
        self.queue = Queue()
        self._conn_threads = []
        self._last_client = None
        self._accepted_all = False
        if self.verbose:
            print("Server bound to: " + str(self.sock.getsockname()))

    def get_address(self):
        return self.sock.getsockname()

    def messages(self):
        """Yields the messages of all clients, until drain() has finished"""
        while (msg := self.queue.get()) is not END:
            yield msg

    def start_accepting(self):
        """Start the listener thread"""
        thread = threading.Thread(target=self._accept, args=())
        thread.daemon = True  # stops from blocking shutdown
        if self.name is not None:
            thread.name = thread.name + "-" + self.name
        self._accept_thread = thread
        thread.start()

    def _accept(self):
        """Listen for connections and pass handling to a new thread"""
        while True:
            try:
                client, address = self.sock.accept()
                if address == self._last_client:
                    self._accepted_all = True
                    return
                thread = threading.Thread(
                    target=self._handle_conn, args=(client, address)
                )
                thread.daemon = True
                thread.start()
                self._conn_threads = [t for t in self._conn_threads if t.is_alive()]
                self._conn_threads.append(thread)
            except OSError as e:
                # Only treat genuine teardown of the listening socket as a
                # normal shutdown. Closing the socket while we are blocked in
                # accept() surfaces as ConnectionAbortedError (#278) or as
                # OSError: [Errno 9] Bad file descriptor; both mean the server
                # is shutting down, so exit the accept loop quietly instead of
                # letting the daemon thread die with an unhandled exception.
                #
                # Any other OSError (e.g. EMFILE/ENFILE — out of file
                # descriptors, ENOBUFS — out of buffer space) is a transient
                # accept() failure, NOT a shutdown: swallowing it here would
                # silently kill the accept loop and drop every subsequent
                # connection. Re-raise so it is surfaced rather than masked.
                if isinstance(e, ConnectionAbortedError) or e.errno == errno.EBADF:
                    if self.verbose:
                        print(
                            "A connection establish request was performed on a "
                            "closed socket"
                        )
                    return
                raise

    def _handle_conn(self, client, address):
        """
        Receive messages and pass to queue. Messages are prefixed with
        a 4-byte integer to specify the message length and 1-byte character
        to indicate the type of serialization applied to the message.

        Supported serialization formats:
            'n' : no serialization
            'u' : Unicode string in UTF-8
            'd' : dill pickle
            'j' : json
        """
        if self.verbose:
            print("Thread: %s connected to: %s" % (threading.current_thread(), address))
        try:
            while True:
                msg = self.receive_msg(client, 5)
                msglen, serialization = struct.unpack(">Lc", msg)
                if self.verbose:
                    print(
                        "Received message, length %d, serialization %r"
                        % (msglen, serialization)
                    )
                msg = self.receive_msg(client, msglen)
                try:
                    msg = _parse(serialization, msg)
                except Exception:  # noqa: BLE001 - unpickling runs arbitrary code
                    print(
                        "Error de-serializing message: %s \n %s"
                        % (msg, traceback.format_exc())
                    )
                    continue
                self._put_into_queue(msg)
        except RuntimeError:
            if self.verbose:
                print("Client socket: " + str(address) + " closed")

    def _put_into_queue(self, msg):
        """Put the parsed message into a queue from where it can be read by consumers"""
        self.queue.put(msg)

    def receive_msg(self, client, msglen):
        msg = b""
        while len(msg) < msglen:
            chunk = client.recv(msglen - len(msg))
            if not chunk:
                raise RuntimeError("socket connection broken")
            msg = msg + chunk
        return msg

    def drain(self, timeout: float) -> bool:
        """Stop accepting clients and wait for the connected ones to disconnect.

        Returns whether all were accepted and did so within the timeout. If so,
        messages() ends after the last message that was sent, unless more clients
        than listen() allows were waiting to be accepted.
        """
        deadline = time.monotonic() + timeout
        try:
            # Clients are accepted in order, so this one comes after all that
            # are waiting. Closing the socket right away would drop those.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as last:
                last.bind(("localhost", 0))
                self._last_client = last.getsockname()
                last.settimeout(timeout)
                last.connect(self.sock.getsockname())
                self._accept_thread.join(max(0, deadline - time.monotonic()))
        except OSError:  # Already closed, or the accept thread has died
            pass
        self.close()
        # Read first: only if it is set, no more threads are added
        accepted_all = self._accepted_all
        threads = self._conn_threads
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        self.queue.put(END)
        return accepted_all and not any(thread.is_alive() for thread in threads)

    def close(self):
        self.sock.close()


class ClientSocket:
    """A client socket for sending messages"""

    def __init__(self, serialization="json", verbose=False):
        """`serialization` specifies the type of serialization to use for
        non-string messages. Supported formats:
            * 'json' uses the json module. Cross-language support. (default)
            * 'dill' uses the dill pickle module. Python only.
        """
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if serialization != "json" and serialization != "dill":
            raise ValueError("Unsupported serialization type: %s" % serialization)
        self.serialization = serialization
        self.verbose = verbose
        self._received = b""  # The start of a message that receive() gave up on

    def connect(self, host, port):
        if self.verbose:
            print("Connecting to: %s:%i" % (host, port))
        self.sock.connect((host, port))

    def send(self, msg):
        """
        Sends an arbitrary python object to the connected socket. Serializes
        using dill if not string, and prepends msg len (4-bytes) and
        serialization type (1-byte).
        """
        if isinstance(msg, bytes):
            serialization = b"n"
        elif isinstance(msg, str):
            serialization = b"u"
            msg = msg.encode("utf-8")
        elif self.serialization == "dill":
            msg = dill.dumps(msg, dill.HIGHEST_PROTOCOL)
            serialization = b"d"
        elif self.serialization == "json":
            msg = json.dumps(msg).encode("utf-8")
            serialization = b"j"
        else:
            raise ValueError(
                "Unsupported serialization type set: %s" % self.serialization
            )
        if self.verbose:
            print("Sending message with serialization %s" % serialization)

        # The length field is a big-endian u32. struct.pack already raises on
        # overflow (no silent truncation), but guard explicitly so an oversized
        # record produces a clear, actionable error rather than a raw
        # struct.error -- and never a desynced stream.
        if len(msg) > 0xFFFFFFFF:
            raise RuntimeError(
                "Message of %d bytes exceeds the u32 length field "
                "(max %d); refusing to send to avoid framing desync."
                % (len(msg), 0xFFFFFFFF)
            )

        # prepend with message length
        msg = struct.pack(">Lc", len(msg), serialization) + msg
        totalsent = 0
        while totalsent < len(msg):
            sent = self.sock.send(msg[totalsent:])
            if sent == 0:
                raise RuntimeError("socket connection broken")
            totalsent = totalsent + sent

    def receive(self, timeout: float) -> Any:
        """Returns the next message from the server

        After a TimeoutError, the next call reads on where this one stopped.
        """
        self.sock.settimeout(max(0.001, timeout))
        try:
            self._receive_up_to(5)
            length, serialization = struct.unpack(">Lc", self._received[:5])
            self._receive_up_to(5 + length)
        finally:
            self.sock.settimeout(None)
        message, self._received = self._received[5:], b""
        return _parse(serialization, message)

    def _receive_up_to(self, length: int) -> None:
        while len(self._received) < length:
            chunk = self.sock.recv(length - len(self._received))
            if not chunk:
                raise ConnectionError("The server closed the connection")
            self._received += chunk

    def close_after_answers(self, timeout: float) -> None:
        """Closing with a message unread would discard what the server has not read.
        So if it has not closed after timeout seconds, the socket stays open"""
        deadline = time.monotonic() + timeout
        try:
            self.sock.shutdown(socket.SHUT_WR)
            while True:
                self.sock.settimeout(max(0.001, deadline - time.monotonic()))
                if not self.sock.recv(4096):
                    break
                if time.monotonic() >= deadline:
                    return
        except TimeoutError:
            return
        except OSError:
            pass
        self.close()

    def close(self):
        self.sock.close()


async def get_message_from_reader(reader: asyncio.StreamReader) -> Any:
    """Reads a message from the StreamReader
    To safely use this method, you should guard against the exception
    like this:

    .. code-block:: Python

        try:
            record: Tuple[str, Any] = await get_message_from_reader(reader)
        except IncompleteReadError as e:
            print("The underlying socket closed", repr(e))

    :raises:
      IncompleteReadError: If the underlying socket is closed
    """
    return await read_body(reader, await read_header(reader))


async def read_header(reader: asyncio.StreamReader) -> Tuple[int, bytes]:
    msglen, serialization = struct.unpack(">Lc", await reader.readexactly(5))
    return msglen, serialization


async def read_body(reader: asyncio.StreamReader, header: Tuple[int, bytes]) -> Any:
    msglen, serialization = header
    return _parse(serialization, await reader.readexactly(msglen))


def _parse(serialization: bytes, msg: bytes) -> Any:
    # SECURITY NOTE (single-tenant known issue; tracked in
    # https://github.com/openwpm/OpenWPM/issues/1179):
    # The instrumentation sockets are loopback-only, bound to a random
    # ephemeral port, and NOT reachable from web content or off-host -- but they
    # are UNAUTHENTICATED. Any local process running as the same (or a more
    # privileged) user can connect during the window the port is open and inject
    # or forge framed records. In particular, a forged "d" (dill) frame is
    # deserialized via dill.loads below, which is full pickle and therefore an
    # arbitrary-code-execution primitive in the StorageController process.
    # This is acceptable for single-tenant deployments (the typical OpenWPM
    # measurement host) but a real risk on shared / multi-tenant hosts. The wire
    # protocol is intentionally left unchanged here; see the tracked issue for
    # the auth-token / drop-dill-on-the-wire hardening follow-up.
    if serialization == b"n":
        return msg
    if serialization == b"d":  # dill serialization
        return dill.loads(msg)
    if serialization == b"j":  # json serialization
        return json.loads(msg.decode("utf-8"))
    if serialization == b"u":  # utf-8 serialization
        return msg.decode("utf-8")
    raise ValueError("Unknown Encoding")


def main():
    import sys

    # Just for testing
    if sys.argv[1] == "s":
        ssock = ServerSocket(verbose=True)
        ssock.start_accepting()
        input("Press enter to exit...")
        ssock.close()
    elif sys.argv[1] == "c":
        host = input("Enter the host name:\n")
        port = input("Enter the port:\n")
        serialization = input("Enter the serialization type (default: 'json'):\n")
        if serialization == "":
            serialization = "json"
        sock = ClientSocket(serialization=serialization)
        sock.connect(host, int(port))
        msg = None

        # some predefined messages
        tuple_msg = ("hello", "world")
        list_msg = ["hello", "world"]
        dict_msg = {"hello": "world"}

        def function_msg(x):
            return x

        # read user input
        while msg != "quit":
            msg = input("Enter a message to send:\n")
            if msg == "tuple":
                sock.send(tuple_msg)
            elif msg == "list":
                sock.send(list_msg)
            elif msg == "dict":
                sock.send(dict_msg)
            elif msg == "function":
                sock.send(function_msg)
            else:
                sock.send(msg)
        sock.close()


if __name__ == "__main__":
    main()

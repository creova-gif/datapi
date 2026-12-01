"""Minimal MySQL/MariaDB wire-protocol (v10) client — stdlib only.

Supports the handshake/login exchange and the COM_QUERY simple query
protocol: column count, column definitions, EOF-terminated resultsets,
OK/Error packets, and text-format values. Authentication covers
mysql_native_password, sha256_password fast path, and the
caching_sha2_password fast-auth path (full auth requires TLS or RSA and
is rejected). Unix-socket connections are supported via the `socket`
query parameter or a host that is a socket file path.
"""

import hashlib
import socket
import struct
from typing import List, Optional, Tuple


class MySQLError(ValueError):
    def __init__(self, message: str, errno: int = 0, sqlstate: str = ""):
        super().__init__(message)
        self.errno = errno
        self.sqlstate = sqlstate


CLIENT_LONG_PASSWORD = 0x00000001
CLIENT_LONG_FLAG = 0x00000004
CLIENT_CONNECT_WITH_DB = 0x00000008
CLIENT_PROTOCOL_41 = 0x00000200
CLIENT_TRANSACTIONS = 0x00002000
CLIENT_SECURE_CONNECTION = 0x00008000
CLIENT_MULTI_RESULTS = 0x00020000
CLIENT_PLUGIN_AUTH = 0x00080000
CLIENT_DEPRECATE_EOF = 0x01000000

_SEQ_HANDSHAKE = 0


def _readn(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("MySQL server closed the connection")
        buf += chunk
    return buf


def _recv_packet(sock: socket.socket) -> Tuple[int, bytes]:
    header = _readn(sock, 4)
    length = header[0] | (header[1] << 8) | (header[2] << 16)
    seq = header[3]
    return seq, _readn(sock, length)


def _send_packet(sock: socket.socket, seq: int, payload: bytes) -> None:
    sock.sendall(
        struct.pack("<I", len(payload))[:3] + bytes([seq & 0xFF]) + payload
    )


def _lenenc_int(data: bytes, pos: int) -> Tuple[int, int]:
    b = data[pos]
    if b < 0xFB:
        return b, pos + 1
    if b == 0xFC:
        return struct.unpack("<H", data[pos + 1 : pos + 3])[0], pos + 3
    if b == 0xFD:
        return (
            data[pos + 1] | (data[pos + 2] << 8) | (data[pos + 3] << 16),
            pos + 4,
        )
    if b == 0xFE:
        return struct.unpack("<Q", data[pos + 1 : pos + 9])[0], pos + 9
    raise ValueError("unexpected length-encoded integer marker")


def _lenenc_str(data: bytes, pos: int) -> Tuple[bytes, int]:
    if data[pos] == 0xFB:
        return b"", pos + 1
    length, pos = _lenenc_int(data, pos)
    return data[pos : pos + length], pos + length


def _cstr(data: bytes) -> str:
    return data.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def _parse_error(payload: bytes) -> MySQLError:
    if len(payload) < 3:
        return MySQLError("unknown MySQL error")
    errno = struct.unpack("<H", payload[1:3])[0]
    sqlstate = ""
    msg = payload[3:]
    if payload[0] == 0xFF and len(payload) > 9 and payload[3:4] == b"#":
        sqlstate = payload[4:9].decode("ascii", errors="replace")
        msg = payload[9:]
    return MySQLError(msg.decode("utf-8", errors="replace"), errno, sqlstate)


def _sha1(data: bytes) -> bytes:
    return hashlib.sha1(data).digest()


def _scramble_native(password: str, salt: bytes) -> bytes:
    """mysql_native_password: SHA1(pw) XOR SHA1(salt + SHA1(SHA1(pw)))."""
    if not password:
        return b""
    stage1 = _sha1(password.encode("utf-8"))
    stage2 = _sha1(stage1)
    stage3 = _sha1(salt + stage2)
    return bytes(a ^ b for a, b in zip(stage1, stage3))


def _scramble_sha256(password: str, salt: bytes) -> bytes:
    """sha256_password / caching_sha2_password fast path."""
    if not password:
        return b""
    digest1 = hashlib.sha256(password.encode("utf-8")).digest()
    digest2 = hashlib.sha256(digest1).digest()
    digest3 = hashlib.sha256(digest2 + salt).digest()
    return bytes(a ^ b for a, b in zip(digest1, digest3))


def _scramble_caching_sha2(password: str, salt: bytes) -> bytes:
    """caching_sha2_password: XOR(SHA256(pw), SHA256(SHA256(SHA256(pw)) + salt))."""
    if not password:
        return b""
    digest1 = hashlib.sha256(password.encode("utf-8")).digest()
    digest2 = hashlib.sha256(digest1).digest()
    digest3 = hashlib.sha256(digest2).digest()
    inner = hashlib.sha256(digest3 + salt).digest()
    return bytes(a ^ b for a, b in zip(digest1, inner))


class MySQLConnection:
    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str = "",
        database: str = "",
        socket_path: str = "",
        connect_timeout: int = 10,
    ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database
        self.socket_path = socket_path
        self.connect_timeout = connect_timeout
        self.sock: Optional[socket.socket] = None
        self._last_seq = 0

    def connect(self) -> None:
        if self.socket_path:
            raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw.settimeout(self.connect_timeout)
            raw.connect(self.socket_path)
        elif self.host.startswith("/"):
            raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw.settimeout(self.connect_timeout)
            raw.connect(self.host)
        else:
            raw = socket.create_connection(
                (self.host, self.port), timeout=self.connect_timeout
            )
        self.sock = raw
        self.sock.settimeout(self.connect_timeout)
        self._handshake()
        self._authenticate()

    def _handshake(self) -> None:
        assert self.sock is not None
        seq, payload = _recv_packet(self.sock)
        if seq != 0 or not payload or payload[0] != 0x0A:
            raise MySQLError("unexpected handshake packet from server")

        pos = 1
        end = payload.index(b"\x00", pos)
        # server version string — informational only
        pos = end + 1 + 4  # version + connection id
        auth1 = payload[pos : pos + 8]
        pos += 8 + 1  # auth-plugin-data-part-1 + filler

        cap_lower = struct.unpack("<H", payload[pos : pos + 2])[0]
        pos += 2
        charset = payload[pos]
        pos += 1 + 2  # charset + status flags
        cap_upper = struct.unpack("<H", payload[pos : pos + 2])[0]
        pos += 2
        auth_len = payload[pos]
        pos += 1 + 10  # auth len + reserved

        scramble_len = max(13, auth_len - 8) if auth_len else 13
        auth2 = payload[pos : pos + scramble_len]
        salt = (auth1 + auth2).replace(b"\x00", b"")[:20]
        pos += scramble_len
        plugin = _cstr(payload[pos:]) if pos < len(payload) else ""

        self._server_caps = cap_lower | (cap_upper << 16)
        self._charset = charset or 33
        self._salt = salt
        self._plugin = plugin or "mysql_native_password"

    def _auth_response(self, plugin: str, salt: bytes) -> bytes:
        if plugin == "mysql_native_password":
            return _scramble_native(self.password, salt)
        if plugin == "sha256_password":
            return _scramble_sha256(self.password, salt)
        if plugin == "caching_sha2_password":
            return _scramble_caching_sha2(self.password, salt)
        raise MySQLError(f"unsupported authentication plugin '{plugin}'")

    def _send_login(self, plugin: str, salt: bytes) -> None:
        assert self.sock is not None
        caps = (
            CLIENT_LONG_PASSWORD
            | CLIENT_LONG_FLAG
            | CLIENT_PROTOCOL_41
            | CLIENT_TRANSACTIONS
            | CLIENT_SECURE_CONNECTION
            | CLIENT_MULTI_RESULTS
            | CLIENT_PLUGIN_AUTH
        )
        if self.database:
            caps |= CLIENT_CONNECT_WITH_DB
        caps &= self._server_caps

        payload = struct.pack("<IIB", caps, 16 * 1024 * 1024, self._charset)
        payload += b"\x00" * 23
        payload += self.user.encode("utf-8") + b"\x00"
        auth = self._auth_response(plugin, salt)
        if caps & CLIENT_SECURE_CONNECTION:
            payload += bytes([len(auth)]) + auth
        elif caps & CLIENT_PLUGIN_AUTH:
            payload += struct.pack("<I", len(auth)) + auth
        else:
            payload += auth + b"\x00"
        if caps & CLIENT_CONNECT_WITH_DB:
            payload += self.database.encode("utf-8") + b"\x00"
        if caps & CLIENT_PLUGIN_AUTH:
            payload += plugin.encode("utf-8") + b"\x00"
        _send_packet(self.sock, 1, payload)

    def _read_auth_result(self) -> None:
        """Reads packets until OK; handles AuthSwitchRequest/AuthMoreData."""
        assert self.sock is not None
        plugin = self._plugin
        salt = self._salt
        while True:
            seq, payload = _recv_packet(self.sock)
            head = payload[0] if payload else 0
            if head == 0x00:  # OK
                return
            if head == 0xFF:
                raise _parse_error(payload)
            if head == 0xFE and len(payload) > 1:
                # AuthSwitchRequest: plugin name + plugin data
                plugin = _cstr(payload[1:])
                salt = payload[payload.index(b"\x00", 1) + 1 :]
                salt = salt.replace(b"\x00", b"")[:20] or salt
                self._send_login(plugin, salt)
                continue
            if head == 0x01 and len(payload) > 1:
                # AuthMoreData (caching_sha2_password etc.)
                marker = payload[1]
                if marker == 0x03:
                    # fast auth success — OK follows
                    continue
                if marker == 0x04:
                    raise MySQLError(
                        "server requires full authentication "
                        "(caching_sha2_password without cached credentials); "
                        "connect over TLS or use mysql_native_password"
                    )
                raise MySQLError(f"unsupported auth-more-data marker {marker}")
            raise MySQLError(f"unexpected auth packet 0x{head:02x}")

    def _authenticate(self) -> None:
        self._send_login(self._plugin, self._salt)
        self._read_auth_result()

    def query(self, sql: str) -> Tuple[List[str], List[List[Optional[str]]]]:
        """COM_QUERY. Returns (column_names, rows of text/None)."""
        assert self.sock is not None
        _send_packet(self.sock, 0, b"\x03" + sql.encode("utf-8"))

        seq, payload = _recv_packet(self.sock)
        head = payload[0] if payload else 0
        if head == 0x00:
            return [], []
        if head == 0xFF:
            raise _parse_error(payload)

        ncols, _ = _lenenc_int(payload, 0)
        columns: List[str] = []
        for _ in range(ncols):
            _seq, cdef = _recv_packet(self.sock)
            pos = 0
            name = b""
            for i in range(6):  # catalog, schema, table, org_table, name, org_name
                v, pos = _lenenc_str(cdef, pos)
                if i == 4:
                    name = v
            columns.append(name.decode("utf-8", errors="replace"))

        # EOF before rows (CLIENT_DEPRECATE_EOF not negotiated)
        _seq, payload = _recv_packet(self.sock)
        if payload and payload[0] == 0xFE and len(payload) < 9:
            pass  # EOF
        else:
            raise MySQLError("expected EOF after column definitions")

        rows: List[List[Optional[str]]] = []
        while True:
            _seq, payload = _recv_packet(self.sock)
            if not payload:
                continue
            head = payload[0]
            if head == 0xFE and len(payload) < 9:
                break  # EOF
            if head == 0xFF:
                raise _parse_error(payload)
            pos = 0
            row: List[Optional[str]] = []
            for _ in range(ncols):
                if payload[pos] == 0xFB:
                    row.append(None)
                    pos += 1
                else:
                    val, pos = _lenenc_str(payload, pos)
                    row.append(val.decode("utf-8", errors="replace"))
            rows.append(row)
        return columns, rows

    def close(self) -> None:
        if self.sock is not None:
            try:
                _send_packet(self.sock, 0, b"\x01")  # COM_QUIT
            except OSError:
                pass
            self.sock.close()
            self.sock = None

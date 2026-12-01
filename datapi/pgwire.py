"""Minimal PostgreSQL wire-protocol (v3) client — stdlib only.

Supports the simple query protocol and the authentication methods a
default install negotiates: trust (no password), cleartext, MD5, and
SCRAM-SHA-256. SSL is attempted first ('prefer') and falls back to plain
when the server refuses. Unix-socket hosts (host starting with '/') are
supported by connecting to `<host>/.s.PGSQL.<port>`.
"""

import getpass
import hashlib
import hmac
import json
import os
import socket
import ssl
import struct
from datetime import date, datetime
from typing import Any, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse


class PGError(ValueError):
    def __init__(self, message: str, severity: str = "", code: str = ""):
        super().__init__(message)
        self.severity = severity
        self.code = code


def _readn(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("PostgreSQL server closed the connection")
        buf += chunk
    return buf


def _send_frame(sock: socket.socket, msg_type: Optional[bytes], payload: bytes) -> None:
    length = struct.pack("!i", 4 + len(payload))
    if msg_type is None:
        sock.sendall(length + payload)
    else:
        sock.sendall(msg_type + length + payload)


def _recv_message(sock: socket.socket) -> Tuple[bytes, bytes]:
    msg_type = _readn(sock, 1)
    length = struct.unpack("!i", _readn(sock, 4))[0]
    return msg_type, _readn(sock, length - 4)


def _cstr(data: bytes) -> str:
    return data.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def _parse_error(payload: bytes) -> PGError:
    fields = {}
    pos = 0
    while pos < len(payload) and payload[pos] != 0:
        code = chr(payload[pos])
        end = payload.index(b"\x00", pos + 1)
        fields[code] = payload[pos + 1 : end].decode("utf-8", errors="replace")
        pos = end + 1
    return PGError(
        fields.get("M", "unknown PostgreSQL error"),
        severity=fields.get("S", ""),
        code=fields.get("C", ""),
    )


def _xor_bytes(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


def _b64e(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")


def _b64d(text: str) -> bytes:
    import base64

    return base64.b64decode(text)


def _scram_client_final(
    password: str, client_first_bare: str, server_first: str, gs2_header: str
) -> Tuple[str, str]:
    """Returns (client_final_message, expected_server_signature_b64)."""
    parts = dict(p.split("=", 1) for p in server_first.split(","))
    nonce = parts["r"]
    salt = _b64d(parts["s"])
    iterations = int(parts["i"])

    client_final_without_proof = f"c={_b64e(gs2_header.encode())},r={nonce}"
    auth_message = f"{client_first_bare},{server_first},{client_final_without_proof}"

    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    client_sig = hmac.new(stored_key, auth_message.encode(), hashlib.sha256).digest()
    proof = _xor_bytes(client_key, client_sig)

    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    server_sig = hmac.new(server_key, auth_message.encode(), hashlib.sha256).digest()

    client_final = f"{client_final_without_proof},p={_b64e(proof)}"
    return client_final, _b64e(server_sig)


def _parse_server_final(payload: bytes) -> Optional[str]:
    text = payload.decode("utf-8", errors="replace")
    for part in text.split(","):
        if part.startswith("v="):
            return part[2:]
    return None


class PGConnection:
    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str = "",
        database: str = "",
        sslmode: str = "prefer",
        connect_timeout: int = 10,
    ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database
        self.sslmode = sslmode
        self.connect_timeout = connect_timeout
        self.sock: Optional[socket.socket] = None

    def connect(self) -> None:
        if self.host.startswith("/"):
            sock_path = os.path.join(self.host, f".s.PGSQL.{self.port}")
            raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw.settimeout(self.connect_timeout)
            raw.connect(sock_path)
        else:
            raw = socket.create_connection(
                (self.host, self.port), timeout=self.connect_timeout
            )

        use_ssl = self._negotiate_ssl(raw)
        if use_ssl:
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=self.host)
        self.sock = raw
        self.sock.settimeout(self.connect_timeout)
        self._startup()

    def _negotiate_ssl(self, raw: socket.socket) -> bool:
        if self.sslmode == "disable":
            return False
        # 'prefer'/'require'/'allow' try TLS first, then fall back unless require.
        try:
            _send_frame(raw, None, struct.pack("!i", 80877103))
            resp = _readn(raw, 1)
            if resp == b"S":
                return True
            if self.sslmode == "require":
                raise PGError("server refused SSL but sslmode=require")
        except (ConnectionError, OSError):
            if self.sslmode == "require":
                raise
        return False

    def _startup(self) -> None:
        params = b"user\x00" + self.user.encode() + b"\x00"
        if self.database:
            params += b"database\x00" + self.database.encode() + b"\x00"
        params += b"client_encoding\x00UTF8\x00\x00"
        payload = struct.pack("!i", 196608) + params
        _send_frame(self.sock, None, payload)

        mechanisms = None
        client_first_bare = ""
        client_nonce = ""
        expected_server_sig: Optional[str] = None

        while True:
            msg_type, payload = _recv_message(self.sock)
            if msg_type == b"E":
                raise _parse_error(payload)
            if msg_type == b"R":
                code = struct.unpack("!i", payload[:4])[0]
                if code == 0:  # AuthenticationOk
                    continue
                if code == 3:  # cleartext
                    _send_frame(self.sock, b"p", self.password.encode() + b"\x00")
                    continue
                if code == 5:  # MD5
                    salt = payload[4:8]
                    inner = hashlib.md5(
                        (self.password + self.user).encode()
                    ).hexdigest()
                    outer = hashlib.md5(inner.encode() + salt).hexdigest()
                    _send_frame(self.sock, b"p", b"md5" + outer.encode() + b"\x00")
                    continue
                if code == 10:  # SASL mechanism list
                    mechanisms = payload.split(b"\x00")
                    if b"SCRAM-SHA-256" not in mechanisms:
                        raise PGError(
                            "server requires SASL but SCRAM-SHA-256 is not offered"
                        )
                    client_nonce = os.urandom(18).hex()
                    gs2 = "n,,"
                    client_first_bare = f"n=,r={client_nonce}"
                    client_first = gs2 + client_first_bare
                    initial = b"SCRAM-SHA-256\x00" + struct.pack("!i", len(client_first)) + client_first.encode()
                    _send_frame(self.sock, b"p", initial)
                    continue
                if code == 11:  # SASLContinue (server-first)
                    server_first = payload.decode("utf-8", errors="replace")
                    client_final, expected_server_sig = _scram_client_final(
                        self.password, client_first_bare, server_first, "n,,"
                    )
                    _send_frame(self.sock, b"p", client_final.encode() + b"\x00")
                    continue
                if code == 12:  # SASLFinal (server-final)
                    if expected_server_sig is not None:
                        got = _parse_server_final(payload)
                        if got != expected_server_sig:
                            raise PGError("SCRAM server signature verification failed")
                    continue
                raise PGError(f"unsupported authentication method (code {code})")
            if msg_type in (b"S", b"K", b"N"):
                continue
            if msg_type == b"Z":
                return
            # Ignore anything else during startup.

    def query(self, sql: str) -> Tuple[List[str], List[List[Optional[str]]]]:
        """Simple query protocol. Returns (column_names, rows of text/None)."""
        assert self.sock is not None
        _send_frame(self.sock, b"Q", sql.encode("utf-8") + b"\x00")
        columns: List[str] = []
        rows: List[List[Optional[str]]] = []
        while True:
            msg_type, payload = _recv_message(self.sock)
            if msg_type == b"T":  # RowDescription
                nfields = struct.unpack("!h", payload[:2])[0]
                pos = 2
                for _ in range(nfields):
                    end = payload.index(b"\x00", pos)
                    columns.append(payload[pos:end].decode("utf-8", errors="replace"))
                    pos = end + 1 + 18  # skip fixed field metadata
            elif msg_type == b"D":  # DataRow
                ncols = struct.unpack("!h", payload[:2])[0]
                pos = 2
                row: List[Optional[str]] = []
                for _ in range(ncols):
                    length = struct.unpack("!i", payload[pos : pos + 4])[0]
                    pos += 4
                    if length == -1:
                        row.append(None)
                    else:
                        row.append(
                            payload[pos : pos + length].decode("utf-8", errors="replace")
                        )
                        pos += length
                rows.append(row)
            elif msg_type == b"C":  # CommandComplete
                continue
            elif msg_type == b"E":
                raise _parse_error(payload)
            elif msg_type == b"N" or msg_type in (b"S", b"K"):
                continue
            elif msg_type == b"Z":
                return columns, rows
            # Ignore other message types.

    @classmethod
    def from_uri(cls, uri: str, connect_timeout: int = 10) -> "PGConnection":
        """Builds a connection from a postgresql:// URI.

        Supports user/password/host/port/database path components, a
        percent-encoded Unix socket directory as host, and the query
        parameters `host`, `port`, `user`, `password`, `dbname`, `sslmode`.
        """
        u = urlparse(uri)
        if u.scheme.lower() not in ("postgresql", "postgres"):
            raise PGError(f"Not a PostgreSQL URI: {uri}")
        query = parse_qs(u.query)
        host = unquote(u.hostname or "") or query.get("host", [""])[0]
        try:
            port = u.port or int(query.get("port", ["5432"])[0])
        except ValueError:
            raise PGError(f"Invalid port in PostgreSQL URI: {uri}") from None
        user = unquote(u.username or "") or query.get("user", [""])[0] or getpass.getuser()
        password = unquote(u.password or "") or query.get("password", [""])[0]
        database = u.path.lstrip("/") or query.get("dbname", [""])[0]
        sslmode = query.get("sslmode", ["prefer"])[0]
        if sslmode not in ("prefer", "require", "disable"):
            sslmode = "prefer"
        return cls(
            host=host,
            port=port,
            user=user,
            password=password,
            database=database,
            sslmode=sslmode,
            connect_timeout=connect_timeout,
        )

    def _encode_param(self, value: Any) -> Optional[bytes]:
        if value is None:
            return None
        if isinstance(value, bool):
            return b"true" if value else b"false"
        if isinstance(value, (dict, list)):
            return json.dumps(value, default=str).encode("utf-8")
        if isinstance(value, (datetime, date)):
            return value.isoformat().encode("utf-8")
        if isinstance(value, (int, float)):
            return str(value).encode("utf-8")
        return str(value).encode("utf-8")

    def execute(
        self, sql: str, params: Optional[List[Any]] = None
    ) -> Tuple[List[str], List[List[Optional[str]]], str]:
        """Extended query protocol with bind parameters (text format).

        Returns (column_names, rows of text/None, command tag). The tag is
        the full CommandComplete payload, e.g. "SELECT 3", "INSERT 0 1",
        "DELETE 2" — the trailing integer is the affected row count.
        """
        assert self.sock is not None
        params = list(params or [])

        # Parse: unnamed statement, server infers parameter types.
        payload = b"\x00" + sql.encode("utf-8") + b"\x00" + struct.pack("!h", 0)
        _send_frame(self.sock, b"P", payload)

        # Bind: unnamed portal, all parameters and results in text format.
        encoded = [self._encode_param(p) for p in params]
        bind = b"\x00\x00" + struct.pack("!h", 0) + struct.pack("!h", len(encoded))
        for value in encoded:
            if value is None:
                bind += struct.pack("!i", -1)
            else:
                bind += struct.pack("!i", len(value)) + value
        bind += struct.pack("!h", 0)
        _send_frame(self.sock, b"B", bind)

        # Describe the statement so SELECTs return a RowDescription.
        _send_frame(self.sock, b"D", b"S\x00")

        # Execute unnamed portal, then Sync to flush and get ReadyForQuery.
        _send_frame(self.sock, b"E", b"\x00" + struct.pack("!i", 0))
        _send_frame(self.sock, b"S", b"")

        columns: List[str] = []
        rows: List[List[Optional[str]]] = []
        tag = ""
        while True:
            msg_type, payload = _recv_message(self.sock)
            if msg_type in (b"1", b"2", b"3", b"s", b"t", b"n"):
                continue
            if msg_type == b"T":
                nfields = struct.unpack("!h", payload[:2])[0]
                pos = 2
                for _ in range(nfields):
                    end = payload.index(b"\x00", pos)
                    columns.append(payload[pos:end].decode("utf-8", errors="replace"))
                    pos = end + 1 + 18
            elif msg_type == b"D":
                ncols = struct.unpack("!h", payload[:2])[0]
                pos = 2
                row: List[Optional[str]] = []
                for _ in range(ncols):
                    length = struct.unpack("!i", payload[pos : pos + 4])[0]
                    pos += 4
                    if length == -1:
                        row.append(None)
                    else:
                        row.append(
                            payload[pos : pos + length].decode("utf-8", errors="replace")
                        )
                        pos += length
                rows.append(row)
            elif msg_type == b"C":
                tag = payload.split(b"\x00", 1)[0].decode("ascii", errors="replace")
            elif msg_type == b"E":
                raise _parse_error(payload)
            elif msg_type in (b"N", b"S", b"K", b"I", b"n"):
                continue
            elif msg_type == b"Z":
                return columns, rows, tag

    def close(self) -> None:
        if self.sock is not None:
            try:
                _send_frame(self.sock, b"X", b"")
            except OSError:
                pass
            self.sock.close()
            self.sock = None

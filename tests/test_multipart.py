"""Tests for the stdlib multipart/form-data parser used by datapi serve."""

import unittest

from datapi.multipart import MultipartError, parse_multipart

BOUNDARY = "----datapitest1234"
CT = f"multipart/form-data; boundary={BOUNDARY}"


def _body(parts):
    """parts: list of (disposition_params_str, extra_headers, data_bytes)."""
    out = b""
    for disposition, headers, data in parts:
        out += f"--{BOUNDARY}\r\n".encode()
        out += f'Content-Disposition: form-data; {disposition}\r\n'.encode()
        for h in headers:
            out += f"{h}\r\n".encode()
        out += b"\r\n" + data + b"\r\n"
    out += f"--{BOUNDARY}--\r\n".encode()
    return out


class TestParseMultipart(unittest.TestCase):
    def test_text_and_file_parts(self):
        body = _body([
            ('name="name"', [], b"widget-api"),
            ('name="data"; filename="widgets.csv"', ["Content-Type: text/csv"], b"id,name\n1,x\n"),
        ])
        parts = parse_multipart(CT, body, max_bytes=1_000_000)
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0]["name"], "name")
        self.assertIsNone(parts[0]["filename"])
        self.assertEqual(parts[0]["data"], b"widget-api")
        self.assertEqual(parts[1]["name"], "data")
        self.assertEqual(parts[1]["filename"], "widgets.csv")
        self.assertEqual(parts[1]["content_type"], "text/csv")
        self.assertEqual(parts[1]["data"], b"id,name\n1,x\n")

    def test_binary_content_with_crlf(self):
        payload = b"\x00\x01\r\n\r\n\xffbinary\r\nend"
        body = _body([('name="data"; filename="b.bin"', [], payload)])
        parts = parse_multipart(CT, body, max_bytes=1_000_000)
        self.assertEqual(parts[0]["data"], payload)

    def test_content_ending_in_crlf_preserved(self):
        payload = b"line1\r\nline2\r\n"
        body = _body([('name="data"; filename="x.txt"', [], payload)])
        parts = parse_multipart(CT, body, max_bytes=1_000_000)
        self.assertEqual(parts[0]["data"], payload)

    def test_quoted_boundary_and_filename_star(self):
        ct = 'multipart/form-data; boundary="abc123"'
        body = (
            b"--abc123\r\n"
            b"Content-Disposition: form-data; name=\"data\"; "
            b"filename*=UTF-8''w%C3%A9dgets.csv\r\n\r\n"
            b"a,b\r\n--abc123--\r\n"
        )
        parts = parse_multipart(ct, body, max_bytes=1_000_000)
        self.assertEqual(parts[0]["filename"], "wédgets.csv")

    def test_parts_without_name_skipped(self):
        body = _body([
            ('filename="orphan.txt"', [], b"x"),
            ('name="kept"', [], b"v"),
        ])
        parts = parse_multipart(CT, body, max_bytes=1_000_000)
        self.assertEqual([p["name"] for p in parts], ["kept"])

    def test_missing_boundary_rejected(self):
        with self.assertRaises(MultipartError):
            parse_multipart("multipart/form-data", b"whatever", max_bytes=100)

    def test_oversize_rejected(self):
        body = _body([('name="data"; filename="big.bin"', [], b"x" * 500)])
        with self.assertRaises(MultipartError):
            parse_multipart(CT, body, max_bytes=100)

    def test_missing_header_separator_rejected(self):
        body = f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"x\"\r\ntrailer".encode()
        body += f"\r\n--{BOUNDARY}--\r\n".encode()
        with self.assertRaises(MultipartError):
            parse_multipart(CT, body, max_bytes=1_000_000)


if __name__ == "__main__":
    unittest.main()

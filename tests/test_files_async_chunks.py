"""Pruebas de subida fragmentada idempotente y protección ZipSlip."""

import tempfile
import unittest
import zipfile
from pathlib import Path

from fastapi import HTTPException

from app.core.file_manager import FileManager


class TestFilesAsyncChunks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fm = FileManager()
        self.fm.base_dir = self.root

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_chunked_upload_idempotent(self) -> None:
        data = b"ABCDEFGH" * 1024
        init = self.fm.init_chunked_upload("", "sample.bin", len(data))
        uid = init["upload_id"]
        half = len(data) // 2

        r1 = self.fm.write_upload_chunk(uid, 0, data[:half])
        self.assertEqual(r1["received_bytes"], half)
        # Reenvío idempotente del mismo chunk
        r1_dup = self.fm.write_upload_chunk(uid, 0, data[:half])
        self.assertEqual(r1_dup["received_bytes"], half)

        r2 = self.fm.write_upload_chunk(uid, half, data[half:])
        self.assertTrue(r2["complete"])

        done = self.fm.complete_chunked_upload(uid)
        self.assertTrue(done["success"])
        self.assertEqual((self.root / "sample.bin").read_bytes(), data)

    def test_zip_slip_blocked(self) -> None:
        bad_zip = self.root / "evil.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../escape.txt", "boom")
        with self.assertRaises(HTTPException) as ctx:
            self.fm.extract_zip("evil.zip", "out")
        self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()

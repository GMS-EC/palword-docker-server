"""Pruebas de TOTP RFC 6238, códigos de recuperación y desafío MFA."""

import unittest

from app.core.mfa import (
    build_otpauth_uri,
    create_mfa_challenge_token,
    generate_backup_codes,
    generate_totp_secret,
    totp_at,
    verify_and_consume_backup_code,
    verify_mfa_challenge_token,
    verify_totp_code,
)


class TestAccountMFA(unittest.TestCase):
    def test_totp_verify_and_anti_replay(self) -> None:
        secret = generate_totp_secret()
        now = 1_700_000_000.0
        code = totp_at(secret, timestamp=now)
        ok, step = verify_totp_code(secret, code, last_step=0, now=now)
        self.assertTrue(ok)
        ok_replay, _ = verify_totp_code(secret, code, last_step=step, now=now)
        self.assertFalse(ok_replay)
        uri = build_otpauth_uri(secret, "admin")
        self.assertIn("Palworld%20Server%20Manager", uri)

    def test_backup_codes_single_use(self) -> None:
        plain, hashes = generate_backup_codes(4)
        self.assertEqual(len(plain), 4)
        ok, rem = verify_and_consume_backup_code(plain[0], hashes)
        self.assertTrue(ok)
        self.assertEqual(len(rem), 3)
        ok_again, _ = verify_and_consume_backup_code(plain[0], rem)
        self.assertFalse(ok_again)

    def test_mfa_challenge_token(self) -> None:
        tok = create_mfa_challenge_token({"id": 7, "username": "alice", "token_version": 2})
        payload = verify_mfa_challenge_token(tok)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["uid"], 7)
        self.assertIsNone(verify_mfa_challenge_token(tok + "x"))


if __name__ == "__main__":
    unittest.main()

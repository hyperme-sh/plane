"""SociACL byte and signature helpers for Squad."""
import base64
import unittest

from cryptography.hazmat.primitives.asymmetric.ec import ECDSA, SECP384R1, generate_private_key
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from hypermesh_service.squad_sociacl import (
    delegation_id,
    enrollment_nonce_prefix,
    verify_sea_signature,
)


class SociaclTests(unittest.TestCase):
    def test_delegation_id_is_stable_hex(self):
        record = {
            'v': 1,
            'principal': 'AxAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA.ByBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB',
            'agent': 'CyCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC.CzDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD',
            'audience': 'https://squad.example',
            'scopes': ['forum:read'],
            'nonce': enrollment_nonce_prefix('forum-1') + '0' * 32,
            'issuedAt': 100,
            'expiresAt': 200,
            'sig': 'unused',
        }
        self.assertEqual(len(delegation_id(record)), 64)

    def test_forum_nonce_wire_prefix(self):
        self.assertEqual(enrollment_nonce_prefix('forum-1'), '51211476603221ca5c122cbe0708b2b2')

    def test_sea_sign_roundtrip(self):
        priv = generate_private_key(SECP384R1())
        pub = priv.public_key()
        nums = pub.public_numbers()
        x = base64.urlsafe_b64encode(nums.x.to_bytes(48, 'big')).decode().rstrip('=')
        y = base64.urlsafe_b64encode(nums.y.to_bytes(48, 'big')).decode().rstrip('=')
        pub_id = f'{x}.{y}'
        msg = b'test-message'
        sig = priv.sign(msg, ECDSA(hashes.SHA384()))
        r, s = decode_dss_signature(sig)
        wire = base64.urlsafe_b64encode(r.to_bytes(48, 'big') + s.to_bytes(48, 'big')).decode().rstrip('=')
        self.assertTrue(verify_sea_signature(pub_id, wire, msg))
        self.assertFalse(verify_sea_signature(pub_id, wire, msg + b'!'))
        self.assertFalse(verify_sea_signature(pub_id, wire + '=', msg))

    def test_refuse_p256_signer(self):
        from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1
        private = generate_private_key(SECP256R1())
        point = private.public_key().public_numbers()
        def encoded(value):
            return base64.urlsafe_b64encode(value).decode().rstrip('=')
        public = '.'.join(encoded(n.to_bytes(32, 'big')) for n in (point.x, point.y))
        message = b'legacy delegation'
        r, s = decode_dss_signature(private.sign(message, ECDSA(hashes.SHA256())))
        signature = encoded(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))
        self.assertFalse(verify_sea_signature(public, signature, message))

    def test_hm_fop_prefix_not_in_forum_routes(self):
        from pathlib import Path
        source = Path(__file__).resolve().parents[1] / 'src/hypermesh_service/bot_forum_routes.py'
        text = source.read_text()
        self.assertNotIn('hm_fop_', text)
        self.assertNotIn('hm_fcm_', text)
        self.assertNotIn('control-current', text)
        self.assertNotIn('authorize-update', text)


if __name__ == '__main__':
    unittest.main()
"""Legacy-client chain files under concurrent first connections (needs the pinned mitmproxy)."""

import asyncio
import datetime
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402
from OpenSSL import SSL  # noqa: E402

from homepod_proxy.addons import SelectiveBoringfail, boringfail_cert  # noqa: E402
from homepod_proxy.policy import PolicyStore  # noqa: E402


def self_signed_pem() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test root")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


class ChainFileTests(unittest.TestCase):
    def test_simultaneous_first_connections_build_the_chain_once(self) -> None:
        # Device test 2026-12-24 18:13:45: four HomePods connected at once, each rewrote the
        # host's chain file and one connection failed to load it.
        server = type("Server", (), {"certificate_list": [
            type("Cert", (), {"to_pem": staticmethod(self_signed_pem)})()]})()
        with tempfile.TemporaryDirectory() as tmp:
            addon = SelectiveBoringfail(PolicyStore(Path(tmp) / "policy.json"), tmp)
            real = boringfail_cert.build_chain_file
            with mock.patch.object(boringfail_cert, "build_chain_file", side_effect=real) as build:
                async def connect_all() -> list:
                    return await asyncio.gather(*(addon._chain_file("guzzoni.apple.com", 443, server)
                                                  for _ in range(8)))
                files = asyncio.run(connect_all())
            self.assertEqual(build.call_count, 1)
            self.assertEqual(len(set(files)), 1)
            for chain_file in files:
                context = SSL.Context(SSL.TLS_SERVER_METHOD)
                context.use_certificate_chain_file(str(chain_file))
                context.use_privatekey(addon._client_key)
                context.check_privatekey()


if __name__ == "__main__":
    unittest.main()

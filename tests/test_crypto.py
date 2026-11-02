import asyncio
import secrets

import pytest

from app import crypto


async def _aiter(data: bytes, step: int):
    for i in range(0, len(data), step):
        yield data[i:i + step]


@pytest.mark.parametrize("size", [1, 1000, crypto.CHUNK, crypto.CHUNK + 1, 3 * crypto.CHUNK + 12345])
def test_roundtrip_and_ranges(tmp_path, size):
    data = secrets.token_bytes(size)
    dek = secrets.token_bytes(32)
    path = tmp_path / "f.enc"
    n, _ = asyncio.run(crypto.encrypt_stream(_aiter(data, 65536 + 7), dek, path, 10**9))
    assert n == size
    if size >= 16:
        assert data[:64] not in path.read_bytes()
    assert b"".join(crypto.decrypt_range(dek, path, size, 0, size - 1)) == data
    for s, e in [(0, 0), (size // 2, size - 1), (max(0, size - 5), size - 1), (size // 3, size // 3 + 10)]:
        e = min(e, size - 1)
        assert b"".join(crypto.decrypt_range(dek, path, size, s, e)) == data[s:e + 1]


def test_tamper_detected(tmp_path):
    data = secrets.token_bytes(5000)
    dek = secrets.token_bytes(32)
    path = tmp_path / "f.enc"
    asyncio.run(crypto.encrypt_stream(_aiter(data, 1000), dek, path, 10**9))
    raw = bytearray(path.read_bytes())
    raw[crypto.HEADER + 10] ^= 1
    path.write_bytes(bytes(raw))
    with pytest.raises(crypto.CryptoError):
        b"".join(crypto.decrypt_range(dek, path, len(data), 0, len(data) - 1))


def test_truncation_detected(tmp_path):
    """Dropping the final chunk must not decrypt as a shorter valid file."""
    data = secrets.token_bytes(2 * crypto.CHUNK + 10)
    dek = secrets.token_bytes(32)
    path = tmp_path / "f.enc"
    asyncio.run(crypto.encrypt_stream(_aiter(data, 1 << 16), dek, path, 10**9))
    raw = path.read_bytes()
    path.write_bytes(raw[:crypto.HEADER + 2 * (crypto.CHUNK + crypto.TAG)])
    with pytest.raises(crypto.CryptoError):
        b"".join(crypto.decrypt_range(dek, path, 2 * crypto.CHUNK, 0, 2 * crypto.CHUNK - 1))


def test_key_wrap():
    master, dek = secrets.token_bytes(32), secrets.token_bytes(32)
    w = crypto.wrap_key(master, dek, "abc")
    assert crypto.unwrap_key(master, w, "abc") == dek
    with pytest.raises(crypto.CryptoError):
        crypto.unwrap_key(master, w, "other-id")
    with pytest.raises(crypto.CryptoError):
        crypto.unwrap_key(secrets.token_bytes(32), w, "abc")


def test_too_large(tmp_path):
    with pytest.raises(crypto.CryptoError):
        asyncio.run(crypto.encrypt_stream(_aiter(b"x" * 100, 10), secrets.token_bytes(32), tmp_path / "f", 50))
    assert not (tmp_path / "f").exists()

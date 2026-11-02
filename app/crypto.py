"""At-rest encryption for evidence files.

Key hierarchy ("password-protected zip", but per user):
  * One random 256-bit MASTER key exists. It is never stored in plain form.
  * The master key is stored wrapped (AES-256-GCM) once per user, under a key derived from that
    user's login password with Argon2id, plus once under a random recovery key shown at setup.
  * When someone logs in, their password unwraps the master key, which is then kept in memory only.
    After a restart, evidence stays locked until a user enters their password again.
  * Every uploaded file gets its own random 256-bit data key (DEK), wrapped with the master key
    (AAD = evidence id) and stored in the database.
  * Files are encrypted with the DEK in 1 MiB chunks using AES-256-GCM. Each chunk's nonce is
    a random 8-byte per-file prefix + 4-byte chunk counter, and its AAD binds the chunk index and
    whether it is the final chunk, so chunks cannot be reordered, swapped or truncated undetected.
  * Encryption happens while the upload streams in; plaintext never touches the disk.
  * Fixed chunk size lets us decrypt only the chunks needed for an HTTP Range request (video seeking).

File layout:  MAGIC(8) | nonce_prefix(8) | chunk_0 | chunk_1 | ...   (chunk = ciphertext || 16-byte tag)
"""
import base64
import os
import secrets
from pathlib import Path
from typing import AsyncIterator, Iterator

from argon2.low_level import Type, hash_secret_raw
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"MYTASK\x01\x00"
CHUNK = 1024 * 1024
TAG = 16
HEADER = len(MAGIC) + 8
# Argon2id parameters for password-derived keys (~64 MiB, a few hundred ms): slows offline guessing.
KDF_PARAMS = dict(time_cost=3, memory_cost=64 * 1024, parallelism=2)


class CryptoError(Exception):
    pass


def derive_password_key(password: str, salt: bytes) -> bytes:
    return hash_secret_raw(password.encode(), salt, hash_len=32, type=Type.ID, **KDF_PARAMS)


def derive_token_key(token: str, purpose: bytes) -> bytes:
    """For high-entropy random secrets (invite tokens, recovery keys) a fast KDF is enough."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=purpose).derive(token.encode())


def new_recovery_key() -> str:
    raw = base64.b32encode(secrets.token_bytes(20)).decode()  # 160 bits -> 32 chars
    return "-".join(raw[i:i + 4] for i in range(0, 32, 4))


def normalize_recovery_key(code: str) -> str:
    raw = "".join(c for c in code.upper() if c.isalnum())
    return "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def wrap_key(kek: bytes, key: bytes, context: str) -> bytes:
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(kek).encrypt(nonce, key, context.encode())


def unwrap_key(kek: bytes, wrapped: bytes, context: str) -> bytes:
    try:
        return AESGCM(kek).decrypt(wrapped[:12], wrapped[12:], context.encode())
    except Exception as e:  # InvalidTag
        raise CryptoError("Unable to unwrap key (wrong password or key)") from e


def _nonce(prefix: bytes, i: int) -> bytes:
    return prefix + i.to_bytes(4, "big")


def _aad(i: int, final: bool) -> bytes:
    return b"%d|%d" % (i, 1 if final else 0)


class StreamEncryptor:
    """Encrypts a byte stream into `path`. Call `write()` repeatedly, then `finish()`."""

    def __init__(self, dek: bytes, path: Path, max_bytes: int):
        self.aes = AESGCM(dek)
        self.prefix = secrets.token_bytes(8)
        self.path = path
        self.max_bytes = max_bytes
        self.buf = bytearray()
        self.index = 0
        self.size = 0
        self.head = bytearray()  # first bytes, for content sniffing
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.f = os.fdopen(fd, "wb")
        self.f.write(MAGIC + self.prefix)

    def write(self, data: bytes) -> None:
        self.size += len(data)
        if self.size > self.max_bytes:
            raise CryptoError("too_large")
        if len(self.head) < 64:
            self.head += data[: 64 - len(self.head)]
        self.buf += data
        # Keep at least one full chunk buffered: we only know a chunk is final when the stream ends.
        while len(self.buf) > CHUNK:
            self._emit(bytes(self.buf[:CHUNK]), final=False)
            del self.buf[:CHUNK]

    def _emit(self, chunk: bytes, final: bool) -> None:
        self.f.write(self.aes.encrypt(_nonce(self.prefix, self.index), chunk, _aad(self.index, final)))
        self.index += 1

    def finish(self) -> int:
        self._emit(bytes(self.buf), final=True)
        self.buf.clear()
        self.f.flush()
        os.fsync(self.f.fileno())
        self.f.close()
        return self.size

    def abort(self) -> None:
        try:
            self.f.close()
        finally:
            delete_file(self.path)


async def encrypt_stream(stream: AsyncIterator[bytes], dek: bytes, path: Path, max_bytes: int) -> tuple[int, bytes]:
    enc = StreamEncryptor(dek, path, max_bytes)
    try:
        async for data in stream:
            if data:
                enc.write(data)
        size = enc.finish()
    except BaseException:
        enc.abort()
        raise
    return size, bytes(enc.head)


def decrypt_range(dek: bytes, path: Path, size: int, start: int, end: int) -> Iterator[bytes]:
    """Yield plaintext bytes [start, end] (inclusive) of an encrypted file of plaintext length `size`."""
    aes = AESGCM(dek)
    n_chunks = max(1, -(-size // CHUNK))
    with open(path, "rb") as f:
        if f.read(len(MAGIC)) != MAGIC:
            raise CryptoError("Not a My Task encrypted file")
        prefix = f.read(8)
        first, last = start // CHUNK, end // CHUNK
        for i in range(first, last + 1):
            plain_len = min(CHUNK, size - i * CHUNK)
            f.seek(HEADER + i * (CHUNK + TAG))
            ct = f.read(plain_len + TAG)
            try:
                pt = aes.decrypt(_nonce(prefix, i), ct, _aad(i, i == n_chunks - 1))
            except Exception as e:
                raise CryptoError(f"Chunk {i} failed authentication") from e
            lo = start - i * CHUNK if i == first else 0
            hi = end - i * CHUNK + 1 if i == last else len(pt)
            yield pt[lo:hi]


def delete_file(path: Path) -> None:
    """Plain unlink. No overwrite is needed: the file is ciphertext and its key is deleted from the
    database at the same time, so the data is unrecoverable ("crypto-shredding"). Overwriting would only
    add disk writes, and on SSDs it doesn't reliably reach the old blocks anyway."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def sniff_mime(head: bytes) -> str | None:
    """Identify allowed media types from magic bytes; never trust the client's Content-Type."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"heim", b"heis", b"mif1", b"msf1"):
            return "image/heic"
        if brand == b"avif":
            return "image/avif"
        if brand == b"qt  ":
            return "video/quicktime"
        return "video/mp4"
    return None

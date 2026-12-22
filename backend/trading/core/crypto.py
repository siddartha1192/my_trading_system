import base64
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from trading.core.config import get_settings

_NONCE_BYTES = 12


def _cipher() -> AESGCM:
    return AESGCM(base64.b64decode(get_settings().master_key.get_secret_value()))


def encrypt(plaintext: str, *, context: str) -> bytes:
    """Encrypt a secret for storage.

    `context` names the row and field. It is authenticated, so ciphertext copied
    into a different row fails to decrypt instead of being accepted there.
    """
    nonce = os.urandom(_NONCE_BYTES)
    return nonce + _cipher().encrypt(nonce, plaintext.encode(), context.encode())


def decrypt(blob: bytes, *, context: str) -> str:
    nonce, ciphertext = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
    return _cipher().decrypt(nonce, ciphertext, context.encode()).decode()

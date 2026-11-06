"""
tgcrypto drop-in replacement powered by cryptg (Rust) & pycryptodome (C/AES-NI)
Provides ultra-fast C-accelerated encryption (~300+ MB/s) for Pyrogram on Python 3.13/3.14+
"""
import cryptg
try:
    from Crypto.Cipher import AES
    from Crypto.Util import Counter
except ImportError:
    from Cryptodome.Cipher import AES
    from Cryptodome.Util import Counter

__version__ = "1.2.5"


def ige256_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    return cryptg.encrypt_ige(data, key, iv)


def ige256_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    return cryptg.decrypt_ige(data, key, iv)


def ctr256_encrypt(data: bytes, key: bytes, iv: bytearray, state: bytearray = None) -> bytes:
    if state is None:
        state = bytearray(1)
    if not data:
        return b""

    state_0 = state[0]
    iv_int = int.from_bytes(iv, "big")
    ctr = Counter.new(128, initial_value=iv_int)
    cipher = AES.new(key, AES.MODE_CTR, counter=ctr)

    if state_0:
        out = cipher.encrypt(b"\x00" * state_0 + bytes(data))[state_0:]
    else:
        out = cipher.encrypt(bytes(data))

    total = state_0 + len(data)
    blocks = total >> 4
    if blocks:
        iv[:] = ((iv_int + blocks) & ((1 << 128) - 1)).to_bytes(16, "big")
    state[0] = total & 15
    return out


def ctr256_decrypt(data: bytes, key: bytes, iv: bytearray, state: bytearray = None) -> bytes:
    return ctr256_encrypt(data, key, iv, state)


def cbc256_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    cipher = AES.new(key, AES.MODE_CBC, iv=iv)
    return cipher.encrypt(data)


def cbc256_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    cipher = AES.new(key, AES.MODE_CBC, iv=iv)
    return cipher.decrypt(data)

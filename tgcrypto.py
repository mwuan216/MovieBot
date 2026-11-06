"""
tgcrypto universal loader & drop-in replacement:
- If native compiled tgcrypto (.pyd / .so) exists in site-packages, loads it directly.
- Otherwise, falls back to cryptg (Rust) & pycryptodome / pycryptodomex (C/AES-NI).
"""
import sys
import os
import importlib.util

_native_loaded = False

try:
    for p in sys.path:
        if ("site-packages" in p or "dist-packages" in p) and os.path.exists(p):
            for f in os.listdir(p):
                if f.startswith("tgcrypto") and (f.endswith(".pyd") or f.endswith(".so")):
                    pyd_path = os.path.join(p, f)
                    spec = importlib.util.spec_from_file_location("tgcrypto", pyd_path)
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    for attr in ["ige256_encrypt", "ige256_decrypt", "ctr256_encrypt", "ctr256_decrypt", "cbc256_encrypt", "cbc256_decrypt"]:
                        if hasattr(mod, attr):
                            globals()[attr] = getattr(mod, attr)
                    __version__ = getattr(mod, "__version__", "1.2.5")
                    _native_loaded = True
                    break
            if _native_loaded:
                break
except Exception:
    _native_loaded = False

if not _native_loaded:
    try:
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

    except Exception as _e:
        raise ImportError(f"Cannot load tgcrypto native or cryptg fallback: {_e}")

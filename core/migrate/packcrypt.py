"""搬迁包口令加密：scrypt 派生 + AES-256-CTR + HMAC-SHA256（encrypt-then-MAC）。

不用 Fernet 是因为它要求整包进内存；带 workspace 的包可能上 GB。
这里按 1 MB 分块流式处理，内存恒定。

格式 `.rekitpack.enc`：magic(9) | salt(16) | nonce(16) | 密文 | hmac(32)。
HMAC 覆盖 header + 密文。口令错时 CTR 解密不会报错，只有 tag 对不上才能发现，
所以**必须**校验通过后才允许使用解出来的文件。
"""
import hashlib
import hmac
import os
import secrets

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except Exception:  # pragma: no cover
    Cipher = None

MAGIC = b"REKITENC1"
SALT_LEN = 16
NONCE_LEN = 16
TAG_LEN = 32
HEADER_LEN = len(MAGIC) + SALT_LEN + NONCE_LEN
CHUNK = 1 << 20
MIN_PASSPHRASE = 8


class CryptError(RuntimeError):
    """加密/解密失败：消息直接给用户看。"""


def _check(passphrase):
    text = (passphrase or "").strip()
    if not text:
        raise CryptError("缺少口令：用 --passphrase 或环境变量 REKIT_PACK_PASSWORD")
    if Cipher is None:
        raise CryptError("缺少 cryptography 依赖：pip install cryptography")
    return text


def weak(passphrase):
    return len(_check(passphrase)) < MIN_PASSPHRASE


def _derive(passphrase, salt):
    raw = hashlib.scrypt(passphrase.encode("utf-8"), salt=salt,
                         n=1 << 14, r=8, p=1, dklen=64)
    return raw[:32], raw[32:]


def is_encrypted(path):
    """只看文件头，不读全文件。"""
    try:
        with open(path, "rb") as f:
            return f.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def encrypt_file(src, dst, passphrase, progress=None):
    passphrase = _check(passphrase)
    salt, nonce = os.urandom(SALT_LEN), os.urandom(NONCE_LEN)
    enc_key, mac_key = _derive(passphrase, salt)
    header = MAGIC + salt + nonce
    mac = hmac.new(mac_key, header, hashlib.sha256)
    enc = Cipher(algorithms.AES(enc_key), modes.CTR(nonce)).encryptor()
    total = os.path.getsize(src)
    done = 0
    tmp = dst + ".part"
    try:
        with open(src, "rb") as f, open(tmp, "wb") as out:
            out.write(header)
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                ct = enc.update(chunk)
                mac.update(ct)
                out.write(ct)
                done += len(chunk)
                if progress:
                    progress(done, total)
            tail = enc.finalize()
            if tail:
                mac.update(tail)
                out.write(tail)
            out.write(mac.digest())
        os.replace(tmp, dst)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return dst


def decrypt_file(src, dst, passphrase):
    passphrase = _check(passphrase)
    size = os.path.getsize(src)
    if size < HEADER_LEN + TAG_LEN:
        raise CryptError("文件过短，不是有效的加密包")
    tmp = dst + ".part"
    with open(src, "rb") as f:
        header = f.read(HEADER_LEN)
        if not header.startswith(MAGIC):
            raise CryptError("不是加密的搬迁包（缺少 %s 头）" % MAGIC.decode())
        salt = header[len(MAGIC):len(MAGIC) + SALT_LEN]
        nonce = header[len(MAGIC) + SALT_LEN:HEADER_LEN]
        enc_key, mac_key = _derive(passphrase, salt)
        mac = hmac.new(mac_key, header, hashlib.sha256)
        dec = Cipher(algorithms.AES(enc_key), modes.CTR(nonce)).decryptor()
        remain = size - HEADER_LEN - TAG_LEN
        try:
            with open(tmp, "wb") as out:
                while remain > 0:
                    ct = f.read(min(CHUNK, remain))
                    if not ct:
                        raise CryptError("文件被截断")
                    remain -= len(ct)
                    mac.update(ct)
                    out.write(dec.update(ct))
            tag = f.read(TAG_LEN)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    if len(tag) != TAG_LEN or not hmac.compare_digest(mac.digest(), tag):
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise CryptError("口令错误，或包在传输过程中被改动")
    os.replace(tmp, dst)
    return dst


def new_password():
    """生成新主密钥（secret.key 的内容，任意字符串）。"""
    return secrets.token_urlsafe(32)

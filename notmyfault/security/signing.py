import hashlib
import os
import struct
from pathlib import Path
from typing import Optional

from notmyfault.application_paths import ApplicationPaths

PRIVATE_KEY_FILE = ApplicationPaths.default().plugin_private_key_file


def _get_crypto():
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.hazmat.primitives.serialization import (
        Encoding, PrivateFormat, PublicFormat, NoEncryption,
        BestAvailableEncryption, load_pem_private_key,
    )
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return ed25519, Encoding, PrivateFormat, PublicFormat, NoEncryption, BestAvailableEncryption, load_pem_private_key, Ed25519PrivateKey


# Python 字节码缓存随解释器版本变化，签名覆盖对应源码。
_GENERATED_DIR_NAMES = frozenset({"__pycache__"})
# 签名文件、随包公钥和公钥副签都不能进签名清单，否则签名和清单会互相咬住。
_SIGNATURE_ARTIFACT_NAMES = frozenset({"signature.sig", "public_key.pem", "public_key.sig"})


def plugin_files(plugin_dir) -> list[Path]:
    """返回插件目录内全部常规文件，sign_plugin 与 plugin_payload 必须使用同一清单。"""
    files = []
    plugin_root = Path(plugin_dir)
    if plugin_root.is_symlink() or getattr(plugin_root, "is_junction", lambda: False)():
        raise ValueError("插件目录不能包含文件或目录链接")
    for f in sorted(
        plugin_root.rglob("*"),
        key=lambda path: path.relative_to(plugin_root).as_posix(),
    ):
        if f.is_symlink() or getattr(f, "is_junction", lambda: False)():
            raise ValueError("插件目录不能包含文件或目录链接")
        if not f.is_file():
            continue
        if f.name in _SIGNATURE_ARTIFACT_NAMES:
            continue
        relative_parts = f.relative_to(plugin_root).parts[:-1]
        if any(part in _GENERATED_DIR_NAMES for part in relative_parts):
            continue
        files.append(f)
    return files


def plugin_payload_chunks(entries):
    yield b"NotmyFault-plugin-signature\x00\x01"
    for relative_path, content in entries:
        path_bytes = relative_path.replace("\\", "/").encode("utf-8")
        data = bytes(content)
        yield struct.pack(">Q", len(path_bytes))
        yield path_bytes
        yield struct.pack(">Q", len(data))
        yield data


def plugin_payload_from_entries(entries) -> bytes:
    return b"".join(plugin_payload_chunks(entries))


def plugin_payload(plugin_dir) -> bytes:
    root = Path(plugin_dir)
    return plugin_payload_from_entries(
        (
            path.relative_to(root).as_posix(),
            path.read_bytes(),
        )
        for path in plugin_files(root)
    )


def load_private_key(path: Path, password: Optional[str] = None):
    _, _, _, _, _, _, load_pem_private_key, Ed25519PrivateKey = _get_crypto()
    data = path.read_bytes()

    if data.startswith(b"-----BEGIN "):
        try:
            return load_pem_private_key(data, password=None)
        except (TypeError, ValueError):
            # 密钥有加密，需要提供密码
            if password is None:
                password = os.environ.get("NOTMYFAULT_SIGNING_PASSPHRASE") or None
            if password is not None:
                return load_pem_private_key(data, password=password.encode())
            import getpass
            pw = getpass.getpass("请输入签名密码: ")
            return load_pem_private_key(data, password=pw.encode())
        except Exception as exc:
            raise RuntimeError(f"私钥文件无法解析，可能已损坏: {exc}") from exc

    return Ed25519PrivateKey.from_private_bytes(data)


def sign_plugin(plugin_dir: Path, private_key=None) -> bool:
    if private_key is None:
        private_key = load_private_key(PRIVATE_KEY_FILE)
    payload = plugin_payload(plugin_dir)
    sig = private_key.sign(hashlib.sha256(payload).digest())
    (plugin_dir / "signature.sig").write_bytes(sig)
    return True


def export_public_key(private_key, out_path: Path) -> Path:
    """把私钥配套的公钥写成 PEM，作者自签时随插件目录一起分发。"""
    from cryptography.hazmat.primitives.serialization import (
        Encoding, PublicFormat,
    )
    out_path = Path(out_path)
    out_path.write_bytes(
        private_key.public_key().public_bytes(
            Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
        )
    )
    return out_path


def self_sign_plugin(plugin_dir: Path, private_key) -> bool:
    """作者用自己的私钥签名插件，并把配套公钥写进插件目录。"""
    sign_plugin(Path(plugin_dir), private_key=private_key)
    export_public_key(private_key, Path(plugin_dir) / "public_key.pem")
    return True


def counter_sign_author_key(plugin_dir: Path, private_key) -> Path:
    """用用户私钥副签作者公钥，副签文件写在插件目录里。"""
    key_path = Path(plugin_dir) / "public_key.pem"
    data = key_path.read_bytes()
    sig = private_key.sign(hashlib.sha256(data).digest())
    sig_path = Path(plugin_dir) / "public_key.sig"
    sig_path.write_bytes(sig)
    return sig_path


def verify_author_key_counter_signature(plugin_dir: Path, public_keys: list[bytes]) -> bool:
    """校验作者公钥是否被任一用户公钥副签过。"""
    key_path = Path(plugin_dir) / "public_key.pem"
    sig_path = Path(plugin_dir) / "public_key.sig"
    if not key_path.exists() or not sig_path.exists():
        return False
    try:
        data = key_path.read_bytes()
        sig = sig_path.read_bytes()
    except OSError:
        return False
    digest = hashlib.sha256(data).digest()
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    for pub_bytes in public_keys:
        try:
            Ed25519PublicKey.from_public_bytes(pub_bytes).verify(sig, digest)
            return True
        except Exception:
            continue
    return False


def sign_file(path, private_key) -> None:
    """对文件的 SHA-256 摘要做 Ed25519 签名，并写入同名的 .sig 文件。"""
    data = Path(path).read_bytes()
    sig = private_key.sign(hashlib.sha256(data).digest())
    Path(str(path) + ".sig").write_bytes(sig)


def load_public_key_bytes(data: bytes) -> bytes:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import (
        Encoding, PublicFormat, load_pem_public_key,
    )

    key = load_pem_public_key(data) if data.startswith(b"-----BEGIN ") else Ed25519PublicKey.from_public_bytes(data)
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("签名公钥必须是 Ed25519")
    return key.public_bytes(Encoding.Raw, PublicFormat.Raw)


def verify_file(path) -> bool:
    """校验文件旁的 .sig 文件，缺少签名或校验失败都返回 False。"""
    sig_path = Path(str(path) + ".sig")
    if not sig_path.exists():
        return False
    try:
        from notmyfault.security.signing_keys import get_public_keys
        pub_keys = get_public_keys()
        if not pub_keys:
            return False
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        return False
    try:
        data = Path(path).read_bytes()
        sig = sig_path.read_bytes()
    except OSError:
        return False
    digest = hashlib.sha256(data).digest()
    for key in pub_keys:
        try:
            pub = Ed25519PublicKey.from_public_bytes(key)
            pub.verify(sig, digest)
            return True
        except Exception:
            continue
    return False


def key_status() -> dict:
    if not PRIVATE_KEY_FILE.exists():
        return {"exists": False, "encrypted": False}
    header = PRIVATE_KEY_FILE.read_bytes()[:20]
    encrypted = header.startswith(b"-----BEGIN ENCRYPTED")
    return {"exists": True, "encrypted": encrypted}

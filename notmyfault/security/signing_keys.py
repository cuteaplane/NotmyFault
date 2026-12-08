"""保存发行公钥和初始化时固定的本地签名公钥。"""

from typing import Optional

from notmyfault.application_paths import ApplicationPaths, is_deb_installation

BUILTIN_PUBLIC_KEY: bytes = b'\xc1\xad\xe1\xdds\xf1\xe8\xb2\x7fV\xb0\xda\xfe_\xb2\x12\x86\xb0Bg.=m\xdc\xa1p\\\xca\xda\xe9+\x87'

USER_PUBLIC_KEY: Optional[bytes] = None


def get_public_keys() -> list[bytes]:
    return [key for key in (BUILTIN_PUBLIC_KEY, USER_PUBLIC_KEY) if key]


def get_local_authorization_keys() -> list[bytes]:
    keys = get_public_keys()
    paths = ApplicationPaths.default()
    if is_deb_installation(paths.project_root):
        try:
            with paths.plugin_public_key_file.open('rb') as public_key:
                local_key = public_key.read(33)
        except OSError:
            return keys
        if len(local_key) == 32:
            keys.append(local_key)
    return keys

import os, sys, json, hashlib, getpass
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
PRIVATE_DIR = ROOT / ".private"
PRIVATE_KEY_FILE = PRIVATE_DIR / "signing_private_key.pem"
SIGNING_MODULE = ROOT / "notmyfault" / "security" / "signing_keys.py"
PLUGIN_DIRS = [
    (Path("actions"), "action.json"),
    (Path("triggers"), "trigger.json"),
]

def _prompt_passphrase(prompt="请输入签名密码: ", confirm=False) -> str | None:
    env = os.environ.get("NOTMYFAULT_SIGNING_PASSPHRASE", "")
    if env:
        return env
    try:
        pw = getpass.getpass(prompt)
        if confirm and pw:
            pw2 = getpass.getpass("请再次输入确认: ")
            if pw != pw2:
                print("! 两次输入不一致")
                return None
        return pw
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def _save_private_key(key, path: Path, encrypt: bool = False) -> None:
    """保存私钥并按参数决定是否加密"""
    from cryptography.hazmat.primitives.serialization import (
        Encoding, PrivateFormat, NoEncryption, BestAvailableEncryption,
    )
    if encrypt:
        pw = _prompt_passphrase("设置签名密码: ", confirm=True)
        if pw is None:
            raise SystemExit(1)
        if not pw:
            print("! 密码不能为空")
            raise SystemExit(1)
        encryption = BestAvailableEncryption(pw.encode())
    else:
        encryption = NoEncryption()
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, encryption)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    status = "已加密" if encrypt else "已保存"
    print(f"+ 私钥{status}: {path}")


try:
    from notmyfault.security.signing import load_private_key, sign_plugin, plugin_files, sign_file
except ImportError:
    print("! 无法导入签名模块，请确保项目结构完整", file=sys.stderr)
    raise SystemExit(1)

def _collect_plugins():
    """收集内置插件目录及其主 JSON 文件名"""
    plugins = []
    for dir_type, json_name in PLUGIN_DIRS:
        d = ROOT / "notmyfault" / dir_type
        if d.is_dir():
            for p in sorted(d.iterdir()):
                if p.is_dir() and p.name != "__pycache__":
                    jf = p / json_name
                    if jf.exists():
                        plugins.append((p, json_name))
    return plugins

# 签名、校验和内置加载使用同一份文件清单，合法签名才能得到一致结果

def cmd_init_keys(args):
    """生成 Ed25519 密钥对"""
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    
    from notmyfault.application_paths import ApplicationPaths, is_deb_installation

    packaged = is_deb_installation(ROOT)
    if packaged and (not args.get("encrypt") or any(args.get(flag) for flag in ("builtin", "pin", "force"))):
        print("! Linux 安装包只支持 init-keys --encrypt，且不会覆盖已有密钥。")
        raise SystemExit(1)
    key_file = ApplicationPaths.default().plugin_private_key_file if packaged else PRIVATE_KEY_FILE
    if key_file.exists() and not args.get("force"):
        print("! 私钥已存在，跳过。" if packaged else "! 私钥已存在，跳过。使用 --force 覆盖")
        return

    private_key = ed25519.Ed25519PrivateKey.generate()
    _save_private_key(private_key, key_file, encrypt=args.get("encrypt"))
    
    public_key = private_key.public_key()
    pub_bytes = public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
    
    # 公钥写入 .private 目录供当前开发者使用，该目录不纳入 git
    pub_file = key_file.with_name("signing_public.pem")
    with open(pub_file, "wb") as f:
        f.write(pub_bytes)
    if packaged:
        print(f"+ 本地授权公钥: {pub_file}")
    else:
        print(f"+ 用户公钥: {pub_file}（不检入 git）")
    print(f"+ 公钥指纹: {hashlib.sha256(pub_bytes).hexdigest()[:16]}...")
    
    if args.get("pin"):
        pin_user_public_key(pub_bytes)
        print(f"+ 固定用户公钥: {SIGNING_MODULE}")
    elif not args.get("builtin") and not packaged:
        print(f"~ 未改写 {SIGNING_MODULE}；需固定用户公钥时追加 --pin")
    if args.get("builtin"):
        _write_public_key("BUILTIN_PUBLIC_KEY", "bytes", pub_bytes)
        print(f"+ 内置公钥: {SIGNING_MODULE}（检入 git）")


def _write_public_key(name: str, annotation: str, public_key: bytes) -> None:
    import re

    source = SIGNING_MODULE.read_text(encoding="utf-8")
    pattern = rf"(?m)^{name}: [^\n]+$"
    source, count = re.subn(pattern, lambda _match: f"{name}: {annotation} = {public_key!r}", source)
    if count != 1:
        raise ValueError("签名公钥常量缺失或重复")
    SIGNING_MODULE.write_text(source, encoding="utf-8")


def pin_user_public_key(public_key: bytes) -> None:
    from notmyfault.security.signing import load_public_key_bytes

    public_key = load_public_key_bytes(public_key)
    _write_public_key("USER_PUBLIC_KEY", "Optional[bytes]", public_key)
    from notmyfault.security import signing_keys
    signing_keys.USER_PUBLIC_KEY = public_key


def cmd_sign(args):
    """签名所有插件并返回供构建签名复用的私钥"""
    if not PRIVATE_KEY_FILE.exists():
        print("! 私钥不存在，请先运行 build.py init-keys")
        raise SystemExit(1)

    try:
        private_key = load_private_key(PRIVATE_KEY_FILE)
    finally:
        os.environ.pop("NOTMYFAULT_SIGNING_PASSPHRASE", None)
    plugins = _collect_plugins()
    signed = 0
    for plugin_dir, json_name in plugins:
        sign_plugin(plugin_dir, private_key=private_key)
        plugin_id = json.loads((plugin_dir / json_name).read_text(encoding="utf-8")).get("id", plugin_dir.name)
        print(f"  + {plugin_id:20s} signed ({len(plugin_files(plugin_dir))} files)")
        signed += 1
    print(f"已签名 {signed} 个插件")
    return private_key

def cmd_verify(args):
    from cryptography.hazmat.primitives.asymmetric import ed25519
    
    try:
        from notmyfault.security.signing_keys import get_public_keys
        pub_keys = get_public_keys()
    except ImportError:
        print("! 无法导入公钥模块，请先运行 build.py init-keys")
        raise SystemExit(1)
    
    if not pub_keys:
        print("! 没有可用的公钥，请先运行 build.py init-keys")
        raise SystemExit(1)
    
    pubs = [ed25519.Ed25519PublicKey.from_public_bytes(k) for k in pub_keys]
    
    plugins = _collect_plugins()
    passed = 0
    failed = 0
    unsigned = 0
    for plugin_dir, json_name in plugins:
        sig_file = plugin_dir / "signature.sig"
        if not sig_file.exists():
            print(f"  - {plugin_dir.parent.name:10s}/{plugin_dir.name:20s} 未签名")
            unsigned += 1
            continue
        from notmyfault.security.signing import plugin_payload

        payload = plugin_payload(plugin_dir)
        digest = hashlib.sha256(payload).digest()
        sig = sig_file.read_bytes()
        ok = False
        for pk in pubs:
            try:
                pk.verify(sig, digest)
                ok = True
                break
            except Exception:
                continue
        if ok:
            plugin_id = json.loads((plugin_dir / json_name).read_text(encoding="utf-8")).get("id", plugin_dir.name)
            print(f"  + {plugin_id:20s} 签名有效")
            passed += 1
        else:
            print(f"  ! {plugin_dir.parent.name}/{plugin_dir.name:20s} 签名无效！")
            failed += 1
    print(f"验证完成: {passed} 有效, {failed} 无效, {unsigned} 未签名")
    # 非零退出码由 CI 和发布脚本识别无效或缺失签名
    if failed > 0 or unsigned > 0:
        raise SystemExit(1)
    if args.get("core"):
        from notmyfault.security.security import verify_core_integrity
        from notmyfault.security.signing import verify_file

        if not verify_file(ROOT / "build.json"):
            print("! build.json 验签失败")
            raise SystemExit(1)
        valid, issues = verify_core_integrity()
        if not valid:
            print("! 核心文件验签失败：" + "、".join(issues))
            raise SystemExit(1)
        print("+ 核心文件验签通过")

def _key_is_encrypted() -> bool:
    if not PRIVATE_KEY_FILE.exists():
        return False
    return b"ENCRYPTED" in PRIVATE_KEY_FILE.read_bytes()[:40]


def _ensure_key_for_build(security_mode: str, force: bool = False) -> None:
    """构建使用现有私钥，strict 还要求该私钥已加密。"""
    if force:
        print("! build 不更换密钥；请单独使用 init-keys --force。")
        raise SystemExit(1)
    if not PRIVATE_KEY_FILE.exists():
        print("! 未找到签名私钥；请先使用 init-keys 创建密钥。")
        raise SystemExit(1)
    if security_mode == "strict" and not _key_is_encrypted():
        print("! strict 构建需要已加密的签名私钥；构建不会修改现有密钥。")
        raise SystemExit(1)


def cmd_build(args):
    """签名插件并写入带签名的 build.json，默认使用 strict 模式"""
    security_mode = args.get("security_mode") or "strict"
    if security_mode not in ("strict", "permissive"):
        print(f"! 未知 security_mode: {security_mode}（应为 strict / permissive）")
        raise SystemExit(1)

    _ensure_key_for_build(security_mode, force=args.get("force"))

    # cmd_sign 返回的私钥同时用于插件和 build.json，减少一次解锁
    private_key = cmd_sign(args)

    # 记录当前 Git 分支，安全模式只由命令行参数决定
    branch = "unknown"
    try:
        import subprocess
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=3)
        branch = r.stdout.strip()
    except Exception:
        pass

    build_info = {
        "security_mode": security_mode,
        "build": branch,
        "build_time": __import__("datetime").datetime.now().isoformat(),
    }
    build_path = ROOT / "build.json"
    with open(build_path, "w", encoding="utf-8") as f:
        json.dump(build_info, f, indent=2)

    sign_file(build_path, private_key)
    print(f"+ build.json 签名: {build_path}.sig")
    _build_integrity_manifest(private_key)
    print(f"+ build.json 写入: {build_path} (mode={security_mode}, branch={branch})")


def _build_integrity_manifest(private_key) -> None:
    """生成核心 Python 文件的哈希清单并用 Ed25519 签名"""
    from notmyfault.security.security import core_source_files

    pkg_dir = ROOT / "notmyfault"
    files = {name: hashlib.sha256(path.read_bytes()).hexdigest()
             for name, path in core_source_files(pkg_dir).items()}
    manifest_path = pkg_dir / "integrity.json"
    manifest_path.write_text(
        json.dumps({"files": files}, indent=2, sort_keys=True), encoding="utf-8"
    )
    sign_file(manifest_path, private_key)
    print(f"+ 完整性清单: {manifest_path} + .sig ({len(files)} 个核心文件)")

def cmd_version(args):
    from notmyfault.application_paths import ApplicationPaths, is_deb_installation

    key_file = (
        ApplicationPaths.default().plugin_private_key_file
        if is_deb_installation(ROOT)
        else PRIVATE_KEY_FILE
    )
    priv_ok = key_file.exists()
    try:
        from notmyfault.security.signing_keys import BUILTIN_PUBLIC_KEY
        pub_ok = bool(BUILTIN_PUBLIC_KEY)
    except ImportError:
        pub_ok = False
    # Windows 控制台可能使用 GBK，状态输出使用 ASCII 符号
    print(f"私钥: {'OK' if priv_ok else 'MISSING'} {key_file}")
    print(f"公钥: {'OK' if pub_ok else 'MISSING'} {SIGNING_MODULE}")
    if pub_ok:
        fp = hashlib.sha256(BUILTIN_PUBLIC_KEY).hexdigest()[:16]
        print(f"公钥指纹: {fp}...")
    plugins = _collect_plugins()
    sig_count = sum(1 for d, _ in plugins if (d / "signature.sig").exists())
    print(f"插件: {len(plugins)} 个, 已签名: {sig_count} 个")

def _print_usage(cmds):
    print("用法: python build.py <command> [options]")
    print(f"命令: {', '.join(sorted(cmds))}")
    print("选项: --force                  强制覆盖已有密钥（仅 init-keys）")
    print("      --pin                    将新用户公钥写入 signing_keys.py（仅 init-keys）")
    print("      --builtin                同时写入内置公钥到 signing_keys.py")
    print("      --encrypt                用密码加密私钥（init-keys 用）")
    print("      --core                   同时验证 build.json 和核心文件（verify 用）")
    print("      --security-mode=MODE     指定安全模式: strict / permissive")
    print("                               （仅 build 命令；默认 strict）")
    print("说明: 直接 `python build.py`（不带子命令）= build。")
    print("      strict 需要已加密私钥；permissive 接受加密或未加密私钥；build 不生成或更换密钥。")
    print("      首次构建前先用 init-keys 配置签名密钥。")


def main():
    cmds = {
        "init-keys": cmd_init_keys,
        "sign": cmd_sign,
        "verify": cmd_verify,
        "build": cmd_build,
        "version": cmd_version,
        "help": lambda args: _print_usage(cmds),
    }
    # 从命令行读取安全模式，未指定时使用 strict
    security_mode = None
    for a in sys.argv:
        if a.startswith("--security-mode="):
            security_mode = a.split("=", 1)[1].strip().lower()
    args = {
        "force": "--force" in sys.argv,
        "pin": "--pin" in sys.argv,
        "builtin": "--builtin" in sys.argv,
        "encrypt": "--encrypt" in sys.argv,
        "core": "--core" in sys.argv,
        "security_mode": security_mode,
    }
    cmds_list = [a for a in sys.argv[1:] if not a.startswith("--")]

    if not cmds_list:
        # 未指定子命令时按安全模式执行默认 build
        mode = security_mode or "strict"
        extra = "，使用现有加密签名私钥" if mode == "strict" else "，使用现有签名私钥"
        print(f"[build] 未指定子命令，默认执行 build（{mode}{extra}）。")
        print("[build] 查看完整用法: python build.py help")
        cmds_list = ["build"]

    for cmd_name in cmds_list:
        if cmd_name in cmds:
            cmds[cmd_name](args)
        else:
            print(f"未知命令: {cmd_name}")
            _print_usage(cmds)
            raise SystemExit(1)

if __name__ == "__main__":
    main()

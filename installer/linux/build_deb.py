import argparse
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SOURCES = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from installer.windows.build_installer import BuildError, Runner, prepare_app, prepare_frontend, version_string

PYTHON = Path("/usr/bin/python3.14")
LIB = Path("usr/lib/notmyfault")
UNIT = Path("usr/lib/systemd/system")
SERVICE = ROOT / "notmyfault/platform/linux/system_service"


def deb_version(version, development):
    match = re.fullmatch(r"(?:(alpha|beta|rc)-)?([0-9]+\.[0-9]+\.[0-9]+)(?:[-.]?(pre|rc)([0-9]+))?", version)
    if match is None:
        raise BuildError(f"无法转换为 Debian 版本号：{version}")
    prefix, number, stage, revision = match.groups()
    version = number + (f"~{prefix}" if prefix else "")
    if stage:
        version += f"~{stage}{revision}"
    return version + ("~development" if development else "")


def sign(app, runner, python, key_file):
    private = app / ".private"
    private.mkdir(mode=0o700)
    try:
        if key_file is None:
            environment = {"NOTMYFAULT_SIGNING_PASSPHRASE": secrets.token_urlsafe(48)}
            runner.run([python, "build.py", "init-keys", "--builtin", "--encrypt"], app, environment)
        else:
            password = os.environ.get("NOTMYFAULT_SIGNING_PASSPHRASE")
            if not password:
                raise BuildError("正式构建需要 NOTMYFAULT_SIGNING_PASSPHRASE。")
            environment = {"NOTMYFAULT_SIGNING_PASSPHRASE": password}
            shutil.copyfile(key_file, private / "signing_private_key.pem")
            (private / "signing_private_key.pem").chmod(0o600)
        runner.run([python, "build.py", "build", "--security-mode=strict"], app, environment)
    finally:
        shutil.rmtree(private)
    runner.run([python, "build.py", "verify", "--core"], app)


def install_files(package, version, development):
    def install(source, destination, executable=False):
        target = package / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o755 if executable else 0o644)

    metadata = package / "DEBIAN"
    metadata.mkdir()
    control = (SOURCES / "control").read_text(encoding="utf-8")
    (metadata / "control").write_text(control.replace("@VERSION@", version).replace(
        "@DESCRIPTION@", "NotmyFault desktop automation (development build)" if development else "NotmyFault desktop automation"
    ), encoding="utf-8")
    for script in ("postinst", "prerm", "postrm"):
        install(SOURCES / script, Path("DEBIAN") / script, executable=True)
    for name in ("notmyfault", "nmf"):
        install(SOURCES / name, Path("usr/bin") / name, executable=True)
    install(SOURCES / "notmyfault.desktop", "usr/share/applications/notmyfault.desktop")
    install(ROOT / "logo.png", "usr/share/icons/hicolor/256x256/apps/notmyfault.png")
    install(ROOT / "LICENSE", "usr/share/doc/notmyfault/copyright")
    install(SOURCES / "install-platform-service", LIB / "install-platform-service", executable=True)
    install(SOURCES / "org.notmyfault.platform.install.policy", "usr/share/polkit-1/actions/org.notmyfault.platform.install.policy")
    install(SERVICE / "platform_service.py", LIB / "platform_service.py")
    for name in ("notmyfault-platform.socket", "notmyfault-platform@.service"):
        install(SERVICE / name, UNIT / name)


def main():
    parser = argparse.ArgumentParser(description="构建 Ubuntu 26.04 amd64 的 NotmyFault 安装包。")
    signing = parser.add_mutually_exclusive_group(required=True)
    signing.add_argument("--development-key", action="store_true")
    signing.add_argument("--signing-key", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "agent_files/linux-deb")
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or not PYTHON.is_file():
        raise BuildError("构建需要 Ubuntu 26.04 上的 /usr/bin/python3.14。")
    release = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines() if "=" in line)
    if (release.get("ID") != "ubuntu" or release.get("VERSION_ID", "").strip('"') != "26.04"
            or subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip() != "amd64"
            or sys.version_info[:2] != (3, 14)):
        raise BuildError("构建需要 Ubuntu 26.04 amd64 和 Python 3.14。")
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        raise BuildError("构建需要 Node.js 和 npm。")
    version = deb_version(version_string(), args.development_key)
    key = args.signing_key.expanduser().resolve(strict=True) if args.signing_key else None
    output = args.output.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    artifact = output / f"notmyfault_{version}_amd64.deb"
    with tempfile.TemporaryDirectory(prefix="linux-deb-", dir=output) as directory:
        work = Path(directory)
        runner = Runner(work, output / "build.log")
        runner.environment["PIP_CACHE_DIR"] = os.path.expanduser("~/.cache/pip")
        runner.environment["npm_config_cache"] = os.path.expanduser("~/.npm")
        package = work / "package"
        app = package / LIB / "app"
        runtime = package / LIB / "venv"
        prepare_app(app)
        prepare_frontend(app, runner, node, npm)
        runner.run([PYTHON, "-I", "-m", "venv", "--without-pip", "--symlinks", runtime])
        dependencies = runtime / "lib/python3.14/site-packages"
        runner.run([sys.executable, "-m", "pip", "install", "--no-input", "--prefer-binary",
                    "--no-compile", "--target", dependencies, "-r", ROOT / "requirements.txt"])
        console_scripts = dependencies / "bin"
        if console_scripts.is_dir():
            shutil.rmtree(console_scripts)
        python = runtime / "bin/python3.14"
        runner.run([python, "-I", "-c", "import fastapi, uvicorn, cryptography, webview; "
                    "from PyQt6 import QtWebEngineCore"], app)
        sign(app, runner, python, key)
        install_files(package, version, args.development_key)
        temporary = work / artifact.name
        runner.run(["dpkg-deb", "--build", "--root-owner-group", package, temporary])
        temporary.replace(artifact)
    print(f"安装包已生成：{artifact}")


if __name__ == "__main__":
    try:
        main()
    except (BuildError, OSError, subprocess.CalledProcessError, ValueError) as error:
        raise SystemExit(f"构建失败：{error}") from None

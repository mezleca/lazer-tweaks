#!/usr/bin/env python3

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

SOURCE = Path(__file__).resolve()
RESOURCES = SOURCE.parent / "resources"
DATA_HOME = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
DATA_DIR = DATA_HOME / "lazertweaks"
BIN_DIR = Path(os.environ.get("BINDIR") or Path.home() / ".local/bin")
COMMAND = BIN_DIR / "lazer-tweaks"
APPIMAGE = DATA_DIR / "osu.AppImage"
CONFIG = DATA_DIR / "config.cfg"
GAME_SETTINGS = DATA_HOME / "osu/game.ini"
DESKTOP = DATA_HOME / "applications/lazertweaks.desktop"
GITHUB_API = "https://api.github.com/repos/ppy/osu/releases"
RELEASE_CHECK_TIMEOUT = 30
DOWNLOAD_CHUNK = 1024 * 1024
BASS_WORKAROUND_REVISION = "37c3e328c8cc7a018234ec78982ea12d3712096a"
BASS_WORKAROUND_LIBRARIES = ("libbass.so", "libbass_fx.so", "libbassmix.so")

def message(text: str) -> None:
    print(f"[lazer-tweaks] {text}", flush=True)

def open_url(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "lazer-tweaks"})
    return urllib.request.urlopen(request, timeout=60)

def download(asset: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DATA_DIR) as directory:
        temporary = Path(directory) / "osu.AppImage"
        digest = hashlib.sha256()
        with open_url(asset["browser_download_url"]) as response, temporary.open("wb") as output:
            while chunk := response.read(DOWNLOAD_CHUNK):
                output.write(chunk)
                digest.update(chunk)

        if temporary.stat().st_size != asset["size"] or f"sha256:{digest.hexdigest()}" != asset["digest"]:
            raise ValueError("AppImage integrity check failed. The current file was kept.")

        temporary.chmod(0o755)
        if APPIMAGE.exists():
            shutil.copy2(APPIMAGE, APPIMAGE.with_suffix(".AppImage.bak"))

        temporary.replace(APPIMAGE)

def detect_channel() -> str:
    if GAME_SETTINGS.exists():
        for line in GAME_SETTINGS.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "ReleaseStream":
                channel = value.strip().lower()
                if channel in ("tachyon", "lazer"):
                    return channel

    raise ValueError("Could not detect the release channel. Use 'repair tachyon' or 'repair normal'.")

def set_channel(channel: str) -> None:
    if not GAME_SETTINGS.exists():
        return

    settings = GAME_SETTINGS.resolve()
    with settings.open(encoding="utf-8", newline="") as source:
        contents = source.read()

    release_stream = f"ReleaseStream = {channel.title()}"
    updated, count = re.subn(
        r"^(\ufeff?)[ \t]*ReleaseStream[ \t]*=[^\r\n]*",
        rf"\g<1>{release_stream}",
        contents,
        flags=re.MULTILINE,
    )
    if not count:
        newline = "\r\n" if "\r\n" in contents else "\n"
        separator = newline if contents and not contents.endswith("\n") else ""
        updated = contents + separator + release_stream + newline

    with tempfile.TemporaryDirectory(dir=settings.parent) as directory:
        temporary = Path(directory) / settings.name
        temporary.write_text(updated, encoding="utf-8")
        shutil.copymode(settings, temporary)
        temporary.replace(settings)

def release_check_timed_out(_signum, _frame) -> None:
    raise TimeoutError(f"Release check timed out after {RELEASE_CHECK_TIMEOUT} seconds.")

def download_osu(channel: str, *, skip_current: bool = False) -> None:
    message(f"Checking for the latest {channel} release...")
    previous_handler = signal.signal(signal.SIGALRM, release_check_timed_out)
    try:
        signal.alarm(RELEASE_CHECK_TIMEOUT)
        with open_url(f"{GITHUB_API}?per_page=100") as response:
            releases = json.load(response)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)

    for release in releases:
        if release["draft"] or not release["tag_name"].endswith(f"-{channel}"):
            continue

        for asset in release["assets"]:
            if asset["name"] != "osu.AppImage":
                continue

            current = False
            if skip_current and APPIMAGE.is_file() and APPIMAGE.stat().st_size == asset["size"]:
                with APPIMAGE.open("rb") as image:
                    digest = hashlib.file_digest(image, "sha256").hexdigest()
                current = f"sha256:{digest}" == asset["digest"]

            if current:
                message(f"osu! {release['tag_name']} is already installed.")
            else:
                message(f"Downloading osu! {release['tag_name']}...")
                download(asset)
            set_channel(channel)
            return

    raise ValueError(f"Could not find a {channel} AppImage.")

def install_link() -> None:
    BIN_DIR.mkdir(parents=True, exist_ok=True)

    if COMMAND.is_symlink():
        if COMMAND.resolve() == SOURCE:
            return
        COMMAND.unlink()
    elif COMMAND.exists():
        raise ValueError(f"{COMMAND} already exists and is not a symlink.")

    SOURCE.chmod(SOURCE.stat().st_mode | 0o111)
    COMMAND.symlink_to(SOURCE)

def install(channel: str | None) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if channel or not APPIMAGE.exists():
        download_osu(channel or "lazer")

    for name in ("config.cfg", "osu.png"):
        target = DATA_DIR / name
        if not target.exists():
            shutil.copy2(RESOURCES / name, target)

    install_link()
    DESKTOP.parent.mkdir(parents=True, exist_ok=True)

    desktop = (RESOURCES / "lazer-tweaks.desktop").read_text()

    # resolve desktop file
    DESKTOP.write_text(desktop.replace("@COMMAND@", str(COMMAND)).replace("@ICON@", str(DATA_DIR / "osu.png")))
    message("Installed.")

def read_config() -> dict[str, str]:
    env = os.environ.copy()

    # setup default environment
    env["XDG_DATA_HOME"] = str(DATA_HOME)
    env["BINDIR"] = str(BIN_DIR)
    env.setdefault("EDITOR", "nano")
    env.setdefault("SDL_VIDEO_DOUBLE_BUFFER", "1")

    if env.get("XDG_SESSION_TYPE") == "wayland" or env.get("WAYLAND_DISPLAY"):
        env.setdefault("SDL_VIDEODRIVER", "wayland")

    if CONFIG.exists():
        result = subprocess.run(
            ["bash", "-c", 'set -a; source "$1" >/dev/null && env -0', "bash", str(CONFIG)],
            env=env, capture_output=True, check=False
        )
        if result.returncode:
            raise ValueError(f"Could not load {CONFIG}: {os.fsdecode(result.stderr).strip()}")

        env.clear()

        # override environment with the user's defined one
        for entry in result.stdout.split(b"\0"):
            key, separator, value = entry.partition(b"=")
            if separator:
                env[os.fsdecode(key)] = os.fsdecode(value)

    return env

def bass_workaround_app() -> Path:
    if os.uname().machine != "x86_64":
        raise ValueError("ENABLE_BASS_WORKAROUND is only supported on Linux x86_64.")

    with APPIMAGE.open("rb") as image:
        digest = hashlib.file_digest(image, "sha256").hexdigest()
        cache = DATA_DIR / f"bass-workaround-{BASS_WORKAROUND_REVISION}-{digest}"
        if not cache.exists():
            message("Preparing osu!lazer with the BASS 2.4.17.48 workaround...")
            with tempfile.TemporaryDirectory(dir=DATA_DIR) as directory:
                subprocess.run(
                    [f"/proc/self/fd/{image.fileno()}", "--appimage-extract"],
                    cwd=directory,
                    pass_fds=(image.fileno(),),
                    stdout=subprocess.DEVNULL,
                    check=True,
                )
                extracted = Path(directory) / "squashfs-root"
                native = extracted / "usr/bin"
                if not (extracted / "AppRun").is_file() or not all((native / name).is_file() for name in BASS_WORKAROUND_LIBRARIES):
                    raise ValueError("Could not locate the bundled BASS libraries in the AppImage.")

                url = (
                    f"https://raw.githubusercontent.com/ppy/osu-framework/{BASS_WORKAROUND_REVISION}"
                    "/osu.Framework.NativeLibs/runtimes/linux-x64/native"
                )
                for name in BASS_WORKAROUND_LIBRARIES:
                    with open_url(f"{url}/{name}") as response, (native / name).open("wb") as library:
                        shutil.copyfileobj(response, library)

                try:
                    extracted.rename(cache)
                except OSError:
                    if not (cache / "AppRun").is_file():
                        raise

    return cache / "AppRun"

def update_wrapper() -> None:
    subprocess.run(["git", "-C", str(SOURCE.parent), "pull", "--ff-only"], check=True)

def update(channel: str | None, *, skip_wrapper: bool) -> None:
    running = subprocess.run(["pgrep", "-x", "osu!"], stdout=subprocess.DEVNULL)
    if running.returncode == 0:
        raise ValueError("close osu bruh")
    if running.returncode != 1:
        running.check_returncode()

    if not skip_wrapper:
        update_wrapper()
        # rerun with the updated launcher without pulling again
        command = [sys.executable, str(SOURCE), "update", "--skip-wrapper"]
        if channel:
            command.append(channel)
        os.execv(command[0], command)

    env = read_config()
    download_osu("lazer" if channel == "normal" else channel or detect_channel(), skip_current=True)
    current_cache = bass_workaround_app().parent if env.get("ENABLE_BASS_WORKAROUND") == "1" else None

    for cache in DATA_DIR.glob("bass-workaround-*"):
        if not re.fullmatch(r"bass-workaround-[0-9a-f]{40}-[0-9a-f]{64}", cache.name):
            continue
        if cache != current_cache and not cache.is_symlink() and cache.is_dir():
            shutil.rmtree(cache)

def launch(arguments: list[str]) -> None:
    if not APPIMAGE.exists():
        install(None)
    else:
        install_link()

    env = read_config()

    app = APPIMAGE
    if env.get("ENABLE_BASS_WORKAROUND") == "1":
        app = bass_workaround_app()

    command = shlex.split(env.get("PRE_LAUNCH_ARGS", "")) + [str(app)] + arguments
    message("Launching osu!lazer...")
    os.execvpe(command[0], command, env)

def remove() -> None:
    if input(f"Remove {DATA_DIR} and {COMMAND}? (y/N): ").lower() != "y":
        message("Cancelled.")
        return

    if COMMAND.exists() and not COMMAND.is_symlink():
        raise ValueError(f"{COMMAND} is not a symlink. Refusing to remove it.")

    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    COMMAND.unlink(missing_ok=True)
    DESKTOP.unlink(missing_ok=True)
    message("Removed lazer-tweaks.")

def main() -> None:
    parser = argparse.ArgumentParser(description="Install, launch and repair osu!lazer.")
    commands = parser.add_subparsers(dest="action")
    channel_actions = ("install", "repair", "update")
    other_actions = ("config", "update-wrapper", "remove")

    for action in channel_actions:
        command = commands.add_parser(action)
        command.add_argument("channel", choices=("normal", "tachyon"), nargs="?")
        if action == "update":
            command.add_argument("--skip-wrapper", action="store_true", help="Skip updating lazer-tweaks itself.")
    for action in other_actions:
        commands.add_parser(action)

    arguments = sys.argv[1:]
    if arguments[:1] == ["--install"]:
        parser.error("Use 'install normal' or 'install tachyon'.")

    if arguments and arguments[0] in ("--repair", "--config", "--update", "--remove"):
        arguments[0] = arguments[0].removeprefix("--")
        if arguments[0] == "repair" and arguments[1:] in (["--normal"], ["--tachyon"]):
            arguments[1] = arguments[1].removeprefix("--")

    if not arguments or arguments[0] not in (*channel_actions, *other_actions, "-h", "--help"):
        if arguments[:1] == ["--"]:
            arguments = arguments[1:]
        launch(arguments)
        return

    args = parser.parse_args(arguments)

    if args.action in ("install", "repair"):
        channel = "lazer" if args.channel == "normal" else args.channel
        if args.action == "install":
            install(channel)
        else:
            download_osu(channel or detect_channel())
            message("Repaired.")
    elif args.action == "config":
        env = read_config()
        command = shlex.split(env["EDITOR"]) + [str(CONFIG)]
        os.execvpe(command[0], command, env)
    elif args.action == "update":
        update(args.channel, skip_wrapper=args.skip_wrapper)
    elif args.action == "update-wrapper":
        update_wrapper()
    elif args.action == "remove":
        remove()

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[lazer-tweaks] Error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)

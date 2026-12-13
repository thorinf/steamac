#!/usr/bin/python3
"""Stage a single GPTK tool without editing the game or stock Proton."""

from pathlib import Path
import runpy
import shlex
import shutil
import sys
import tempfile
import uuid


TOOL = "steamac_d3dmetal_test"
PROTON = "Proton 11.0 (ARM64)"
SOURCE = "/usr/lib/steamac/steam-dxmt-tool"
MARKER = ".steamac-d3dmetal-test"
DXVK = Path("files/lib/wine/dxvk/aarch64-windows")
VKD3D = Path("files/lib/wine/vkd3d-proton/aarch64-windows")
# Proton copies API providers from its own directories when it prepares a prefix.
OVERLAYS = {
    **{dll: DXVK / dll for dll in ("d3d9.dll", "d3d10core.dll", "d3d11.dll", "dxgi.dll")},
    "d3d12.dll": VKD3D / "d3d12.dll",
}
DRIVER = ("steamac-gptk.dll", "vulkan-1.dll", "vulkan_dzn.dll", "DXIL.dll", "dzn_icd.json",
          "d3d10.dll", "d3d10_1.dll", "gptk-dxgi.dll", "gptk-d3d11.dll")

RUN = r"""#!/bin/sh
set -eu
here=${0%/*}
# A previous boot's tool may still be selected in Steam even if staging failed.
if [ "$(cat @BOOT_FILE@ 2>/dev/null)" != "@BOOT_ID@" ]; then
    exec @STOCK@ "$@"
fi
# Preserve existing saves. Prefer the original direct prefix when both exist.
base=${STEAM_COMPAT_DATA_PATH:?}
export STEAM_COMPAT_DATA_PATH="$base-steamac-d3dmetal"
for old in "$base-steamac-dozen" "$base-steamac-dozen32"; do
    if [ ! -d "$STEAM_COMPAT_DATA_PATH" ] && [ -d "$old" ]; then
        export STEAM_COMPAT_DATA_PATH="$old"
    fi
done
export WINEDLLPATH="$here/transport${WINEDLLPATH:+:$WINEDLLPATH}"
export WINEDLLOVERRIDES="${WINEDLLOVERRIDES:+$WINEDLLOVERRIDES;}d3d9,d3d10,d3d10_1,d3d10core,d3d11,dxgi,d3d12,vulkan-1=n;nptunix=b;winevulkan,dxcore="
export STEAMAC_DOZEN_HWND=1
system32=$STEAM_COMPAT_DATA_PATH/pfx/drive_c/windows/system32
mkdir -p "$STEAM_COMPAT_DATA_PATH"
# Proton can remove untracked DLLs when rebuilding a prefix after an update.
marker=$STEAM_COMPAT_DATA_PATH/.dozen-registered
refresh=0
want=$(grep -m1 '^CURRENT_PREFIX_VERSION=' "$here/proton" | cut -d'"' -f2)
have=$(cat "$STEAM_COMPAT_DATA_PATH/version" 2>/dev/null || :)
if [ ! -d "$system32" ] || [ -z "$want" ] || [ "$have" != "$want" ]; then
    # Proton updates the version before registration. Retry after an interrupted upgrade.
    rm -f "$marker"
    "$here/proton" getcompatpath / >/dev/null
    refresh=1
fi
# Repeated Proton verbs normally see identical DLLs. Check both sides in one
# metadata pass. A missing file, symlink or changed inode time forces a recheck.
driver_current() {
    for src in "$@"; do
        set -- "$@" "$dest/${src##*/}"
    done
    changed=$(find "$@" -prune \
        \( ! -type f -o -cnewer "$stamp" -o -newer "$stamp" \) -print 2>/dev/null) || return 1
    [ -z "$changed" ]
}
install_driver() {
    dest=$1
    shift
    stamp=$STEAM_COMPAT_DATA_PATH/.gptk-checked-${dest##*/}
    if [ "$refresh" = 0 ] && [ -f "$stamp" ] && driver_current "$@"; then
        return 0
    fi
    for src in "$@"; do
        target=$dest/${src##*/}
        if [ -L "$target" ] || ! cmp -s "$src" "$target"; then
            entry=$(mktemp "$dest/.steamac.XXXXXX")
            install -m 644 "$src" "$entry"
            mv -f "$entry" "$target"
        fi
    done
    mv -f "$(mktemp "$stamp.XXXXXX")" "$stamp"
}
install_driver "$system32" "$here/driver/x86_64-windows/"* "$here/transport/x86_64-windows/nptunix.dll"
install_driver "${system32%/*}/syswow64" "$here/driver/i386-windows/"* "$here/transport/i386-windows/nptunix.dll"
# The Windows loader can ignore VK_DRIVER_FILES for elevated Wine processes.
if ! cmp -s "$system32/register-dozen.bat" "$marker"; then
    "$here/proton" runinprefix cmd.exe /d /c C:\\windows\\system32\\register-dozen.bat
    cp "$system32/register-dozen.bat" "$marker"
fi
exec "$here/proton" "$@"
"""


def payload_files(payload, *, probes=False):
    """Files required before booting a VM on the user's disk."""
    yield payload / "register.bat"
    yield payload / "aarch64-unix/nptunix.so"
    for arch in ("i386-windows", "x86_64-windows"):
        for name in (*OVERLAYS, *DRIVER, "nptunix.dll"):
            yield payload / arch / name
        if probes:
            for probe in ("probe.exe", "d3d9.exe", "d3d11.exe"):
                yield payload / arch / probe
    if probes:
        for api in ("d3d10", "d3d12"):
            yield payload / f"{api}.exe"


def stage_tool(steam, payload, dxmt, *, scratch_root=None,
               boot_file=Path("/proc/sys/kernel/random/boot_id")):
    stock = (steam / "steamapps/common" / PROTON).resolve()
    # The tool relies on Proton resolving DLLs relative to the staged entry point.
    if dxmt["ARGV0_BASE"] not in (stock / "proton").read_text():
        raise ValueError(f"Proton does not take its directory from argv[0]: {stock}")
    command = dxmt["COMMANDLINE"]
    manifest = (stock / "toolmanifest.vdf").read_text()
    if manifest.count(command) != 1 or not (stock / "files/bin-arm64/wine").is_file():
        raise ValueError("unsupported SteamOS Proton 11 layout")

    overlays = {}
    for dll, target in OVERLAYS.items():
        overlays[target] = payload / "x86_64-windows" / dll
        overlays[target.parent.with_name("i386-windows") / dll] = payload / "i386-windows" / dll
    destination = steam / "compatibilitytools.d/steamac-d3dmetal-test"
    if scratch_root is not None:
        destination = scratch_root / "bundle"
    if destination.is_symlink() or (destination.exists() and not (destination / MARKER).is_file()):
        raise ValueError(f"refusing to replace an unmanaged tool at {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    private_dirs = {parent for path in overlays for parent in path.parents}
    private_files = dxmt["SKIP"] | {"run", "transport", "driver"}
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".d3dmetal-stage-") as folder:
        scratch = Path(folder)
        bundle = scratch / "bundle"
        tool = bundle / "tool"
        bundle.mkdir()
        for relative in sorted(private_dirs, key=lambda path: (len(path.parts), path)):
            (tool / relative).mkdir()
            for entry in (stock / relative).iterdir():
                if relative / entry.name in private_dirs or relative / entry.name in overlays:
                    continue
                if relative == Path(".") and entry.name in private_files:
                    continue
                (tool / relative / entry.name).symlink_to(entry)

        for target, source in overlays.items():
            shutil.copyfile(source, tool / target)
        for arch in ("x86_64-windows", "i386-windows"):
            driver = tool / "driver" / arch
            driver.mkdir(parents=True)
            for dll in DRIVER:
                shutil.copyfile(payload / arch / dll, driver / dll)
        register = tool / "driver/x86_64-windows/register-dozen.bat"
        with register.open("w", newline="\r\n") as batch:
            batch.write((payload / "register.bat").read_text())
        for arch in ("x86_64-windows", "i386-windows", "aarch64-windows", "aarch64-unix"):
            dll = "nptunix.so" if arch == "aarch64-unix" else "nptunix.dll"
            source = "x86_64-windows" if arch == "aarch64-windows" else arch
            target = tool / "transport" / arch / dll
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(payload / source / dll, target)
        dxmt["apply_fixups"](stock, tool)

        launcher = tool / "run"
        boot_id = uuid.UUID(boot_file.read_text().strip())
        launcher.write_text(RUN.replace("@BOOT_ID@", str(boot_id))
                            .replace("@BOOT_FILE@", shlex.quote(str(boot_file)))
                            .replace("@STOCK@", shlex.quote(str(stock / "proton"))))
        launcher.chmod(0o755)
        (tool / "toolmanifest.vdf").write_text(manifest.replace(command, '"/run %verb%"'))
        (bundle / "compatibilitytool.vdf").write_text(
            '"compatibilitytools" { "compat_tools" { "' + TOOL + '" {\n'
            '"install_path" "tool"\n"display_name" "Game Porting Toolkit (GPTK)"\n'
            '"from_oslist" "windows"\n"to_oslist" "linux"\n} } }\n'
        )
        (bundle / MARKER).touch()
        previous = scratch / "previous"
        if destination.exists():
            destination.rename(previous)
        try:
            bundle.rename(destination)
        except OSError:
            if previous.exists():
                previous.rename(destination)
            raise
    # Retire only our old menu entries after the complete replacement is live.
    # Leave their prefixes and files intact, including any unmanaged lookalikes.
    if scratch_root is None:
        for old, marker in (("steamac-dozen-test", MARKER), ("steamac-dozen32-test", ".steamac-dozen32-test")):
            legacy = destination.parent / old
            manifest = legacy / "compatibilitytool.vdf"
            if legacy.is_symlink() or not (legacy / marker).is_file() or manifest.is_symlink():
                continue
            if manifest.is_file():
                manifest.rename(legacy / "compatibilitytool.vdf.disabled")
    return destination


if __name__ == "__main__":
    steam = Path.home() / ".local/share/Steam"
    if len(sys.argv) not in (2, 3):
        raise SystemExit("usage: stage-d3dmetal-tool.py PAYLOAD [SCRATCH]")
    scratch = Path(sys.argv[2]) if len(sys.argv) == 3 else None
    print(stage_tool(steam, Path(sys.argv[1]), runpy.run_path(SOURCE), scratch_root=scratch))

"""Build a windowed Windows bundle, plus an offline installer and ZIP."""

import argparse
from hashlib import sha256
from importlib import metadata
from pathlib import Path
from shutil import copy2, make_archive
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import __version__
from config.material_templates import BUNDLED_TEMPLATES


RUNTIME_PACKAGES = (
    "PySide6-Essentials", "shiboken6", "pypdfium2", "pdfplumber", "pdfminer.six",
    "Pillow", "openpyxl", "et-xmlfile", "cryptography", "cffi", "charset-normalizer", "pycparser",
)


def collect_notices(bundle):
    licenses = bundle / "licenses"
    licenses.mkdir()
    for notice in (ROOT / "installer" / "licenses").glob("*.txt"):
        copy2(notice, licenses)
    versions = [
        f"Python {sys.version.split()[0]} — https://www.python.org/downloads/",
        "Qt source — https://code.qt.io/cgit/qt/",
        "Qt for Python source — https://code.qt.io/cgit/pyside/pyside-setup.git/",
    ]
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if python_license.is_file():
        copy2(python_license, licenses / "Python-LICENSE.txt")
    for name in RUNTIME_PACKAGES:
        distribution = metadata.distribution(name)
        versions.append(f"{name} {distribution.version} — https://pypi.org/project/{name}/")
        for entry in distribution.files or ():
            if "licenses" in entry.parts or entry.name.upper().startswith(("LICENSE", "NOTICE", "COPYING")):
                target = licenses / name / entry.name
                target.parent.mkdir(exist_ok=True)
                copy2(distribution.locate_file(entry), target)
    (licenses / "components.txt").write_text("\n".join(versions)+"\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inno", type=Path, required=True, help="Path to ISCC.exe")
    parser.add_argument("--chinese-language", type=Path, required=True, help="Path to ChineseSimplified.isl")
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / __version__)
    args = parser.parse_args()
    if sys.platform != "win32" or struct.calcsize("P") != 8:
        raise SystemExit("A 64-bit Windows Python build environment is required.")
    for digest, name in BUNDLED_TEMPLATES.values():
        asset = ROOT / "assets" / "bundled_templates" / name
        if sha256(asset.read_bytes()).hexdigest() != digest:
            raise SystemExit(f"Bundled template checksum mismatch: {name}")

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    asset_name = f"Reimbursement-Assistant-{__version__}-windows-x64"
    icon = ROOT / "assets" / "reimbursement.ico"
    with TemporaryDirectory(prefix="reimbursement-release-") as temp:
        build = Path(temp)
        version_info = build / "version.txt"
        version = tuple(map(int, __version__.split("."))) + (0,)
        version_info.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={version}, prodvers={version}, mask=0x3F, flags=0,
                    OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('080404B0', [
    StringStruct('FileDescription', '报销助手'),
    StringStruct('ProductName', '报销助手'),
    StringStruct('FileVersion', '{__version__}'),
    StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])])""", encoding="utf-8")
        command = [
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--windowed",
            "--name", "报销助手", "--icon", str(icon), "--version-file", str(version_info),
            "--paths", str(ROOT), "--distpath", str(build / "app"),
            "--workpath", str(build / "work"), "--specpath", str(build),
            "--add-data", f"{icon}:assets",
            "--add-data", f"{ROOT / 'assets' / 'bundled_templates'}:assets/bundled_templates",
            "--add-data", f"{ROOT / 'services' / 'fill_desktop_word.ps1'}:services",
            "--add-data", f"{ROOT / 'word_summary_cells.ps1'}:.",
            str(ROOT / "installer" / "desktop_entry.py"),
        ]
        subprocess.run(command, cwd=ROOT, check=True)
        bundle = build / "app" / "报销助手"
        copy2(ROOT / "installer" / "使用说明.txt", bundle)
        copy2(ROOT / "LICENSE", bundle / "LICENSE.txt")
        collect_notices(bundle)
        subprocess.run([
            str(args.inno.resolve(strict=True)), f"/DAppVersion={__version__}", f"/DAppIcon={icon}",
            f"/DReleaseDir={output}", f"/DBundleDir={bundle}",
            f"/DOutputBaseName={asset_name}-setup",
            f"/DChineseLanguage={args.chinese_language.resolve(strict=True)}",
            str(ROOT / "installer" / "windows.iss"),
        ], check=True)
        make_archive(str(output / f"{asset_name}-portable"), "zip", bundle.parent, bundle.name)

    artifacts = (output / f"{asset_name}-setup.exe", output / f"{asset_name}-portable.zip")
    (output / "SHA256.txt").write_text("".join(f"{sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in artifacts),
                                     encoding="utf-8")


if __name__ == "__main__":
    main()

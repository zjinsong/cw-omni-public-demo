"""Build the forwarder package. No AWS API calls."""
from pathlib import Path
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
PKG = BUILD / "package"

def main():
    PKG.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade",
                    "--target", str(PKG), "boto3==1.44.13"], check=True)
    archive = BUILD / "forwarder.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
        for file in sorted(PKG.rglob("*")):
            if file.is_file() and "__pycache__" not in file.parts and file.suffix != ".pyc":
                output.write(file, file.relative_to(PKG).as_posix())
        output.write(ROOT / "lambda" / "handler.py", "handler.py")
    print(archive)

if __name__ == "__main__":
    main()

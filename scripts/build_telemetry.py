"""Package the telemetry Lambda with the required STS SDK."""
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

root=Path(__file__).resolve().parents[1]
package=root/'build/telemetry-pkg'
package.mkdir(parents=True,exist_ok=True)
subprocess.run([sys.executable,'-m','pip','install','--upgrade','--target',str(package),'boto3==1.44.13'],check=True)
for name in ['telemetry.py','telemetry-policy.json']:
    shutil.copy2(root/'lambda'/name,package/name)
out=root/'build/telemetry.zip'
with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
    for p in package.rglob('*'):
        if p.is_file() and '__pycache__' not in p.parts:
            z.write(p,p.relative_to(package))
print(out)

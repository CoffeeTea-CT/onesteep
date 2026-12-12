"""部署原生iCloud桥接工具；失败时保留已有版本。"""
import hashlib
import platform
from pathlib import Path
import subprocess
import tempfile


def build(destination):
    source=Path(__file__).resolve().parent/'runner/cloud_bridge.swift'
    destination=Path(destination);destination.mkdir(parents=True,exist_ok=True)
    target=destination/'cloud-helper';marker=destination/'cloud-helper.sha256'
    arch = 'arm64' if platform.machine() == 'arm64' else 'x86_64'
    signature=hashlib.sha256(source.read_bytes() + arch.encode()).hexdigest()
    if target.is_file() and marker.is_file():
        parts=marker.read_text().split()
        if parts==[signature,hashlib.sha256(target.read_bytes()).hexdigest()]:return str(target)
    with tempfile.TemporaryDirectory(prefix='.cloud-build-', suffix='.nosync', dir=destination) as tmp:
        binary=Path(tmp)/'cloud-helper'
        subprocess.run(['swiftc', '-target', arch + '-apple-macosx13.0', '-module-cache-path',str(Path(tmp)/'cache'),str(source),'-o',str(binary)],check=True)
        binary.chmod(0o700);binary.replace(target)
        marker.write_text(signature+' '+hashlib.sha256(target.read_bytes()).hexdigest())
    return str(target)

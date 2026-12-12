"""有界调用原生iCloud桥接；不以请求下载成功冒充文件已就绪。"""
import json
from pathlib import Path
import subprocess
import threading
import time

from .legacy_install import default_data_dir

_recent={}
_lock=threading.Lock()


def bridge(path,operation='status',executable=None):
    if executable:
        helper = Path(executable)
    else:
        bundled = Path(__file__).resolve().parents[2] / 'cloud-helper'
        helper = bundled if bundled.is_file() else default_data_dir() / 'cloud-helper'
    if not helper.is_file():return {'error':'iCloud自动下载组件尚未安装'}
    try:
        result=subprocess.run([str(helper),operation,str(path)],capture_output=True,text=True,timeout=4)
        if result.returncode:return {'error':'iCloud状态组件执行失败'}
        value=json.loads(result.stdout)
        return value if isinstance(value,dict) else {'error':'iCloud状态响应无效'}
    except (OSError,subprocess.SubprocessError,ValueError):return {'error':'iCloud状态查询暂不可用'}


def request_download(path):
    key=str(Path(path).absolute())
    with _lock:
        current=time.monotonic()
        if key in _recent and current-_recent[key][0]<30:return _recent[key][1]
        value=bridge(path,'download')
        if len(_recent)>=512:
            oldest=min(_recent,key=lambda k:_recent[k][0]);del _recent[oldest]
        _recent[key]=(current,value)
        return value

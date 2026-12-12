"""只读采样macOS电源；不修改睡眠设置、不保持系统唤醒。"""
import re
import subprocess
import threading
import time

from .util import now


def read_power():
    result=subprocess.run(['/usr/bin/pmset','-g','batt'],capture_output=True,text=True,timeout=2)
    if result.returncode:raise RuntimeError('电源状态读取失败')
    return result.stdout


def parse_power(text):
    if "'Battery Power'" in text:source='battery'
    elif "'AC Power'" in text:source='ac'
    else:raise ValueError('无法识别本机电源状态')
    match=re.search(r'\b(\d{1,3})%;',text)
    percent=int(match.group(1)) if match else None
    if percent is not None and not 0<=percent<=100:raise ValueError('电量读数无效')
    if source == 'battery' and percent is None:
        raise ValueError('无法读取电池百分比')
    return {'known':True,'source':source,'percent':percent,
            'low_battery':source == 'battery' and percent <= 15}


class PowerMonitor:
    def __init__(self,provider=read_power,clock=time.monotonic):
        self.provider,self.clock=provider,clock
        self.lock=threading.Lock();self.last=float('-inf')
        self.value={'known':False,'source':'unknown','percent':None,'reason':'电源状态尚未核对'}

    def refresh(self):
        with self.lock:
            if self.clock()-self.last<30:return dict(self.value)
            self.last=self.clock()
            try:
                self.value=parse_power(self.provider())
                self.value['reason']='电量不高于15%，暂缓派发' if self.value['low_battery'] else '电量允许派发任务'
            except (OSError,subprocess.SubprocessError,ValueError,RuntimeError):
                self.value={'known':False,'source':'unknown','percent':None,'reason':'无法核对电源状态，暂不启动新后台任务'}
            self.value['sampled_at']=now()
            return dict(self.value)

    def state(self):
        with self.lock:return dict(self.value)

import tempfile
import unittest
from pathlib import Path

from runner.engine import Engine
from runner.power import PowerMonitor,parse_power
from runner.server import App
from runner.store import Store
from runner.sync import Sync,device_identity
from runner.util import RunnerError,digest,uid


class PowerTests(unittest.TestCase):
    def test_sampling_is_cached_and_unrecognized_source_is_not_treated_as_ac(self):
        clock=[0];source=["Now drawing from 'Battery Power'\n -InternalBattery-0 14%; discharging;"];calls=[]
        def read():calls.append(1);return source[0]
        monitor=PowerMonitor(read,lambda:clock[0])
        self.assertEqual(monitor.refresh()['percent'],14)
        source[0]="Now drawing from 'AC Power'"
        self.assertEqual(monitor.refresh()['source'],'battery')
        clock[0]=31
        self.assertEqual(monitor.refresh()['source'],'ac')
        source[0]='invalid output';clock[0]=62
        self.assertFalse(monitor.refresh()['known'])
        self.assertEqual(len(calls),3)

    def test_low_battery_threshold(self):
        for source, percent, blocked in [('Battery',15,True),('Battery',16,False),('AC',10,False)]:
            with self.subTest(source=source, percent=percent):
                monitor = PowerMonitor(lambda: f"Now drawing from '{source} Power'\n {percent}%;")
                self.assertEqual(monitor.refresh()['low_battery'], blocked)

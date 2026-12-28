"""Synthetic camera for host tests of the real Workflow and Kit lifecycle."""

import threading
import time
from types import SimpleNamespace

import numpy as np


class Camera:
    def __init__(self, **kwargs):
        self.closed = threading.Event()

    def frames(self):
        while not self.closed.wait(0.02):
            yield SimpleNamespace(data=np.zeros((12, 16, 3), np.uint8), pts=time.monotonic())

    def cancel(self):
        self.closed.set()

    close = cancel

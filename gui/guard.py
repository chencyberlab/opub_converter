"""
Runs one engine process for opub_gui.py and ends it, with everything it started, as soon as the GUI goes away.

The GUI holds the other end of our stdin. The operating system closes that pipe however the GUI ends (Ctrl+C, closed
terminal, crash, kill -9, Task Manager), so no Node or Chrome process can be left behind on any platform.
"""
import os
import signal
import subprocess
import sys
import threading


def end_everything_when_gui_is_gone(child):
    while os.read(0, 1):
        pass
    if os.name == 'nt':
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(child.pid)], capture_output=True)
        os._exit(1)
    os.killpg(os.getpgrp(), signal.SIGKILL)  # the GUI starts us in our own group: us, Node, Chrome


if __name__ == '__main__':
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL)
    threading.Thread(target=end_everything_when_gui_is_gone, args=(child,), daemon=True).start()
    os._exit(child.wait())

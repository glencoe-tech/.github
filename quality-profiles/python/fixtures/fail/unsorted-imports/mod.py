import sys
import os


def cwd() -> str:
    return os.getcwd() + sys.platform

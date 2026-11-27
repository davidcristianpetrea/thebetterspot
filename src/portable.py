#!/usr/bin/env python3
import os

os.environ["PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION"] = "python"

from onthespot.gui import main

if __name__ == '__main__':
    main()

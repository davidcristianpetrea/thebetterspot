"""Entry point for python -m onthespot"""
import os
import sys

# Ensure protobuf python implementation is set for librespot compatibility
os.environ['PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION'] = 'python'

def main():
    if len(sys.argv) > 1 and sys.argv[1] in ('--cli', '-c', 'cli'):
        sys.argv.pop(1)
        from .cli import main as cli_main
        cli_main()
    elif len(sys.argv) > 1 and sys.argv[1] in ('--web', '-w', 'web'):
        sys.argv.pop(1)
        from .web import main as web_main
        web_main()
    else:
        from .gui import main as gui_main
        gui_main()

if __name__ == '__main__':
    main()

import os

# Must be set before google.protobuf / librespot is imported anywhere
os.environ["PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION"] = "python"

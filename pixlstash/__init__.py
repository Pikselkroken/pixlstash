# pixlstash package init
import os

# ONNX Runtime reports its use to Microsoft unless this is set before it is
# first imported. Every way to start PixlStash imports this package first, and
# the processes it starts inherit the value. See docs/backend_architecture.md
# §23.6.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")

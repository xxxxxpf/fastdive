"""FastDive: clean, ultra-low-latency desktop agent on Bailian Qwen3.8-Omni-Flash-Realtime."""

from .actuator import Actuator, DryRunActuator, make_actuator
from .config import Config
from .dsl import Action, StreamDSLParser, match_instant
from .engine import FastDiveEngine, TaskResult
from .screen import CapturedFrame, ChangeGate, MssScreen
from .speaker import CloudSpeaker, NullSpeaker, Speaker
from .wire import RealtimeWire, open_wire

__all__ = [
    "Action",
    "Actuator",
    "CapturedFrame",
    "ChangeGate",
    "CloudSpeaker",
    "Config",
    "DryRunActuator",
    "FastDiveEngine",
    "MssScreen",
    "NullSpeaker",
    "RealtimeWire",
    "Speaker",
    "StreamDSLParser",
    "TaskResult",
    "make_actuator",
    "match_instant",
    "open_wire",
]

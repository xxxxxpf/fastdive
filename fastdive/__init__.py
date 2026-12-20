"""FastDive: ultra-low-latency full-duplex voice desktop agent on Bailian Qwen3.8-Omni-Flash-Realtime."""

from .actuator import Actuator, DryRunActuator, make_actuator
from .config import Config
from .dsl import Action, StreamDSLParser
from .engine import FastDiveEngine
from .llm import LLMJob, StreamingLLMClient
from .screen import CapturedFrame, ChangeGate, MssScreen
from .speaker import CloudSpeaker, NullSpeaker, Speaker
from .usage import UsageTracker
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
    "LLMJob",
    "MssScreen",
    "NullSpeaker",
    "RealtimeWire",
    "Speaker",
    "StreamDSLParser",
    "StreamingLLMClient",
    "UsageTracker",
    "make_actuator",
    "open_wire",
]

"""LiteDive: cross-platform voice desktop control assistant."""

from .actuator import Actuator, DryRunActuator, make_actuator
from .config import Config
from .dsl import Action, StreamDSLParser
from .engine import LiteDiveEngine
from .llm import LLMConfig, LLMJob, StreamingLLMClient
from .screen import CapturedFrame, ChangeGate, NativeScreen
from .speaker import CloudSpeaker, LocalSpeaker, NullSpeaker, Speaker, make_speaker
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
    "LLMConfig",
    "LLMJob",
    "LocalSpeaker",
    "NativeScreen",
    "NullSpeaker",
    "RealtimeWire",
    "Speaker",
    "StreamDSLParser",
    "StreamingLLMClient",
    "UsageTracker",
    "LiteDiveEngine",
    "make_actuator",
    "make_speaker",
    "open_wire",
]

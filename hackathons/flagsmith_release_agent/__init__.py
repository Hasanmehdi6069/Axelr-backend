"""
Flagsmith Release Agent - Toggle Wars Hackathon Module
Track 02: AI Agents and Feature Flags
"""

from .flagsmith_client import FlagsmithClient, FeatureFlag
from .telemetry_simulator import TelemetrySimulator, SimulationConfig
from .approval_gate import ApprovalGate, ExperimentSummary, ApprovalDecision
from .flag_lifecycle_engine import FlagLifecycleEngine

__version__ = "1.0.0"

def health():
    return {
        "ok": True,
        "healthy": True,
        "version": __version__,
        "details": {
            "module": "flagsmith_release_agent",
            "track": "AI Agents · Feature Flags",
            "components": ["flagsmith_client", "telemetry_simulator", "approval_gate", "flag_lifecycle_engine"]
        }
    }

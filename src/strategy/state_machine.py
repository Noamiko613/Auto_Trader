from enum import Enum


class StrategyState(Enum):
    IDLE = "IDLE"
    ARMED_A = "ARMED_A"      # Breakout confirmed, waiting for PMH / PML retest
    ARMED_B = "ARMED_B"      # Breakout confirmed, VWAP crossed level, waiting for VWAP retest
    IN_POSITION = "IN_POSITION"
    COOLDOWN = "COOLDOWN"


class SetupType(Enum):
    TYPE_A = "TYPE_A"        # PM Level Retest
    TYPE_B = "TYPE_B"        # VWAP Retest
    TYPE_C = "TYPE_C"        # Continuation after an extended breakout


class TradeDirection(Enum):
    LONG = "LONG"            # Calls
    SHORT = "SHORT"          # Puts

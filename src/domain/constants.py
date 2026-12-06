"""Shared pipeline constants (T13: magic numbers collected in one place)."""
from __future__ import annotations

# --- Acquisition -----------------------------------------------------------
TARGET_FPS = 30.0          # reference grid rate in Hz
GRID_PERIOD_MS = 1000.0 / TARGET_FPS  # 33.33 ms
ARMS = (1, 2, 3, 4)

# Camera worker warm-up default (seconds of frames discarded after open so
# auto white balance / exposure converge before recording starts).
DEFAULT_WARMUP_S = 1.5

# --- Alignment -------------------------------------------------------------
# Default maximum distance to the nearest robot-state sample.
ALIGN_ERROR_THRESHOLD_MS = 15.0
CAMERA_MATCH_GAP_NS = 33_000_000
# p99 acceptance line for frame intervals: <= 2 frame periods.
MAX_INTERVAL_P99_MS = 2.0 * GRID_PERIOD_MS

# --- Episode ---------------------------------------------------------
ACTION_DIM_PER_ARM = 10      # 3 delta_pos + 6 delta_rot_6d + 1 jaw
ACTION_DIM = ACTION_DIM_PER_ARM * len(ARMS)
CHUNK_STEPS = 60             # future action chunk @ 30 Hz = 2 s
HL_INTERVAL_S = 1.0          # HL policy sample spacing
HL_WINDOW = 5                # current + 4 past frames at 1 s spacing

# Default jaw normalisation bounds (T1: global range ≈ [-55, +85]).
JAW_LO = -60.0
JAW_HI = 90.0

# arm_active_mask motion thresholds (heuristic until real task demos fix them).
MASK_POS_MM = 0.05
MASK_ROT_DEG = 0.1

# --- Calibration -----------------------------------------------------------
CALIB_BOARD = (9, 6)         # checkerboard inner corners
CALIB_SQUARE_MM = 22.5
CALIB_MIN_FRAMES = 3         # enough for cv2.calibrateCamera (recommend 15-25)
CALIB_RMS_ACCEPT_PX = 0.5

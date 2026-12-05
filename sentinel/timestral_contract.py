MODEL = "mistralai/Timestral-28M"
CHECKPOINT = "49b26409ac87b5935539a5d8ffe7f397b720db47"
RUNTIME = "a534bdbd244d64f3d9d743f46c7bf6fc330ed4ff"
WEIGHTS_SHA256 = "dfc83c6220937ce5fc6687b35a4df94cd25e28a2cfe6fb92a23dad6301b2015d"
QUANTILES = (0.1, 0.5, 0.9)
HORIZONS = {"flagged_sessions": 30, "policy_alert_rate": 15, "audit_coverage": 15}
MIN_CONTEXT, MAX_CONTEXT, MAX_BATCH = 60, 180, 32

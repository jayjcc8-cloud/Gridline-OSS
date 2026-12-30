"""Load study modules with synthetic customer keys, even on the operator workstation."""

from unittest.mock import patch

from src.modeling import hainan_focus

with patch.object(hainan_focus, "load_users", return_value={
    name: f"fixture-{i}" for i, name in enumerate(hainan_focus.NAMES)
}):
    from src.modeling import (
        hainan_ablation as hainan_ablation,
        hainan_behavior as hainan_behavior,
        hainan_cold_trial as hainan_cold_trial,
        hainan_diagnostics as hainan_diagnostics,
        hainan_forward as hainan_forward,
        hainan_hospitality as hainan_hospitality,
        hainan_hourly as hainan_hourly,
        hainan_layered as hainan_layered,
        hainan_run_hours as hainan_run_hours,
        hainan_shape_bias as hainan_shape_bias,
        hainan_shift as hainan_shift,
        hainan_site_b as hainan_site_b,
    )

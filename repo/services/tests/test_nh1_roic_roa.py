"""
test_nh1_roic_roa.py — Regression tests for N-H1.

Bug (pre-fix):
    get_key_ratios() set "roic" to fmp_m.get("roic") or finnhub_m.get("roa_ttm").
    When FMP ROIC was None, the fallback silently used Return on Assets (ROA),
    which is a fundamentally different metric. This corrupted quality-adjusted
    multiples for any company where FMP ROIC was unavailable.

Fix:
    "roic" is now fmp_m.get("roic") only — no fallback.
    "roa"  is a new separate key: fmp_m.get("roa") or finnhub_m.get("roa_ttm").

Run with:
    pytest repo/services/tests/test_nh1_roic_roa.py -v
"""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

# Load the real module directly from its file, bypassing sys.modules.
# test_dcf_safeguards.py replaces services.fundamentals_service in sys.modules
# with a MagicMock, so a normal import returns a stub after that test runs.
_fs_path = Path(__file__).resolve().parent.parent / "fundamentals_service.py"
_spec = importlib.util.spec_from_file_location("_fs_real_nh1", _fs_path)
_fs_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fs_mod)

get_key_ratios = _fs_mod.get_key_ratios
_MOD_NAME = "_fs_real_nh1"


def _call_ratios(fmp_roic=None, fmp_roa=None, finnhub_roa=None):
    """
    Call get_key_ratios("TEST") with provider responses controlled by the caller.
    Patches the real module's internal names so no network calls are made.
    """
    mock_cache = MagicMock()
    mock_cache.get.return_value = None

    mock_fmp = MagicMock()
    mock_fmp.get_key_metrics.return_value = [{"roic": fmp_roic, "roa": fmp_roa}]

    mock_finnhub = MagicMock()
    mock_finnhub.get_basic_financials.return_value = {"roa_ttm": finnhub_roa}

    _fs_mod.cache = mock_cache
    _fs_mod.fmp = mock_fmp
    _fs_mod.finnhub = mock_finnhub
    _fs_mod.get_financial_statements = lambda t: {}

    try:
        return get_key_ratios("TEST")
    finally:
        # Restore originals so other tests that use this module are unaffected
        _spec.loader.exec_module(_fs_mod)


class TestRoicNoRoaFallback:

    def test_roic_uses_fmp_when_present(self):
        r = _call_ratios(fmp_roic=0.25)
        assert r["roic"] == 0.25

    def test_roic_is_none_when_fmp_absent(self):
        """N-H1 core: no FMP ROIC → roic must be None, not the Finnhub ROA value."""
        r = _call_ratios(fmp_roic=None, finnhub_roa=0.08)
        assert r["roic"] is None, (
            f"roic should be None when FMP ROIC is unavailable, got {r['roic']!r}"
        )

    def test_roa_uses_finnhub_when_fmp_absent(self):
        r = _call_ratios(fmp_roa=None, finnhub_roa=0.08)
        assert r["roa"] == 0.08

    def test_roa_prefers_fmp_over_finnhub(self):
        r = _call_ratios(fmp_roa=0.12, finnhub_roa=0.08)
        assert r["roa"] == 0.12

    def test_roic_and_roa_independent(self):
        """Both keys present and correct at the same time."""
        r = _call_ratios(fmp_roic=0.20, fmp_roa=0.10, finnhub_roa=0.07)
        assert r["roic"] == 0.20
        assert r["roa"] == 0.10

    def test_roa_key_exists_in_result(self):
        """roa key must exist in the result dict (new key added by fix)."""
        r = _call_ratios()
        assert "roa" in r

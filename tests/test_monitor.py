import json
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

import gpuserver_monitor as monitor


class MetricStoreTests(unittest.TestCase):
    def test_history_aggregates_and_preserves_temperature_peak(self):
        store = monitor.MetricStore()
        now = time.time()
        for index in range(70):
            store.ingest(
                {
                    "ts": now - 70 + index,
                    "gpu_temp_c": 70 + (10 if index == 35 else 0),
                    "gpu_util_pct": index % 100,
                }
            )
        points = store.history("1h")
        self.assertGreater(len(points), 5)
        self.assertEqual(max(point.get("gpu_temp_c", 0) for point in points), 80)

    def test_clean_sample_reads_existing_iso_csv(self):
        sample = monitor.clean_sample(
            {
                "ts": "2026-08-14T08:00:00+08:00",
                "gpu_temp_c": "73",
                "net_operstate": "up",
            }
        )
        self.assertEqual(sample["gpu_temp_c"], 73)
        self.assertEqual(sample["net_operstate"], "up")
        self.assertGreater(sample["ts"], 1_700_000_000)


class KernelPatternTests(unittest.TestCase):
    def test_patterns_match_incident_signals(self):
        examples = {
            "xid": "NVRM: Xid (PCI:0000:03:00): 79, pid=0",
            "pcie_aer": "pcieport 0000:00:01.0: PCIe Bus Error: severity=Corrected",
            "oom_kill": "Out of memory: Killed process 8123 (python3)",
            "soft_lockup": "watchdog: BUG: soft lockup - CPU#2 stuck",
        }
        for key, line in examples.items():
            self.assertRegex(line, monitor.ERROR_PATTERNS[key])

    def test_mce_edac_ignores_normal_initialization_messages(self):
        normal_messages = (
            "EDAC MC: Ver: 3.0.0",
            "MCE: In-kernel MCE decoding enabled.",
        )
        for line in normal_messages:
            self.assertNotRegex(line, monitor.ERROR_PATTERNS["mce_edac"])

    def test_mce_edac_matches_actual_error_messages(self):
        error_messages = (
            "mce: [Hardware Error]: Machine check events logged",
            "EDAC MC0: 1 CE memory read error on CPU_SrcID#0_Ha#0_Channel#0_DIMM#0",
        )
        for line in error_messages:
            self.assertRegex(line, monitor.ERROR_PATTERNS["mce_edac"])


class HttpHandlerTests(unittest.TestCase):
    def test_index_file_is_valid_html(self):
        index = Path(__file__).parents[1] / "static" / "index.html"
        text = index.read_text(encoding="utf-8")
        self.assertIn("<!doctype html>", text.lower())
        self.assertIn("/api/current", text)
        self.assertIn("/api/history", text)

    def test_dashboard_uses_requested_four_row_layout(self):
        index = Path(__file__).parents[1] / "static" / "index.html"
        text = index.read_text(encoding="utf-8")
        self.assertIn('grid-template-areas: "trend trend" "gpu errors" "host network" "processes samples"', text)
        for class_name in (
            "trend-panel",
            "gpu-panel",
            "errors-panel",
            "host-panel",
            "network-panel",
            "processes-panel",
            "samples-panel",
        ):
            self.assertIn(class_name, text)

    def test_attention_summary_is_three_items_on_one_desktop_row(self):
        index = Path(__file__).parents[1] / "static" / "index.html"
        text = index.read_text(encoding="utf-8")
        self.assertIn("grid-template-columns: repeat(3,minmax(0,1fr))", text)
        self.assertEqual(text.count('class="attention-item"'), 3)

    def test_current_dashboard_displays_all_non_history_fields(self):
        index = Path(__file__).parents[1] / "static" / "index.html"
        text = index.read_text(encoding="utf-8")
        expected_ids = (
            "load5-value",
            "load15-value",
            "procs-running",
            "procs-blocked",
            "psi-cpu-value",
            "psi-memory-value",
            "io-inflight-value",
            "boot-id-value",
            "tx-drops",
            "gpu-mem-util",
        )
        for element_id in expected_ids:
            self.assertIn(f'id="{element_id}"', text)
            self.assertIn(f"'{element_id}'", text)

    def test_power_chart_axis_tracks_limit_and_history_peak(self):
        index = Path(__file__).parents[1] / "static" / "index.html"
        text = index.read_text(encoding="utf-8")
        self.assertIn("function powerChartScale(points,powerLimit)", text)
        self.assertIn("Math.max(100,Number(powerLimit)||0,peak)", text)
        self.assertIn("max:powerScale.max,ticks:powerScale.ticks", text)
        self.assertNotIn("state.history,{min:0,max:150", text)


if __name__ == "__main__":
    unittest.main()

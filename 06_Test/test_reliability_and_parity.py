#!/usr/bin/env python3
"""
test_reliability_and_parity.py
==============================
Automated Reliability, Concurrency, Fuzzing, and TinyML Native Parity Test Suite.

Covers:
1. Double-publish prevention end-to-end on LocalHardwareGateway + _sync_once().
2. Negative / fuzz testing of parse_uart_payload() with truncated JSON, NaN, binary bytes, and empty inputs.
3. Multi-threaded concurrency stress testing on SQLite WAL OfflineBufferRepository and command_queue.
4. Native C++ compilation and numerical parity test for tinyml_fire_model.h vs Python reference math.
"""

import hashlib
import io
import json
import math
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

GATEWAY_ROOT = Path(__file__).resolve().parent.parent / "02_Local_Gateway"
FIRMWARE_INCLUDE = Path(__file__).resolve().parent.parent / "01_Firmware_EndNode" / "include"

if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

import paho.mqtt.client as mqtt
from hardware_gateway.LocalGateway import LocalHardwareGateway, parse_uart_payload
from ui.gateway_infrastructure import OfflineBufferRepository


def _parse_c_float_array(header_text: str, symbol: str) -> list:
    """Extract a 4-element float array constant from tinyml_fire_model.h."""
    pattern = rf"{symbol}\[[^\]]+\]\s*=\s*\{{([^}}]+)\}}"
    match = re.search(pattern, header_text, re.MULTILINE | re.DOTALL)
    if not match:
        raise ValueError(f"Could not find array '{symbol}' in tinyml_fire_model.h")
    values = []
    for raw_line in match.group(1).splitlines():
        code_only = raw_line.split("//")[0].strip().rstrip(",")
        if code_only:
            values.append(float(code_only.rstrip("fF")))
    return values


def _parse_c_scalar(header_text: str, symbol: str) -> float:
    """Extract a scalar float constant from tinyml_fire_model.h."""
    pattern = rf"{symbol}\s*=\s*([-+]?\d+(?:\.\d+)?)[fF]?;"
    match = re.search(pattern, header_text)
    if not match:
        raise ValueError(f"Could not find scalar '{symbol}' in tinyml_fire_model.h")
    return float(match.group(1))


def _python_tinyml_reference(
    mq2_adc: float,
    temp_c: float,
    flame: float,
    humidity: float,
    means: list,
    stds: list,
    weights: list,
    bias: float,
) -> float:
    """Exact Python implementation of the C header z-score logistic regression."""
    inputs = [mq2_adc, temp_c, humidity, flame]
    z = bias
    for i in range(4):
        scaled = (inputs[i] - means[i]) / stds[i]
        z += weights[i] * scaled
    if z > 12.0:
        return 1.0
    if z < -12.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-z))


class TestDoublePublishPrevention(unittest.TestCase):
    """Verify LocalHardwareGateway never double-publishes online packets via sync_worker."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_gw_double_pub.db"
        self.gw = LocalHardwareGateway(transport="serial", web_port=0, use_gateway_api=True)
        self.gw.buffer_repo = OfflineBufferRepository(self.db_path)
        self.gw.mqtt_client = MagicMock()
        self.gw.dispatch_customer_notifications = MagicMock()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_online_publish_success_does_not_queue_for_sync_worker(self):
        """When cloud_ready=True and publish rc==0, fetch_unsynced() must stay 0 and sync_worker does not republish."""
        pub_res = MagicMock()
        pub_res.rc = mqtt.MQTT_ERR_SUCCESS
        self.gw.mqtt_client.publish.return_value = pub_res
        self.gw.latest_telemetry["cloud_connected"] = True

        self.gw._process_line('{"smoke": 180, "flame": 0, "temp": 27.5, "humi": 62.0, "tinyml_risk": 1.2}')

        self.assertEqual(self.gw.mqtt_client.publish.call_count, 1)
        self.assertEqual(len(self.gw.buffer_repo.fetch_unsynced()), 0)

        self.gw._sync_once()
        self.assertEqual(self.gw.mqtt_client.publish.call_count, 1)

    def test_online_publish_failure_buffers_and_sync_worker_recovers_once(self):
        """When publish rc!=0, fetch_unsynced() must return 1 record; sync_worker resends it once on recovery."""
        fail_res = MagicMock()
        fail_res.rc = mqtt.MQTT_ERR_NO_CONN
        self.gw.mqtt_client.publish.return_value = fail_res
        self.gw.latest_telemetry["cloud_connected"] = True

        self.gw._process_line('{"smoke": 1950, "flame": 1, "temp": 36.0, "humi": 40.0, "tinyml_risk": 95.0}')

        unsynced = self.gw.buffer_repo.fetch_unsynced()
        self.assertEqual(len(unsynced), 1)
        self.assertEqual(self.gw.mqtt_client.publish.call_count, 1)

        ok_res = MagicMock()
        ok_res.rc = mqtt.MQTT_ERR_SUCCESS
        self.gw.mqtt_client.publish.return_value = ok_res

        self.gw._sync_once()
        self.assertEqual(self.gw.mqtt_client.publish.call_count, 2)
        self.assertEqual(len(self.gw.buffer_repo.fetch_unsynced()), 0)


class TestUARTFuzzing(unittest.TestCase):
    """Negative and fuzz tests for parse_uart_payload() against malformed UART frames."""

    def test_malformed_and_garbage_frames_never_crash(self):
        """Truncated JSON, NaN/Inf, binary garbage, empty strings, and non-dict inputs must return safely."""
        malformed_inputs = [
            "",
            "   \r\n  ",
            None,
            12345,
            '{"smoke": 180, "fl',
            "{invalid_json_without_quotes: 123}",
            "[1, 2, 3]",
            '{"smoke": NaN, "temp": 28.0}',
            '{"smoke": Infinity, "temp": 28.0}',
            b"\x00\xff\xfe\x80\x99garbage_uart_noise",
            "\x00\x01\x02broken_serial_frame\xff",
            "Random boot log: ets Jun 8 2016 00:22:57",
        ]
        for raw in malformed_inputs:
            result = parse_uart_payload(raw)
            self.assertIsNone(result, f"Expected None for malformed input: {raw!r}")

    def test_text_log_with_nan_dht_recovers_safely(self):
        """Firmware text line with NaN DHT11 readings must fall back to finite defaults without propagating NaN."""
        line = "MQ-2 ADC: 1850 | Lua: PHAT HIEN | Nhiet do: NaN C | Do am: NAN% | AI Risk: 88.5% | Trang thai: CANH BAO"
        payload = parse_uart_payload(line)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["smoke"], 1850.0)
        self.assertEqual(payload["flame"], 1)
        self.assertTrue(math.isfinite(payload["temperature"]))
        self.assertTrue(math.isfinite(payload["humidity"]))
        self.assertEqual(payload["tinyml_risk"], 88.5)


class TestConcurrencyStress(unittest.TestCase):
    """Multi-threaded stress tests on SQLite WAL repository and RPC command_queue."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "stress_wal.db"
        self.repo = OfflineBufferRepository(self.db_path)
        self.cmd_queue = queue.Queue()
        self.errors = []

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_multithreaded_sqlite_wal_and_command_queue_no_lock_errors(self):
        """Concurrent writers, sync readers, and RPC queue consumers must finish with zero lock exceptions."""
        stop_event = threading.Event()

        def writer_worker(worker_id: int):
            try:
                for i in range(40):
                    self.repo.insert(
                        {"worker": worker_id, "seq": i, "smoke": 180 + i, "temperature": 28.5},
                        synced=0 if i % 2 == 0 else 1,
                    )
                    self.cmd_queue.put({"buzzer": i % 2, "servo": 180 if i % 2 else 0})
            except Exception as exc:
                self.errors.append(("writer", worker_id, repr(exc)))

        def sync_reader_worker():
            try:
                while not stop_event.is_set() or self.repo.count_unsynced() > 0:
                    rows = self.repo.fetch_unsynced(limit=10)
                    if rows:
                        self.repo.mark_synced([r[0] for r in rows])
                    _ = self.repo.count_unsynced()
                    time.sleep(0.002)
            except Exception as exc:
                self.errors.append(("reader", 0, repr(exc)))

        def command_consumer_worker():
            try:
                while not stop_event.is_set() or not self.cmd_queue.empty():
                    try:
                        _ = self.cmd_queue.get(timeout=0.01)
                        self.cmd_queue.task_done()
                    except queue.Empty:
                        continue
            except Exception as exc:
                self.errors.append(("consumer", 0, repr(exc)))

        writers = [threading.Thread(target=writer_worker, args=(w,)) for w in range(4)]
        reader = threading.Thread(target=sync_reader_worker)
        consumer = threading.Thread(target=command_consumer_worker)

        reader.start()
        consumer.start()
        for w in writers:
            w.start()
        for w in writers:
            w.join()

        stop_event.set()
        reader.join(timeout=5.0)
        consumer.join(timeout=5.0)

        self.assertEqual(self.errors, [], f"Concurrency errors occurred: {self.errors}")
        self.assertEqual(self.repo.count_unsynced(), 0)
        self.assertTrue(self.cmd_queue.empty())


class TestTinyMLNativeParity(unittest.TestCase):
    """Compile tinyml_fire_model.h with g++ and assert numerical parity against Python math."""

    def test_cpp_tinyml_header_matches_python_reference(self):
        header_file = FIRMWARE_INCLUDE / "tinyml_fire_model.h"
        self.assertTrue(header_file.exists(), f"Missing header: {header_file}")
        header_text = header_file.read_text(encoding="utf-8")

        means = _parse_c_float_array(header_text, "TINYML_MEANS")
        stds = _parse_c_float_array(header_text, "TINYML_STDS")
        weights = _parse_c_float_array(header_text, "TINYML_WEIGHTS")
        bias = _parse_c_scalar(header_text, "TINYML_BIAS")

        test_vectors = [
            (180.0, 27.5, 0.0, 65.0),     # Clean ambient air
            (450.0, 31.0, 0.0, 58.0),     # Elevated benign dust/humidity
            (1950.0, 35.0, 1.0, 42.0),    # Active fire with flame
            (2800.0, 46.0, 0.0, 35.0),    # Smoldering heavy smoke without flame
            (1400.0, 62.0, 0.0, 25.0),    # Thermal electrical overheat
        ]

        try:
            gpp_check = subprocess.run(["g++", "--version"], capture_output=True, text=True)
            has_gpp = gpp_check.returncode == 0
        except FileNotFoundError:
            has_gpp = False

        if not has_gpp:
            self.skipTest("g++ compiler not installed in PATH; cannot execute native C++ parity test.")

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            cpp_src = tmp_path / "tinyml_parity_harness.cpp"
            exe_bin = tmp_path / ("tinyml_parity_harness.exe" if sys.platform == "win32" else "tinyml_parity_harness")

            cpp_src.write_text(
                '#include <cstdio>\n'
                '#include <cstdlib>\n'
                '#include "tinyml_fire_model.h"\n\n'
                'int main(int argc, char* argv[]) {\n'
                '    if (argc < 5) return 1;\n'
                '    float mq2 = static_cast<float>(std::atof(argv[1]));\n'
                '    float temp = static_cast<float>(std::atof(argv[2]));\n'
                '    float flame = static_cast<float>(std::atof(argv[3]));\n'
                '    float humi = static_cast<float>(std::atof(argv[4]));\n'
                '    float risk = tinyml_predict_fire_risk(mq2, temp, flame, humi);\n'
                '    const char* label = tinyml_get_risk_label(risk);\n'
                '    std::printf("%.7f %s\\n", risk, label);\n'
                '    return 0;\n'
                '}\n',
                encoding="utf-8",
            )

            compile_proc = subprocess.run(
                ["g++", "-O2", "-std=c++17", str(cpp_src), f"-I{FIRMWARE_INCLUDE}", "-o", str(exe_bin)],
                capture_output=True,
                text=True,
            )
            if compile_proc.returncode != 0:
                self.fail(f"Failed to compile tinyml_fire_model.h with g++:\n{compile_proc.stderr}")

            for mq2, temp, flame, humi in test_vectors:
                run_proc = subprocess.run(
                    [str(exe_bin), str(mq2), str(temp), str(flame), str(humi)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                cpp_risk_str, cpp_label = run_proc.stdout.strip().split()
                cpp_risk = float(cpp_risk_str)
                py_risk = _python_tinyml_reference(mq2, temp, flame, humi, means, stds, weights, bias)

                self.assertAlmostEqual(
                    cpp_risk,
                    py_risk,
                    places=5,
                    msg=f"C++/Python TinyML divergence on vector {(mq2, temp, flame, humi)}",
                )
                if mq2 <= 200.0 and flame == 0.0:
                    self.assertEqual(cpp_label, "SAFE")
                if mq2 >= 1950.0 or flame == 1.0 or temp >= 60.0:
                    self.assertEqual(cpp_label, "CRITICAL")


class TestLatencyBenchmarkModule(unittest.TestCase):
    """Verify measure_latency.py supports Gateway API, updated RPC names, and PASS_PUBACK_ONLY."""

    def test_gateway_api_and_puback_only_mode(self):
        test_dir = Path(__file__).resolve().parent
        if str(test_dir) not in sys.path:
            sys.path.insert(0, str(test_dir))
        import measure_latency as ml

        self.assertEqual(ml.normalize_rpc_method("manualSetBuzzer", 1), "buzzer")
        self.assertEqual(ml.normalize_rpc_method("manualSetLed", True), "led")
        self.assertEqual(ml.normalize_rpc_method("setAlarmOverride", 1), "override")
        self.assertEqual(ml.normalize_rpc_method("setServo", 180), "servo")
        self.assertEqual(ml.parse_local_cmd("manualSetBuzzer", 1), {"buzzer": 1})

        bench = ml.LatencyBenchmarker(
            broker="127.0.0.1",
            port=1883,
            token="test_token",
            timeout_sec=0.05,
            use_gateway_api=True,
        )
        mock_pub = MagicMock()
        mock_pub.mid = 42

        def fake_publish(topic, payload_str, qos=1):
            self.assertEqual(topic, ml.GATEWAY_TELEMETRY_TOPIC)
            data = json.loads(payload_str)
            self.assertIn(ml.DEFAULT_GATEWAY_DEVICE, data)
            bench._on_publish(None, None, 42)
            return mock_pub

        bench.client = MagicMock()
        bench.client.publish.side_effect = fake_publish
        row = bench.run_single_trial(trial_idx=1, smoke=1950.0, temperature=35.0, flame=1)
        self.assertEqual(row["status"], "PASS_PUBACK_ONLY")
        self.assertIsInstance(row["mqtt_ack_ms"], float)


class TestOTAFailureHandling(unittest.TestCase):
    """Verify _perform_ota_update strictly reports FAILED and never UPDATED when OTA cannot succeed."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.gw = LocalHardwareGateway(transport="ble", web_port=0)
        self.gw.buffer_repo = OfflineBufferRepository(Path(self.temp_dir.name) / "ota_test.db")
        self.gw.mqtt_client = MagicMock()
        self.published_states = []

        def capture_publish(topic, payload_str, qos=1):
            data = json.loads(payload_str)
            if "fw_state" in data:
                self.published_states.append(data)
            res = MagicMock()
            res.rc = mqtt.MQTT_ERR_SUCCESS
            return res

        self.gw.mqtt_client.publish.side_effect = capture_publish
        self.dummy_fw = b"ESP32_FIRMWARE_BINARY_PAYLOAD"
        self.dummy_sha256 = hashlib.sha256(self.dummy_fw).hexdigest()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _mock_urlopen(self):
        resp = MagicMock()
        raw_stream = io.BytesIO(self.dummy_fw)
        resp.read = raw_stream.read
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, exc_type, exc, tb: None
        return resp

    def test_ota_failed_when_esp32_ip_missing(self):
        """When esp32_ip is None and ESP32_IP env is unset, OTA must report FAILED and never UPDATED."""
        self.gw.esp32_ip = None
        shared = {
            "fw_title": "yolo_firmware",
            "fw_version": "1.0.2",
            "fw_checksum": self.dummy_sha256,
            "fw_checksum_algorithm": "SHA256",
        }
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ESP32_IP", None)
            with patch("urllib.request.urlopen", return_value=self._mock_urlopen()):
                self.gw._perform_ota_update("yolo_firmware", "1.0.2", shared)

        states = [s["fw_state"] for s in self.published_states]
        self.assertIn("FAILED", states)
        self.assertNotIn("UPDATED", states)
        self.assertEqual(self.gw.current_fw_version, "v1.0.0")

    def test_ota_failed_when_checksum_incorrect(self):
        """When downloaded firmware checksum mismatches shared attribute, OTA must report FAILED before VERIFIED."""
        self.gw.esp32_ip = "192.168.1.50"
        shared = {
            "fw_title": "yolo_firmware",
            "fw_version": "1.0.2",
            "fw_checksum": "0" * 64,
            "fw_checksum_algorithm": "SHA256",
        }
        with patch("urllib.request.urlopen", return_value=self._mock_urlopen()):
            self.gw._perform_ota_update("yolo_firmware", "1.0.2", shared)

        states = [s["fw_state"] for s in self.published_states]
        self.assertIn("FAILED", states)
        self.assertNotIn("VERIFIED", states)
        self.assertNotIn("UPDATED", states)

    def test_ota_failed_when_espota_returns_nonzero(self):
        """When espota.py returns a non-zero exit code, OTA must report FAILED and never UPDATED."""
        self.gw.esp32_ip = "192.168.1.50"
        shared = {
            "fw_title": "yolo_firmware",
            "fw_version": "1.0.2",
            "fw_checksum": self.dummy_sha256,
            "fw_checksum_algorithm": "SHA256",
        }
        fake_espota = Path(self.temp_dir.name) / "espota.py"
        fake_espota.write_text("# dummy", encoding="utf-8")
        fail_proc = MagicMock(returncode=1, stdout="", stderr="No response from device")

        with patch("urllib.request.urlopen", return_value=self._mock_urlopen()), \
             patch.object(Path, "glob", return_value=[fake_espota]), \
             patch("subprocess.run", return_value=fail_proc):
            self.gw._perform_ota_update("yolo_firmware", "1.0.2", shared)

        states = [s["fw_state"] for s in self.published_states]
        self.assertIn("FAILED", states)
        self.assertNotIn("UPDATED", states)
        self.assertEqual(self.gw.current_fw_version, "v1.0.0")


class TestBenchmarkMetricsSuite(unittest.TestCase):
    """Verify Chapter 4 benchmark_metrics.py routines run cleanly and export CSV stats."""

    def test_ai_store_forward_ble_ota_benchmarks(self):
        test_dir = Path(__file__).resolve().parent
        if str(test_dir) not in sys.path:
            sys.path.insert(0, str(test_dir))
        import benchmark_metrics as bm

        stats = bm.calculate_stats([10.0, 20.0, 30.0])
        self.assertEqual(stats["min"], 10.0)
        self.assertEqual(stats["avg"], 20.0)
        self.assertEqual(stats["max"], 30.0)

        ai = bm.AiInferenceBenchmark()
        cpp_lat, is_native = ai.run_cpp_tinyml_benchmark(iterations=100)
        self.assertEqual(len(cpp_lat), 100)
        self.assertTrue(is_native)
        py_lat = ai.run_python_isolation_detector(iterations=30)
        self.assertEqual(len(py_lat), 30)

        saf = bm.StoreAndForwardBenchmark()
        saf_lat, integrity = saf.execute_benchmark(iterations=2, batch_size=50)
        self.assertEqual(len(saf_lat), 2)
        self.assertEqual(integrity, 100.0)

        ble = bm.BleBenchmark(mock=True)
        ble_res = ble.run_benchmark(distance="5m", duration=2.0)
        self.assertEqual(ble_res["mode"], "mock")
        self.assertGreaterEqual(ble_res["packet_loss_percent"], 0.0)

        ota = bm.OtaBenchmark(mock=True)
        ota_res = ota.run_benchmark(iterations=2)
        self.assertEqual(ota_res["mode"], "mock")
        self.assertGreater(ota_res["ota_duration_ms"]["avg"], 0.0)

        with tempfile.TemporaryDirectory() as tmp_dir:
            csv_path = Path(tmp_dir) / "bench_test.csv"
            bm.export_metrics_to_csv(csv_path, [{
                "Category": "AI Inference",
                "Metric": "C++ TinyML",
                "Iterations": 100,
                "Min": 0.1,
                "Avg": 0.2,
                "Max": 0.3,
                "StdDev": 0.05,
                "Unit": "us",
                "Integrity_Loss_Percent": 0.0,
                "Notes": "Test",
            }])
            self.assertTrue(csv_path.exists())


if __name__ == "__main__":
    unittest.main()

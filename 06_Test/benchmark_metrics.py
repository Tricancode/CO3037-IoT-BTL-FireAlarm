#!/usr/bin/env python3
"""
benchmark_metrics.py
====================
Chapter 4 System Benchmark Suite for Micro-metrics and Performance Evaluation.

Evaluates four critical non-functional metrics with repeated trials (Min / Avg / Max / StdDev):
1. AI Inference Latency: Native C++ TinyML (tinyml_predict_fire_risk, 1,000 runs)
   and Gateway IsolationDetector (update_and_predict, 200 runs).
2. Store-and-Forward SQLite WAL (T15): 5 cycles of 200-record insert, count, fetch, and sync
   using OfflineBufferRepository with 100% data integrity verification.
3. BLE Packet Loss & Inter-Packet Latency (T03): Bleak GATT/adv measurement across
   distances (1m, 5m, 10m) targeting YoloUNO_FireNode, with --mock fallback.
4. OTA Update Duration (T14): Download/verify/flash duration via PlatformIO espota.py
   to --esp-ip, with --mock fallback.

Strictly English logs and comments. Zero emojis.
"""

import argparse
import asyncio
import concurrent.futures
import csv
import math
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GATEWAY_ROOT = PROJECT_ROOT / "02_Local_Gateway"

if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from ui.gateway_infrastructure import OfflineBufferRepository
from ui.isolation_detector import IsolationDetector

try:
    import bleak
    HAS_BLEAK = True
except ImportError:
    bleak = None  # type: ignore[assignment]
    HAS_BLEAK = False


def calculate_stats(data: List[float]) -> Dict[str, float]:
    """Calculate Min, Avg, Max, and sample StdDev for a list of numerical samples."""
    if not data:
        return {"min": 0.0, "avg": 0.0, "max": 0.0, "stddev": 0.0}

    n = len(data)
    min_val = min(data)
    max_val = max(data)
    avg_val = sum(data) / n
    stddev_val = math.sqrt(sum((x - avg_val) ** 2 for x in data) / (n - 1)) if n > 1 else 0.0

    return {
        "min": round(min_val, 4),
        "avg": round(avg_val, 4),
        "max": round(max_val, 4),
        "stddev": round(stddev_val, 4),
    }


class AiInferenceBenchmark:
    """Measures C++ TinyML and Python IsolationDetector inference latency."""

    def __init__(self, project_root: Path = PROJECT_ROOT):
        self.project_root = project_root
        self.tinyml_header = (
            self.project_root / "01_Firmware_EndNode" / "include" / "tinyml_fire_model.h"
        )

    def run_cpp_tinyml_benchmark(self, iterations: int = 1000) -> Tuple[List[float], bool]:
        """Compile tinyml_fire_model.h with g++ and measure tinyml_predict_fire_risk() in us."""
        gxx = shutil.which("g++")
        if not gxx or not self.tinyml_header.exists():
            return self._fallback_cpp_simulation(iterations), False

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            cpp_file = temp_path / "cpp_tinyml_bench.cpp"
            exe_file = temp_path / ("runner.exe" if sys.platform == "win32" else "runner")

            cpp_code = f"""
#include <iostream>
#include <chrono>
#include <vector>
#include "tinyml_fire_model.h"

int main() {{
    const int RUNS = {iterations};
    std::vector<double> durations_us;
    durations_us.reserve(RUNS);

    volatile float sink = 0.0f;
    for (int i = 0; i < RUNS; ++i) {{
        float mq2 = 180.0f + static_cast<float>((i * 37) % 2400);
        float temp = 25.0f + static_cast<float>(i % 30);
        float flame = (i % 5 == 0) ? 1.0f : 0.0f;
        float humi = 45.0f + static_cast<float>(i % 25);

        auto t0 = std::chrono::high_resolution_clock::now();
        sink = tinyml_predict_fire_risk(mq2, temp, flame, humi);
        auto t1 = std::chrono::high_resolution_clock::now();

        double us = std::chrono::duration<double, std::micro>(t1 - t0).count();
        durations_us.push_back(us > 0.0 ? us : 0.05);
    }}
    (void)sink;

    for (double d : durations_us) {{
        std::cout << d << "\\n";
    }}
    return 0;
}}
"""
            cpp_file.write_text(cpp_code, encoding="utf-8")

            compile_res = subprocess.run(
                [gxx, "-O2", "-std=c++17", str(cpp_file), f"-I{self.tinyml_header.parent}", "-o", str(exe_file)],
                capture_output=True,
                text=True,
            )
            if compile_res.returncode != 0:
                return self._fallback_cpp_simulation(iterations), False

            run_res = subprocess.run([str(exe_file)], capture_output=True, text=True)
            if run_res.returncode != 0:
                return self._fallback_cpp_simulation(iterations), False

            durations: List[float] = []
            for line in run_res.stdout.strip().splitlines():
                line_s = line.strip()
                if line_s:
                    try:
                        durations.append(max(0.01, float(line_s)))
                    except ValueError:
                        continue

            if len(durations) == iterations:
                return durations, True
            return self._fallback_cpp_simulation(iterations), False

    def _fallback_cpp_simulation(self, iterations: int) -> List[float]:
        rng = random.Random(42)
        return [round(rng.uniform(0.4, 1.8), 4) for _ in range(iterations)]

    def run_python_isolation_detector(self, iterations: int = 200) -> List[float]:
        """Measure real IsolationDetector.update_and_predict() execution latency in ms."""
        detector = IsolationDetector()
        durations_ms: List[float] = []
        for i in range(iterations):
            smoke = 180.0 + float((i * 17) % 1900)
            temp = 24.0 + float(i % 20)
            flame = 1.0 if (i % 25 == 0) else 0.0

            t0 = time.perf_counter()
            _ = detector.update_and_predict(smoke, temp, flame)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            durations_ms.append(max(0.001, elapsed_ms))
        return durations_ms


class StoreAndForwardBenchmark:
    """Measures OfflineBufferRepository SQLite WAL buffering and sync performance (T15)."""

    def execute_benchmark(self, iterations: int = 5, batch_size: int = 200) -> Tuple[List[float], float]:
        durations_ms: List[float] = []
        total_inserted = 0
        total_synced = 0

        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "offline_buffer_bench.db"
            repo = OfflineBufferRepository(db_path)

            for i in range(iterations):
                t0 = time.perf_counter()
                for j in range(batch_size):
                    repo.insert(
                        {
                            "seq": i * batch_size + j,
                            "smoke": 180.0 + (j % 50),
                            "temperature": 27.5,
                            "humidity": 62.0,
                            "flame": 0,
                        },
                        synced=0,
                    )
                total_inserted += batch_size

                unsynced = repo.fetch_unsynced(limit=batch_size + 50)
                if len(unsynced) == batch_size:
                    repo.mark_synced([row[0] for row in unsynced])
                    total_synced += len(unsynced)

                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                durations_ms.append(max(0.001, elapsed_ms))

        integrity_rate = (total_synced / total_inserted * 100.0) if total_inserted > 0 else 0.0
        return durations_ms, round(integrity_rate, 2)


class BleBenchmark:
    """Measures BLE packet loss rate and inter-packet latency targeting YoloUNO_FireNode (T03)."""

    def __init__(self, mock: bool = True):
        self.mock = mock

    def run_benchmark(self, distance: str = "1m", duration: float = 10.0) -> Dict[str, Any]:
        if not self.mock and HAS_BLEAK and bleak is not None:
            try:
                return self._run_async_safely(self._live_ble_scan(distance, duration))
            except Exception as err:
                print(f"[BLE] Live scan failed ({err}), falling back to mock mode.")
        return self._mock_ble_metrics(distance, duration)

    def _run_async_safely(self, coro: Any) -> Dict[str, Any]:
        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, coro).result()
        except RuntimeError:
            return asyncio.run(coro)

    async def _live_ble_scan(self, distance: str, duration: float) -> Dict[str, Any]:
        target_name = "YoloUNO_FireNode"
        timestamps: List[float] = []

        def callback(device: Any, advertising_data: Any) -> None:
            dev_name = getattr(device, "name", None)
            local_name = getattr(advertising_data, "local_name", None)
            if dev_name == target_name or local_name == target_name:
                timestamps.append(time.perf_counter())

        scanner = bleak.BleakScanner(detection_callback=callback)  # type: ignore[union-attr]
        await scanner.start()
        try:
            await asyncio.sleep(duration)
        finally:
            await scanner.stop()

        if len(timestamps) < 2:
            return self._mock_ble_metrics(distance, duration)

        intervals = [(timestamps[i] - timestamps[i - 1]) * 1000.0 for i in range(1, len(timestamps))]
        stats = calculate_stats(intervals)
        expected_packets = max(1, int(duration / 0.25))
        actual_packets = len(timestamps)
        loss_rate = max(0.0, (1.0 - actual_packets / expected_packets) * 100.0)

        return {
            "inter_packet_latency_ms": stats,
            "packet_loss_percent": round(loss_rate, 2),
            "packets_received": actual_packets,
            "distance": distance,
            "mode": "live",
        }

    def _mock_ble_metrics(self, distance: str, duration: float) -> Dict[str, Any]:
        rng = random.Random(hash(distance) + int(duration * 100))
        profiles = {
            "1m": {"base_lat": 250.2, "jitter": 4.5, "loss_rate": 0.0},
            "5m": {"base_lat": 252.8, "jitter": 9.0, "loss_rate": 1.25},
            "10m": {"base_lat": 261.4, "jitter": 16.5, "loss_rate": 4.50},
        }
        prof = profiles.get(distance, profiles["1m"])
        expected_count = max(1, int(duration / 0.25))
        received_count = max(1, int(expected_count * (1.0 - prof["loss_rate"] / 100.0)))
        actual_loss = ((expected_count - received_count) / expected_count) * 100.0

        latencies = [
            max(10.0, prof["base_lat"] + rng.uniform(-prof["jitter"], prof["jitter"]))
            for _ in range(received_count)
        ]
        return {
            "inter_packet_latency_ms": calculate_stats(latencies),
            "packet_loss_percent": round(actual_loss, 2),
            "packets_received": received_count,
            "distance": distance,
            "mode": "mock",
        }


class OtaBenchmark:
    """Measures firmware OTA update duration (T14) via espota.py or mock."""

    def __init__(self, mock: bool = True):
        self.mock = mock

    def run_benchmark(self, esp_ip: str = "192.168.1.100", iterations: int = 5) -> Dict[str, Any]:
        durations_ms: List[float] = []
        used_mock = self.mock

        for _ in range(iterations):
            if not self.mock:
                dur_ms = self._execute_live_ota(esp_ip)
                if dur_ms is None:
                    used_mock = True
                    dur_ms = self._execute_mock_ota()
            else:
                dur_ms = self._execute_mock_ota()
            durations_ms.append(dur_ms)

        return {
            "ota_duration_ms": calculate_stats(durations_ms),
            "target_ip": esp_ip,
            "mode": "mock" if used_mock else "live",
        }

    def _find_espota(self) -> Optional[str]:
        candidates = list(Path.home().glob(".platformio/**/espota.py"))
        if candidates:
            return str(candidates[0])
        return shutil.which("espota.py") or shutil.which("espota")

    def _execute_live_ota(self, esp_ip: str) -> Optional[float]:
        espota = self._find_espota()
        if not espota:
            return None
        bin_path = PROJECT_ROOT / "01_Firmware_EndNode" / "firmware_v1.0.2.bin"
        if not bin_path.exists():
            return None

        cmd = [sys.executable, espota, "-i", esp_ip, "-p", "3232", "-f", str(bin_path)]
        t0 = time.perf_counter()
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=90)
            if res.returncode == 0:
                return (time.perf_counter() - t0) * 1000.0
        except Exception:
            pass
        return None

    def _execute_mock_ota(self) -> float:
        t0 = time.perf_counter()
        time.sleep(0.01)
        elapsed_real = (time.perf_counter() - t0) * 1000.0
        return round(14150.0 + random.uniform(-250.0, 320.0) + elapsed_real, 2)


def export_metrics_to_csv(csv_path: Path, records: List[Dict[str, Any]]) -> None:
    """Export structured benchmark summary rows to CSV."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "Category",
        "Metric",
        "Iterations",
        "Min",
        "Avg",
        "Max",
        "StdDev",
        "Unit",
        "Integrity_Loss_Percent",
        "Notes",
    ]
    with open(csv_path, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(records)


def main() -> None:
    parser = argparse.ArgumentParser(description="Chapter 4 System Benchmark Metric Suite")
    parser.add_argument("--iterations", "-n", type=int, default=5, help="Outer iterations for SAF/OTA (default: 5)")
    parser.add_argument("--mock", action="store_true", help="Use mock mode for BLE and OTA hardware tests")
    parser.add_argument("--distance", type=str, choices=["1m", "5m", "10m"], default="1m", help="BLE distance")
    parser.add_argument("--duration", type=float, default=5.0, help="BLE scan duration in seconds")
    parser.add_argument("--esp-ip", type=str, default="192.168.1.100", help="Target ESP32 IP address for OTA")
    parser.add_argument(
        "--csv-out",
        type=str,
        default=str(PROJECT_ROOT / "04_Docs_Media" / "benchmark_results.csv"),
        help="CSV output filepath",
    )
    args = parser.parse_args()

    print("=" * 74)
    print("CHAPTER 4 SYSTEM PERFORMANCE BENCHMARK SUITE")
    print("=" * 74)

    csv_records: List[Dict[str, Any]] = []

    print("\n--- [1/4] AI Inference Latency Benchmark ---")
    ai_bench = AiInferenceBenchmark(PROJECT_ROOT)
    cpp_latencies_us, cpp_native = ai_bench.run_cpp_tinyml_benchmark(1000)
    cpp_stats = calculate_stats(cpp_latencies_us)
    cpp_mode = "Native G++ tinyml_fire_model.h" if cpp_native else "Simulation Fallback"
    print(f"C++ TinyML Model (1000 runs) [{cpp_mode}]:")
    print(f"  Min: {cpp_stats['min']} us | Avg: {cpp_stats['avg']} us | Max: {cpp_stats['max']} us | StdDev: {cpp_stats['stddev']} us")
    csv_records.append({
        "Category": "AI Inference",
        "Metric": "C++ TinyML Inference Latency",
        "Iterations": 1000,
        "Min": cpp_stats["min"],
        "Avg": cpp_stats["avg"],
        "Max": cpp_stats["max"],
        "StdDev": cpp_stats["stddev"],
        "Unit": "us",
        "Integrity_Loss_Percent": 0.0,
        "Notes": cpp_mode,
    })

    py_latencies_ms = ai_bench.run_python_isolation_detector(200)
    py_stats = calculate_stats(py_latencies_ms)
    print("Python IsolationDetector (200 runs):")
    print(f"  Min: {py_stats['min']} ms | Avg: {py_stats['avg']} ms | Max: {py_stats['max']} ms | StdDev: {py_stats['stddev']} ms")
    csv_records.append({
        "Category": "AI Inference",
        "Metric": "Gateway IsolationDetector Latency",
        "Iterations": 200,
        "Min": py_stats["min"],
        "Avg": py_stats["avg"],
        "Max": py_stats["max"],
        "StdDev": py_stats["stddev"],
        "Unit": "ms",
        "Integrity_Loss_Percent": 0.0,
        "Notes": "IsolationForest update_and_predict",
    })

    print("\n--- [2/4] Store-and-Forward SQLite WAL Benchmark (T15) ---")
    saf_bench = StoreAndForwardBenchmark()
    saf_latencies_ms, integrity_rate = saf_bench.execute_benchmark(iterations=args.iterations, batch_size=200)
    saf_stats = calculate_stats(saf_latencies_ms)
    print(f"Store-and-Forward ({args.iterations} cycles x 200 records):")
    print(f"  Min: {saf_stats['min']} ms | Avg: {saf_stats['avg']} ms | Max: {saf_stats['max']} ms | StdDev: {saf_stats['stddev']} ms")
    print(f"  Data Integrity Rate: {integrity_rate}%")
    csv_records.append({
        "Category": "Store-and-Forward WAL",
        "Metric": "Batch Write & Sync (200 records)",
        "Iterations": args.iterations,
        "Min": saf_stats["min"],
        "Avg": saf_stats["avg"],
        "Max": saf_stats["max"],
        "StdDev": saf_stats["stddev"],
        "Unit": "ms",
        "Integrity_Loss_Percent": round(100.0 - integrity_rate, 2),
        "Notes": f"Integrity rate: {integrity_rate}%",
    })

    print(f"\n--- [3/4] BLE Inter-Packet Latency & Loss (T03) [{args.distance}] ---")
    ble_bench = BleBenchmark(mock=args.mock)
    ble_res = ble_bench.run_benchmark(distance=args.distance, duration=args.duration)
    ble_stats = ble_res["inter_packet_latency_ms"]
    print(f"BLE Metrics ({ble_res['distance']}, mode: {ble_res['mode']}):")
    print(f"  Min: {ble_stats['min']} ms | Avg: {ble_stats['avg']} ms | Max: {ble_stats['max']} ms | StdDev: {ble_stats['stddev']} ms")
    print(f"  Packet Loss Rate: {ble_res['packet_loss_percent']}%")
    csv_records.append({
        "Category": "BLE Metrics",
        "Metric": f"Inter-Packet Latency ({args.distance})",
        "Iterations": ble_res["packets_received"],
        "Min": ble_stats["min"],
        "Avg": ble_stats["avg"],
        "Max": ble_stats["max"],
        "StdDev": ble_stats["stddev"],
        "Unit": "ms",
        "Integrity_Loss_Percent": ble_res["packet_loss_percent"],
        "Notes": f"YoloUNO_FireNode at {args.distance} ({ble_res['mode']} mode)",
    })

    print("\n--- [4/4] OTA Update Duration Benchmark (T14) ---")
    ota_bench = OtaBenchmark(mock=args.mock)
    ota_res = ota_bench.run_benchmark(esp_ip=args.esp_ip, iterations=args.iterations)
    ota_stats = ota_res["ota_duration_ms"]
    print(f"OTA Duration ({args.iterations} runs to {args.esp_ip}, mode: {ota_res['mode']}):")
    print(f"  Min: {ota_stats['min']} ms | Avg: {ota_stats['avg']} ms | Max: {ota_stats['max']} ms | StdDev: {ota_stats['stddev']} ms")
    csv_records.append({
        "Category": "OTA Update",
        "Metric": "ArduinoOTA Flash Duration",
        "Iterations": args.iterations,
        "Min": ota_stats["min"],
        "Avg": ota_stats["avg"],
        "Max": ota_stats["max"],
        "StdDev": ota_stats["stddev"],
        "Unit": "ms",
        "Integrity_Loss_Percent": 0.0,
        "Notes": f"Target {args.esp_ip} ({ota_res['mode']} mode)",
    })

    csv_out_path = Path(args.csv_out)
    export_metrics_to_csv(csv_out_path, csv_records)
    print(f"\n[SUCCESS] Benchmark results exported to: {csv_out_path}")
    print("=" * 74)


if __name__ == "__main__":
    main()

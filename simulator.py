"""数据模拟器 —— 向本地或远程已部署的服务定时上报模拟水质数据。

常用示例：
    # 1) 后端在本机
    python simulator.py

    # 2) 服务器已部署（8080 是 Nginx，8000 是后端直连，两者都可以）
    python simulator.py --base-url http://47.119.122.202:8080

    # 3) 密码不是默认值时（建议用环境变量，避免写进 shell 历史）
    python simulator.py --base-url http://47.119.122.202:8080 --password "你的密码"
    export FISHERY_PASSWORD="你的密码"        # Linux / macOS
    $env:FISHERY_PASSWORD="你的密码"          # Windows PowerShell

    # 4) 演示缺氧场景：每 10 秒上报一次，固定注入 DO=2.5（走 Agent 决策）
    python simulator.py --base-url http://47.119.122.202:8080 --scenario hypoxia --interval 10

    # 5) 只发 100 条后退出；--dry-run 只打印不上报
    python simulator.py --base-url http://47.119.122.202:8080 --count 100 --dry-run

    # 6) HTTPS 自签证书
    python simulator.py --base-url https://fishery.example.com --insecure

环境变量（优先级低于命令行参数）：
    FISHERY_BASE_URL   后端地址，默认 http://127.0.0.1:8000
    FISHERY_USERNAME   登录用户名，默认 admin
    FISHERY_PASSWORD   登录密码，默认 admin123
"""

import argparse
import asyncio
import json
import math
import os
import random
import sys
import time
from datetime import datetime

import aiohttp

# ===== 接口路径 =====
LOGIN_PATH = "/api/auth/login"
DATA_PATH = "/api/sensor-data/simulator/data"
HEALTH_PATH = "/health/live"

DEFAULT_BASE_URL = os.getenv("FISHERY_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/")
DEFAULT_USERNAME = os.getenv("FISHERY_USERNAME", "admin")
DEFAULT_PASSWORD = os.getenv("FISHERY_PASSWORD", "admin123")

# 各指标基础值、振幅、相位（正弦波参数）
# 每个指标独立正弦波，相位不同避免同步波动
SENSOR_CONFIG = {
    "temperature":       {"base": 25.5, "amplitude": 2.0,  "phase": 0.0},
    "ph_value":          {"base": 7.2,  "amplitude": 0.3,  "phase": 1.57},
    "dissolved_oxygen":  {"base": 6.5,  "amplitude": 1.5,  "phase": 3.14},
    "ammonia_nitrogen":  {"base": 0.15, "amplitude": 0.05, "phase": 0.78},
    "nitrite":           {"base": 0.05, "amplitude": 0.03, "phase": 2.35},
    "ts_value":          {"base": 45.0, "amplitude": 10.0, "phase": 4.71},
    "water_level":       {"base": 1.8,  "amplitude": 0.1,  "phase": 1.0},
}

# 自动模式下的异常场景：(指标名, 异常值, 权重, 描述)
ANOMALY_SCENARIOS = [
    ("dissolved_oxygen", 2.5, 30, "溶解氧过低（凌晨缺氧）"),
    ("dissolved_oxygen", 1.8, 10, "溶解氧严重过低（可能死鱼）"),
    ("ammonia_nitrogen", 0.55, 20, "氨氮超标"),
    ("ph_value", 5.8, 15, "pH 过低（酸雨影响）"),
    ("ph_value", 9.2, 10, "pH 过高（藻类爆发）"),
    ("temperature", 33.5, 15, "水温过高（夏季高温）"),
]

# 手动指定场景：固定注入某个异常，便于演示告警 / Agent 决策
SCENARIO_PRESETS = {
    "hypoxia": ("dissolved_oxygen", 2.5, "溶解氧偏低（critical，走 Agent 决策）"),
    "hypoxia-severe": ("dissolved_oxygen", 1.8, "溶解氧严重偏低（接近紧急阈值）"),
    "hypoxia-emergency": ("dissolved_oxygen", 0.8, "溶解氧低于 1.0（触发紧急规则，绕过 LLM）"),
    "ammonia": ("ammonia_nitrogen", 0.55, "氨氮超标"),
    "ph-low": ("ph_value", 5.8, "pH 过低"),
    "ph-high": ("ph_value", 9.2, "pH 过高"),
    "temp-high": ("temperature", 33.5, "水温过高"),
}


def normalize_base_url(raw: str) -> str:
    """补全协议并去掉末尾斜杠，例如 47.1.2.3:8080 -> http://47.1.2.3:8080"""
    url = (raw or "").strip().rstrip("/")
    if not url:
        raise ValueError("--base-url 不能为空")
    if not url.startswith(("http://", "https://")):
        url = f"http://{url}"
    return url


class WaterQualitySimulator:
    """水质数据模拟器：生成数据 → 登录 → 上报到后端 API"""

    def __init__(
        self,
        pond_id: str,
        device_id: str,
        base_url: str,
        interval: float = 5.0,
        anomaly_rate: float = 0.05,
        scenario: str = "auto",
        username: str = DEFAULT_USERNAME,
        password: str = DEFAULT_PASSWORD,
        timeout: float = 10.0,
        insecure: bool = False,
        dry_run: bool = False,
        verbose: bool = False,
    ):
        self.pond_id = pond_id
        self.device_id = device_id
        self.base_url = normalize_base_url(base_url)
        self.interval = interval
        self.anomaly_rate = anomaly_rate
        self.scenario = scenario
        self.username = username
        self.password = password
        self.timeout = timeout
        self.insecure = insecure
        self.dry_run = dry_run
        self.verbose = verbose

        self.token = ""
        self.tick = 0
        self.attempts = 0
        self.sent = 0
        self.failed = 0
        self.anomalies = 0
        self.session: aiohttp.ClientSession | None = None

    # ---------------- HTTP ----------------

    def _client_timeout(self) -> aiohttp.ClientTimeout:
        return aiohttp.ClientTimeout(total=self.timeout)

    async def _ensure_session(self) -> None:
        if self.session is None or self.session.closed:
            connector = aiohttp.TCPConnector(ssl=False) if self.insecure else None
            self.session = aiohttp.ClientSession(connector=connector)

    async def close(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()

    async def check_server(self) -> bool:
        """探测 /health/live，尽早暴露地址、端口或防火墙问题"""
        url = f"{self.base_url}{HEALTH_PATH}"
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    return True
                print(f"[模拟器] 健康检查返回 HTTP {resp.status}: {url}")
                return False
        except asyncio.TimeoutError:
            print(f"[模拟器] 健康检查超时: {url}")
        except aiohttp.ClientError as exc:
            print(f"[模拟器] 健康检查失败: {exc}")
        return False

    async def login(self, attempts: int = 3) -> bool:
        """登录并获取 Bearer Token；网络异常会重试，4xx 直接返回失败"""
        await self._ensure_session()
        url = f"{self.base_url}{LOGIN_PATH}"
        payload = {"username": self.username, "password": self.password}

        for attempt in range(1, attempts + 1):
            try:
                async with self.session.post(
                    url, json=payload, timeout=self._client_timeout()
                ) as resp:
                    text = await resp.text()
                    if resp.status == 200:
                        try:
                            body = json.loads(text)
                        except ValueError:
                            print(f"[模拟器] 登录响应不是 JSON: {text[:200]}")
                            return False
                        token = body.get("token") or body.get("access_token") or ""
                        if token:
                            self.token = token
                            print(f"[模拟器] 登录成功: {self.username}")
                            return True
                        print(f"[模拟器] 登录响应缺少 token: {text[:200]}")
                        return False

                    print(f"[模拟器] 登录失败 HTTP {resp.status}: {text[:200]}")
                    if 400 <= resp.status < 500:
                        print("       请检查用户名/密码。容器部署默认 admin / admin123；")
                        print("       改过密码请加 --password 或设置环境变量 FISHERY_PASSWORD。")
                        return False
            except asyncio.TimeoutError:
                print(f"[模拟器] 登录超时（第 {attempt}/{attempts} 次）")
            except aiohttp.ClientError as exc:
                print(f"[模拟器] 登录网络错误（第 {attempt}/{attempts} 次）: {exc}")

            if attempt < attempts:
                await asyncio.sleep(min(2 ** attempt, 10))

        return False

    async def _post_data(self, data: dict) -> tuple[int, str]:
        url = f"{self.base_url}{DATA_PATH}"
        headers = {"Authorization": f"Bearer {self.token}"}
        async with self.session.post(
            url, json=data, headers=headers, timeout=self._client_timeout()
        ) as resp:
            return resp.status, await resp.text()

    # ---------------- 数据生成 ----------------

    def _time_of_day_factor(self) -> float:
        """时段影响因子（0~1），凌晨 4 点最低，下午 14 点最高"""
        now = datetime.now()
        hour = now.hour + now.minute / 60.0
        return 0.5 + 0.5 * math.sin((hour - 4) / 24 * 2 * math.pi)

    def _generate_value(self, sensor_type: str) -> float:
        """正弦曲线 + 随机噪声 + 时段影响"""
        config = SENSOR_CONFIG[sensor_type]
        base = config["base"]
        amplitude = config["amplitude"]
        phase = config["phase"]

        sine = amplitude * math.sin(2 * math.pi * self.tick / 72 + phase)
        noise = random.uniform(-0.05, 0.05) * base
        value = base + sine + noise

        tod = self._time_of_day_factor()
        if sensor_type == "dissolved_oxygen":
            value -= 0.5 * (1 - tod)
            value -= 0.3 * tod
        elif sensor_type == "temperature":
            value += 1.0 * tod

        return round(value, 2)

    def _pick_anomaly(self) -> tuple[str, float, str] | None:
        """按场景选择异常：none 不注入，auto 按概率随机，指定场景则每次都注入"""
        if self.scenario == "none":
            return None

        if self.scenario in SCENARIO_PRESETS:
            return SCENARIO_PRESETS[self.scenario]

        if random.random() > self.anomaly_rate:
            return None

        total_weight = sum(item[2] for item in ANOMALY_SCENARIOS)
        r = random.uniform(0, total_weight)
        cumulative = 0.0
        for sensor_type, value, weight, desc in ANOMALY_SCENARIOS:
            cumulative += weight
            if r <= cumulative:
                return sensor_type, value, desc
        return None

    def generate_data(self) -> dict:
        """生成一组完整的水质数据（字段与 SimulatorData 对齐）"""
        data = {
            "device_id": self.device_id,
            "product_id": "simulator",
        }

        anomaly = self._pick_anomaly()
        if anomaly:
            self.anomalies += 1

        for sensor_type in SENSOR_CONFIG:
            if anomaly and sensor_type == anomaly[0]:
                value = anomaly[1]
                print(f"[模拟器] [异常注入] {anomaly[2]} | {sensor_type}={value}")
            else:
                value = self._generate_value(sensor_type)
            data[sensor_type] = value

        self.tick += 1
        return data

    # ---------------- 上报 ----------------

    async def report(self) -> None:
        self.attempts += 1
        data = self.generate_data()

        if self.dry_run:
            print(f"[模拟器] [dry-run] {json.dumps(data, ensure_ascii=False)}")
            self.sent += 1
            return

        if not self.token and not await self.login():
            self.failed += 1
            return

        try:
            status, text = await self._post_data(data)

            # 令牌过期：重新登录后立即重试一次
            if status == 401:
                print("[模拟器] 令牌失效，重新登录 ...")
                self.token = ""
                if await self.login():
                    status, text = await self._post_data(data)

            now = datetime.now().strftime("%H:%M:%S")
            if status == 200:
                self.sent += 1
                print(
                    f"[模拟器] {now} | 上报成功 #{self.attempts} | "
                    f"DO={data.get('dissolved_oxygen')} T={data.get('temperature')} "
                    f"pH={data.get('ph_value')} NH3={data.get('ammonia_nitrogen')}"
                )
            else:
                self.failed += 1
                print(f"[模拟器] {now} | 上报失败 HTTP {status}: {text[:200]}")
                if self.verbose:
                    print(f"[模拟器] 请求体: {json.dumps(data, ensure_ascii=False)}")

        except asyncio.TimeoutError:
            self.failed += 1
            print(f"[模拟器] {datetime.now():%H:%M:%S} | 上报超时（{self.timeout}s）")
        except aiohttp.ClientError as exc:
            self.failed += 1
            print(f"[模拟器] {datetime.now():%H:%M:%S} | 网络错误: {exc}")
        except Exception as exc:  # noqa: BLE001 - 单次失败不退出循环
            self.failed += 1
            print(f"[模拟器] {datetime.now():%H:%M:%S} | 异常: {exc}")

    # ---------------- 主循环 ----------------

    def _print_banner(self, count: int, duration: float) -> None:
        if count:
            mode = f"共 {count} 次"
        elif duration:
            mode = f"持续 {duration:.0f} 秒"
        else:
            mode = "持续运行（Ctrl+C 停止）"
        extra = ""
        if self.scenario == "auto":
            extra = f"，随机异常概率 {self.anomaly_rate:.0%}"
        print("=" * 68)
        print(f"[模拟器] 目标地址 : {self.base_url}")
        print(f"[模拟器] 鱼塘/设备: {self.pond_id} / {self.device_id}")
        print(f"[模拟器] 上报间隔 : {self.interval}s（{mode}）")
        print(f"[模拟器] 异常策略 : {self.scenario}{extra}")
        if self.dry_run:
            print("[模拟器] 当前为 dry-run：只打印数据，不写入后端")
        print("=" * 68)

    def _print_summary(self) -> None:
        print(
            f"[模拟器] 结束 | 尝试 {self.attempts} 次，成功 {self.sent}，"
            f"失败 {self.failed}，异常注入 {self.anomalies} 次"
        )

    async def run(self, count: int = 0, duration: float = 0) -> int:
        self._print_banner(count, duration)
        await self._ensure_session()

        started = time.monotonic()
        try:
            # dry-run 只做本地数据预览，不访问后端
            if not self.dry_run:
                if not await self.check_server():
                    print("[模拟器] 无法连接后端，请依次确认：")
                    print("         1) 服务已启动：docker compose ps")
                    print("         2) 地址/端口正确：Nginx 8080，后端直连 8000")
                    print("         3) 云服务器安全组已放行对应端口")
                    return 2

                if not await self.login():
                    return 2

            while True:
                if count and self.attempts >= count:
                    break
                if duration and (time.monotonic() - started) >= duration:
                    break

                await self.report()

                if count and self.attempts >= count:
                    break
                if duration and (time.monotonic() - started) >= duration:
                    break

                await asyncio.sleep(self.interval)

            return 0 if self.failed == 0 else 1
        finally:
            await self.close()
            self._print_summary()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="向本地或远程渔业服务上报模拟水质数据",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--base-url", default=DEFAULT_BASE_URL,
        help="服务地址，支持 http://IP:8080（Nginx）或 http://IP:8000（后端），可省略 http://",
    )
    parser.add_argument("--username", default=DEFAULT_USERNAME, help="登录用户名")
    parser.add_argument("--password", default=DEFAULT_PASSWORD, help="登录密码（建议用环境变量 FISHERY_PASSWORD）")
    parser.add_argument("--pond-id", default="pond1", help="鱼塘 ID")
    parser.add_argument("--device-id", default="sim_dev_001", help="设备 ID")
    parser.add_argument("--interval", type=float, default=5.0, help="上报间隔（秒）")
    parser.add_argument("--anomaly-rate", type=float, default=0.05, help="auto 场景下的异常注入概率（0~1）")
    parser.add_argument(
        "--scenario", default="auto",
        choices=["auto", "none", *SCENARIO_PRESETS.keys()],
        help="异常策略：auto 随机 / none 全正常 / 或指定场景（每次都注入）",
    )
    parser.add_argument("--count", type=int, default=0, help="上报次数，0 表示一直运行")
    parser.add_argument("--duration", type=float, default=0, help="持续秒数，0 表示不限制")
    parser.add_argument("--timeout", type=float, default=10.0, help="单次请求超时（秒）")
    parser.add_argument("--insecure", action="store_true", help="跳过 HTTPS 证书校验（自签证书时使用）")
    parser.add_argument("--dry-run", action="store_true", help="只生成并打印数据，不写入后端")
    parser.add_argument("--verbose", action="store_true", help="失败时打印请求体")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.interval <= 0:
        parser.error("--interval 必须大于 0")
    if not 0 <= args.anomaly_rate <= 1:
        parser.error("--anomaly-rate 取值范围为 0~1")
    if args.count < 0 or args.duration < 0:
        parser.error("--count / --duration 不能为负数")

    try:
        base_url = normalize_base_url(args.base_url)
    except ValueError as exc:
        parser.error(str(exc))

    simulator = WaterQualitySimulator(
        pond_id=args.pond_id,
        device_id=args.device_id,
        base_url=base_url,
        interval=args.interval,
        anomaly_rate=args.anomaly_rate,
        scenario=args.scenario,
        username=args.username,
        password=args.password,
        timeout=args.timeout,
        insecure=args.insecure,
        dry_run=args.dry_run,
        verbose=args.verbose,
    )

    try:
        return asyncio.run(simulator.run(count=args.count, duration=args.duration))
    except KeyboardInterrupt:
        print("\n[模拟器] 已停止")
        return 130


if __name__ == "__main__":
    sys.exit(main())

"""Transaction client for the isolated Docker test-CC chain."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from pathlib import Path

CHAIN_ID = "cc-settlement-local-1"
DENOM = "ptestcc"
CODE_HASH = "13e7374ba699f850d4ab30ed9192cbeeff1afd3c60c88c07cbed1f23fea0367f"
_TX_LOCK = threading.Lock()


class TestChain:
    def __init__(self, path):
        config = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("测试链配置无效")
        network, self.contract, self.wallets = (config.get(key) for key in ("network", "contract", "wallets"))
        if (not isinstance(network, str) or not re.fullmatch(r"cc-test-[a-z0-9-]{1,23}", network)
                or not self._wallet(self.contract) or not isinstance(self.wallets, dict)
                or any(not re.fullmatch(r"[0-9a-f]{64}", key) or not self._wallet(wallet)
                       for key, wallet in self.wallets.items())
                or len(set(self.wallets.values())) != len(self.wallets)):
            raise ValueError("测试链配置无效")
        self.tools = f"{network}-tools"
        self.validator = f"{network}-v2"
        self.node = f"tcp://{self.validator}:26657"
        if self._docker("network", "inspect", "--format", "{{.Internal}}", network) != "true":
            raise ValueError("测试链必须使用隔离的 Docker 网络")
        self.height()
        codes = self._query("wasm", "list-code")["code_infos"]
        published = [str(code["code_id"]) for code in codes if code["data_hash"].lower() == CODE_HASH]
        if not any(self.contract in self._query("wasm", "list-contract-by-code", code)["contracts"]
                   for code in published):
            raise ValueError("本机测试链合约的代码摘要不匹配")

    @staticmethod
    def _wallet(address):
        return isinstance(address, str) and re.fullmatch(r"wasm1[02-9ac-hj-np-z]{38,64}", address)

    @staticmethod
    def _docker(*args):
        try:
            result = subprocess.run(
                ["docker", *args], capture_output=True, text=True, encoding="utf-8", timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise TimeoutError("本机测试链命令超时") from error
        if result.returncode:
            raise ConnectionError("本机测试链命令失败")
        return result.stdout.strip()

    def _cli(self, *args):
        return json.loads(self._docker(
            "exec", self.tools, "wasmd", *args, "--home", "/lab/v1", "--node", self.node, "-o", "json",
        ))

    def _query(self, *args):
        return self._cli("query", *args)

    def height(self):
        status = json.loads(self._docker(
            "exec", self.tools, "wget", "-q", "-T", "3", "-O", "-",
            f"http://{self.validator}:26657/status",
        ))["result"]
        if status["node_info"]["network"] != CHAIN_ID:
            raise ValueError("测试链 ID 不匹配")
        return int(status["sync_info"]["latest_block_height"])

    def order(self, order):
        query = json.dumps({"order": {"order": order}}, separators=(",", ":"))
        return self._query("wasm", "contract-state", "smart", self.contract, query)["data"]

    def balance(self, address):
        rows = self._query("bank", "balances", address)["balances"]
        return next((int(row["amount"]) for row in rows if row["denom"] == DENOM), 0)

    def test_wallet(self, name):
        return self._docker("exec", self.tools, "wasmd", "keys", "show", name, "-a",
                            "--keyring-backend", "test", "--home", "/lab/v1")

    def execute(self, action, payload, *, amount=0):
        with _TX_LOCK:
            self.height()
            flags = ("--amount", f"{amount}{DENOM}") if amount else ()
            message = json.dumps({action: payload}, separators=(",", ":"))
            sent = self._cli(
                "tx", "wasm", "execute", self.contract, message, *flags,
                "--from", "buyer" if action == "reserve" else "meter", "--keyring-backend", "test",
                "--chain-id", CHAIN_ID, "--gas", "3000000", "--broadcast-mode", "sync", "-y",
            )
            if sent["code"]:
                raise ValueError("测试链未接受订单交易")
            tx = sent["txhash"]
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                try:
                    result = self._query("tx", tx)
                except ConnectionError:
                    time.sleep(0.4)
                    continue
                if result["code"]:
                    raise ValueError("测试合约拒绝了订单状态变更")
                return tx
            raise TimeoutError("测试链交易确认超时")

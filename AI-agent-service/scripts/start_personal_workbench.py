"""Open a source personal-WeChat workbench without restarting enterprise routing."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import sys
import webbrowser

# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "repository": str(Path(__file__).resolve().parents[1]),
    "data_root": str(Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AI-SCRM"),
    "runtime_url": "http://192.168.24.70:18101",
}
# ========================================================================


def main(argv=None) -> int:
    """Preview by default; --execute provisions only the sole online personal account."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=USER_CONFIG["repository"])
    parser.add_argument("--data-root", default=USER_CONFIG["data_root"])
    parser.add_argument("--runtime-url", default=USER_CONFIG["runtime_url"])
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--report-file", default="")
    args = parser.parse_args(argv)
    repo, data = Path(args.repository).resolve(), Path(args.data_root).resolve()
    sys.path.insert(0, str(repo))
    from scrm_account_manager import AccountManager, USER_CONFIG as manager_config, show_manager
    from scrm_personal_wechat import PersonalWeChatClient

    # Read-only discovery must precede registry creation or process startup.
    directory = PersonalWeChatClient(manager_config["shared_weling_endpoint"]).online_clients()
    if not args.execute:
        print(json.dumps({"preview": True, "online_accounts": len(directory),
                          "callback_port": manager_config["personal_callback_port"]}))
        return 0
    if len(directory) != 1:
        raise RuntimeError("需要恰好一个在线个人微信；多个账号请在源码多账户管理器中选择")
    # Use the selected account's protected store or an explicit environment
    # override. A local Runtime's key may not authorize the configured server.
    manager = AccountManager(repo, data)
    matches = [row for row in manager.list_accounts() if row["channel"] == "personal"
               and row.get("weling_user_id") == directory[0]["user_id"]]
    if len(matches) > 1:
        raise RuntimeError("个人微信存在多个绑定，请在管理器中检查")
    if matches:
        account = matches[0]
        if manager.runtime.processes.health(account["instance_id"])["healthy"]:
            with socket.create_connection(("127.0.0.1", manager_config["personal_callback_port"]), timeout=2):
                webbrowser.open(account["scrm_url"])
                return 0
        binding_id = account["binding_id"]
    else:
        binding = manager.create_shared_account(directory[0]["user_id"], channel="personal")
        binding_id = binding["binding_id"]
        account = manager._account(binding_id)
        config_path = Path(account["base_dir"]) / "customer_service_config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["ai_runtime_url"] = args.runtime_url
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    result = manager.start_scrm(binding_id)
    report = {"healthy": bool(result.get("healthy")), "workbench_url": result["scrm_url"],
              "callback_url": f"http://127.0.0.1:{manager_config['personal_callback_port']}/personal-wx/callback",
              "source_mode": True, "automatic_delivery": False}
    if args.report_file:
        Path(args.report_file).write_text(json.dumps(report, indent=2), encoding="utf-8")
    webbrowser.open(result["scrm_url"])
    return show_manager(manager, initialize_wecom=False)


if __name__ == "__main__":
    raise SystemExit(main())

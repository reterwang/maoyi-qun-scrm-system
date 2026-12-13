"""Assemble a private portable SCRM bundle without copying customer data."""

import argparse
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "version": "1.0.75",
    "portable_dir": "dist/portable-1.0.75/AI-SCRM-1.0.75",
    "output_parent": r"C:\Users\Public\报价数据",
    "bundle_suffix": "侠客汇小二迁移包",
    "runtime_env": "",  # Explicit private service configuration; never logged.
    "handoff_runtime_env": "",  # Read only FEISHU_HANDOFF_APP_SECRET from this optional source.
    "compression_level": 6,
    "shared_api_port": 18160,
    "shared_callback_url": "http://127.0.0.1:18079/wecom",
}
# ========================================================================

README = """AI-SCRM 1.0.75 完整运行包

一、启动
1. 将整个文件夹放在本地磁盘；如果拿到 ZIP，请先完整解压。
2. 双击根目录“启动SCRM.bat”（等同于 程序/Launcher.exe）。
3. 在管理器点“启动微灵”，登录企微账号，再点“新建账户”从已登录列表选择账号，最后“进入工作台”。
4. 使用管理器显示的工作台地址；其他电脑可通过同一局域网访问对应地址。
目标电脑不需要安装 Python，仍需要安装与微灵兼容的企业微信客户端。
所有账户共用一个微灵进程：API 固定 18160，统一回调 18079；工作台端口自动分配。
主界面保留启动微灵、新建账户、进入工作台、停止服务、同步账号。
编辑绑定、飞书设置、连接诊断和删除账户统一放在“更多设置”。
旧独立实例显示“待重新绑定企微”时，通过更多设置 → 编辑账户绑定选择已登录企微；原工作台端口和数据保留。
公共客户池采用“先领取成功的企微负责”：归属固定，加人、打招呼、挑货消息和飞书回填由同一账户执行。
飞书客户维表需有文本字段“负责企微”“负责企微ID”；本次已在当前使用的表中补齐。
同一台电脑的所有管理器实例共用 multi-account/customer-ownership.sqlite。其他电脑需要统一协调服务后才能共用同一客户池。
重复 UID、旧多账户执行冲突和发送结果未知的客户会停止自动处理，需人工核查。
原有认证、AI Runtime、云同步等服务仍需在当前内网可访问；这些服务没有被改成离线服务。

二、加人参数入口
工作台 → 加人监测 → 参数设置 → 加人配置。
可调整自动开关、允许真实加人、每日申请上限、单批人数、批次周期、
申请间隔、客户冷却、连续失败阈值、执行星期和时间段。保存后无需重启。
默认每日 50 次、单批 20 人、60 分钟一批、申请间隔 8～15 秒。
每日额度按真实申请尝试计数（接口失败和超时也计入）；默认前三批最多 20、20、10 次。
搜索失败、未实际调用的取消和冷却拦截不扣额度。
人工触发同样受额度、账号核验、间隔和暂停限制。

三、数据和升级
本包是新程序目录，不包含客户数据库、登录会话、账号注册表、日志及旧 EXE 备份。
同一 Windows 用户下，管理器使用已有的 %LOCALAPPDATA%/AI-SCRM 多账户数据。
切换前请先停止旧管理器中的后台实例并关闭旧管理器，再从本包启动。
否则旧实例仍在运行，页面可能继续显示旧版本。
工作台版本应显示 1.0.75。本次沿用最新客户端功能，并按要求使用 1.0.75 交付版本号。
旧包文件夹虽叫 1.0.74，其内部已有 1.0.101 更新；本包保留这些已有功能并增加加人控制。
本包不会自动发布到共享更新目录。更新检查仍沿用原服务，请核对版本后再安装其他更新。
新电脑需重新登录/绑定自己的企微账号；复制程序目录不会自动迁移客户数据或登录状态。
如需迁移已有多账户数据，应在所有实例停止后另行备份和迁移 AI-SCRM 数据目录。

四、恢复旧程序
停止本包启动的实例，关闭管理器，重新从保留的旧包启动。
保留已有配置、业务数据库及新增 contact-guard.sqlite 账本。
旧程序会忽略新配置项，同时也不具备本次新增的发送保护。

五、验证说明
已完成加人专项回归、配置界面验证及独立测试数据下的冻结 EXE 启动验证。
没有用真实客户执行加人或发送消息。
当前源码全量测试仍有 41 项原有失败，与修改前失败名称一致；不能视为全量通过。
详见“加人配置说明.md”。
"""


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def configure_shared_weiling(path):
    expected = {"port": ("Port", str(USER_CONFIG["shared_api_port"])),
                "callbackurl": ("CallbackUrl", USER_CONFIG["shared_callback_url"])}
    lines, seen = [], set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key = line.split("=", 1)[0].strip().lower()
        if key in expected:
            name, value = expected[key]
            lines.append(f"{name}={value}")
            seen.add(key)
        else:
            lines.append(line)
    for key in expected.keys() - seen:
        name, value = expected[key]
        lines.append(f"{name}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def merge_handoff_environment(runtime_env, handoff_env):
    lines = runtime_env.read_text(encoding="utf-8-sig").splitlines()
    if not handoff_env:
        return "\n".join(lines) + "\n"
    secret_line = next((line.strip() for line in handoff_env.read_text(encoding="utf-8-sig").splitlines()
                        if line.strip().startswith("FEISHU_HANDOFF_APP_SECRET=")), "")
    if not secret_line or not secret_line.split("=", 1)[1].strip():
        raise ValueError("Dedicated handoff credential is missing from the selected source")
    lines = [line for line in lines if not line.strip().startswith("FEISHU_HANDOFF_APP_SECRET=")]
    lines.append(secret_line)
    return "\n".join(lines) + "\n"


def main():
    repo = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default=USER_CONFIG["version"])
    parser.add_argument("--portable-dir", default=USER_CONFIG["portable_dir"])
    parser.add_argument("--output-parent", default=USER_CONFIG["output_parent"])
    parser.add_argument("--runtime-env", default=USER_CONFIG["runtime_env"])
    parser.add_argument("--handoff-runtime-env", default=USER_CONFIG["handoff_runtime_env"])
    parser.add_argument("--bundle-suffix", default=USER_CONFIG["bundle_suffix"])
    args = parser.parse_args()
    portable = Path(args.portable_dir)
    if not portable.is_absolute():
        portable = repo / portable
    bundle = Path(args.output_parent).resolve() / f"AI-SCRM-{args.version}-{args.bundle_suffix}"
    archive = bundle.with_name(bundle.name + ".zip")
    if bundle.exists() or archive.exists():
        raise FileExistsError("Target bundle or archive already exists; refusing to replace it")
    required = ["SCRM.exe", "Launcher.exe", "Update.exe", "StartWeiling.bat",
                "start_weiling_manual.ps1", ".env.example", "manifest.json",
                "weiling/Weiling.exe", "weiling/Loader.dll", "weiling/Helper_5.0.0.6008.dll", "weiling/config.ini"]
    for item in required:
        if not (portable / item).is_file():
            raise FileNotFoundError(f"Required component missing: {item}")
    manifest = json.loads((portable / "manifest.json").read_text(encoding="utf-8-sig"))
    if manifest["version"] != args.version:
        raise ValueError("Portable manifest does not match requested version")
    runtime_env = Path(args.runtime_env) if args.runtime_env else None
    if runtime_env and not runtime_env.is_file():
        raise FileNotFoundError("Explicit private runtime environment file is unavailable")
    handoff_env = Path(args.handoff_runtime_env) if args.handoff_runtime_env else None
    if handoff_env and not runtime_env:
        raise ValueError("A base runtime environment must be selected before adding handoff credentials")
    runtime_text = merge_handoff_environment(runtime_env, handoff_env) if runtime_env else None
    program = bundle / "程序"
    program.mkdir(parents=True)
    for item in required:
        target = program / item
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(portable / item, target)
    configure_shared_weiling(program / "weiling/config.ini")
    if runtime_env:
        (program / ".env").write_text(runtime_text, encoding="utf-8")
    shutil.copy2(repo / "THIRD_PARTY_NOTICES.txt", program / "THIRD_PARTY_NOTICES.txt")
    shutil.copy2(repo / "docs/contact-controls-1.0.75.md", bundle / "加人配置说明.md")
    metrics_doc = repo / f"docs/monitor-metrics-{args.version}.md"
    if not metrics_doc.is_file():
        metrics_doc = repo / "docs/monitor-metrics-1.0.77.md"
    if metrics_doc.is_file():
        shutil.copy2(metrics_doc, bundle / "运行汇总说明.md")
    binding_doc = repo / f"docs/client-rebind-{args.version}.md"
    if not binding_doc.is_file():
        binding_doc = repo / "docs/client-rebind-1.0.78.md"
    if binding_doc.is_file():
        shutil.copy2(binding_doc, bundle / "账号绑定说明.md")
    ticket_doc = repo / f"docs/empty-ticket-{args.version}.md"
    if not ticket_doc.is_file():
        ticket_doc = repo / "docs/empty-ticket-1.0.79.md"
    if ticket_doc.is_file():
        shutil.copy2(ticket_doc, bundle / "空Ticket兼容说明.md")
    recovery_doc = repo / f"docs/contact-recovery-{args.version}.md"
    if recovery_doc.is_file():
        shutil.copy2(recovery_doc, bundle / "加人自动恢复与重试说明.md")
    feishu_doc = repo / "docs/feishu-handoff-1.0.80.md"
    if feishu_doc.is_file():
        shutil.copy2(feishu_doc, bundle / "飞书通知配置说明.md")
    readme = README.replace("1.0.75", args.version)
    if runtime_env:
        readme += "\n本包沿用原包的私有服务连接配置（程序/.env），适用于当前内网环境。\n"
    (bundle / "使用说明.txt").write_text(readme, encoding="utf-8-sig")
    (bundle / "启动SCRM.bat").write_text(
        '@echo off\nchcp 65001 >nul\nstart "" /D "%~dp0程序" "%~dp0程序\\Launcher.exe"\n',
        encoding="utf-8", newline="\r\n")
    manifest.update({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "distribution": "private-complete-portable",
        "source_baseline": "1.0.101 + contact controls + shared Weiling manager + fixed customer ownership",
        "customer_owner_policy": "first-successful-claim-fixed",
        "manager_mode": "shared-weiling",
        "shared_weiling_api_port": USER_CONFIG["shared_api_port"],
        "shared_callback_url": USER_CONFIG["shared_callback_url"],
        "private_runtime_configuration": bool(runtime_env),
        "customer_data_included": False,
        "source_sha256": {name: digest(repo / name) for name in [
            "wecom_customer_service_demo.py", "scrm_contact_guard.py", "scrm_contact_retry.py", "scrm_proactive_pipeline.py",
            "scrm_instance_runtime.py", "scrm_runtime_auth.py", "scrm_launcher.py",
            "scrm_account_manager.py", "instance_registry.py", "scrm_weling_clients.py", "scrm_customer_ownership.py", "scrm_lifecycle.py",
            "scrm_high_intent_adapters.py", "scrm_feishu_settings.py", "scrm_updater.py", "scrm_operations.py", "scrm_operations_ui.py", "scrm_monitor_metrics.py",
            "customer_service_schema.sql"]},
        "files": {p.relative_to(program).as_posix(): {"size": p.stat().st_size, "sha256": digest(p)}
                  for p in sorted(program.rglob("*")) if p.is_file() and p.name != "manifest.json"},
    })
    (program / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    with ZipFile(archive, "x", ZIP_DEFLATED, compresslevel=USER_CONFIG["compression_level"]) as zipped:
        for file in sorted(bundle.rglob("*")):
            if file.is_file():
                zipped.write(file, file.relative_to(bundle.parent).as_posix())
    with ZipFile(archive) as zipped:
        if zipped.testzip() is not None:
            raise ValueError("Archive CRC validation failed")
    print(json.dumps({"bundle": str(bundle), "archive": str(archive),
                      "archive_sha256": digest(archive), "version": args.version}, ensure_ascii=False))


if __name__ == "__main__":
    main()

import pandas as pd
import requests
import time
import os

# ================= 配置区 =================
# 同步模式选择：
# "FULL"        -> 全量同步：先删除本地记录的所有历史字段，再推送当前 Excel 的所有字段。
# "INCREMENTAL" -> 增量同步：不删除任何旧数据，直接推送当前 Excel。（利用 Upsert 机制：已有字段会被修改覆盖，新字段会被新增）
SYNC_MODE = "FULL"  

UPSERT_URL = "http://api.zhuaninc.com/api/rag/batchUpsertDoc"
DELETE_URL = "http://api.zhuaninc.com/api/rag/deleteDoc"
RAG_TOKEN = os.environ.get("RAG_TOKEN", "")

# Excel 模板路径与历史 ID 记录文件
FILE_PATH = r"C:\Users\admin\Desktop\文档\数据字典（新）.xlsx"
ID_RECORD_FILE = "synced_sql_metadata_ids.txt"

MAX_BATCH = 100     # 文档限制最大100
WAIT_SECONDS = 15   # 每一批次后的硬性等待时间
# ==========================================

def send_request_with_retry(url, payload, action_name="操作"):
    """通用请求函数：如果接口返回正在构建（非0且非-41005），则持续等待并重试"""
    retry_count = 0
    while True:
        try:
            resp = requests.post(url, json=payload, timeout=60)
            res_json = resp.json()
            res_code = res_json.get("respCode")
            
            if res_code == 0 or res_code == -41005:
                if res_code == -41005:
                    print(f"   ℹ️  {action_name}: 网关超时(-41005)，但数据已接纳，继续后续流程。")
                return True
            
            retry_count += 1
            print(f"   🏗️  {action_name}提示正在构建或繁忙(Code:{res_code})。已等待 {retry_count * WAIT_SECONDS}s，继续重试...")
            time.sleep(WAIT_SECONDS)
            
        except Exception as e:
            print(f"   ❌ 网络异常: {e}，10秒后尝试重新连接...")
            time.sleep(10)

def process_delete():
    """分批删除旧的字段定义"""
    if not os.path.exists(ID_RECORD_FILE):
        print(f"[{time.strftime('%H:%M:%S')}] ℹ️ 无本地 ID 记录，跳过删除步骤。")
        return
    
    with open(ID_RECORD_FILE, "r", encoding="utf-8") as f:
        old_ids = [line.strip() for line in f.readlines() if line.strip()]
    if not old_ids: return

    print(f"[{time.strftime('%H:%M:%S')}] 🗑️ 正在执行【全量模式】，开始分批删除旧字典数据 (共 {len(old_ids)} 条)...")
    for i in range(0, len(old_ids), MAX_BATCH):
        batch = old_ids[i : i + MAX_BATCH]
        payload = {
            "logStr": f"DEL_{int(time.time())}_{i}",
            "token": RAG_TOKEN,
            "request": {"idList": batch}
        }
        
        success = send_request_with_retry(DELETE_URL, payload, action_name=f"删除第{i//MAX_BATCH + 1}批")
        if success:
            print(f"   ✅ 删除批次 {i//MAX_BATCH + 1} 完成")
            time.sleep(WAIT_SECONDS)

def process_upsert():
    """分批推送新的字段定义"""
    print(f"[{time.strftime('%H:%M:%S')}] 🧹 正在从 Excel 读取并解析数据字典...")
    try:
        df = pd.read_excel(FILE_PATH) 
    except Exception as e:
        print(f"❌ 读取 Excel 失败: {e}")
        return

    all_items = []
    current_ids = []
    
    for _, row in df.iterrows():
        table_name = str(row.get('所属表名', '')).strip()
        field_name = str(row.get('字段名', '')).strip()
        
        if not table_name or not field_name or table_name.lower() == 'nan': 
            continue
            
        m_id = f"{table_name}_{field_name}"
        current_ids.append(m_id)

        synonyms = row['同义提问词'] if pd.notna(row.get('同义提问词')) else '暂无'
        logic = row['核心加工逻辑'] if pd.notna(row.get('核心加工逻辑')) else '直接取值'
        sql_exp = row['SQL使用示例'] if pd.notna(row.get('SQL使用示例')) else f"SELECT {field_name} FROM {table_name} LIMIT 10;"

        lines = [
            f"### 【字段定义：{field_name}】\n",
            f"- **字段名称**: {field_name}",
            f"- **业务含义**: {row.get('业务定义', '未知')}",
            f"- **适用表名**: {table_name}",
            f"- **同义提问词**: {synonyms}",
            f"- **详细加工逻辑**: {logic}"
            #f"- **SQL使用示例**: {sql_exp}"
        ]
        
        all_items.append({"id": m_id, "content": "\n".join(lines)})

    total = len(all_items)
    if total == 0:
        print("⚠️ 没有解析到有效的数据，请检查 Excel 格式。")
        return

    print(f"[{time.strftime('%H:%M:%S')}] 🚀 开始分批推送数据字典 (总计 {total} 条，每批 {MAX_BATCH} 条)...")

    for i in range(0, total, MAX_BATCH):
        batch = all_items[i : i + MAX_BATCH]
        payload = {
            "logStr": f"UP_{int(time.time())}_{i}",
            "token": RAG_TOKEN,
            "request": {"items": batch}
        }
        
        success = send_request_with_retry(UPSERT_URL, payload, action_name=f"推送第{i//MAX_BATCH + 1}批")
        if success:
            print(f"   ✅ 推送批次 {i//MAX_BATCH + 1} 成功 ({min(i+MAX_BATCH, total)}/{total})")
            if i + MAX_BATCH < total:
                time.sleep(WAIT_SECONDS)

    # 无论全量还是增量，推送完后都要将最新的 Excel ID 列表保存下来，作为下一次的基础
    with open(ID_RECORD_FILE, "w", encoding="utf-8") as f:
        for nid in current_ids: 
            f.write(f"{nid}\n")
    print(f"[{time.strftime('%H:%M:%S')}] 💾 {ID_RECORD_FILE} 已更新，记录了当前最新的 {len(current_ids)} 个字段 ID。")


if __name__ == "__main__":
    if not RAG_TOKEN:
        raise RuntimeError("缺少 RAG_TOKEN，请通过环境变量提供，禁止写入脚本。")
    start_time = time.time()
    
    print(f"============== 当前运行模式: {SYNC_MODE} ==============")
    
    if SYNC_MODE == "FULL":
        # 全量模式：先清空旧数据
        process_delete()
    elif SYNC_MODE == "INCREMENTAL":
        # 增量模式：跳过清理
        print(f"[{time.strftime('%H:%M:%S')}] ⏭️ 增量模式：跳过清理旧数据，直接利用 Upsert 覆盖/新增当前内容。")
    else:
        print(f"❌ 错误的模式配置: {SYNC_MODE}，请使用 'FULL' 或 'INCREMENTAL'")
        exit(1)
        
    # 推送当前数据
    process_upsert()
    
    end_time = time.time()
    duration = int(end_time - start_time)
    print(f"\n✨ 同步流程结束！总耗时: {duration // 60}分{duration % 60}秒")

# -*- coding: utf-8 -*-
import requests
import re
import pandas as pd
import os
import json
import time

# ================= ⚙️ 全局配置区 ⚙️ =================

# --- 1. 自动化运行模式配置 ---
# RUN_MODE = 1 : 全流程跑 (拉取线上数据 -> 规则清洗打标 -> AI风控判决)
# RUN_MODE = 2 : 读本地跑 (直接读取本地清洗好的 CSV -> AI风控判决)
RUN_MODE = 2 
LOCAL_CSV_PATH = r"C:\Users\admin\Desktop\文档\Python_code\精细化打标后_会话数据.csv"  # 仅在 RUN_MODE = 2 时生效

# 💡 调试专用：限制最大处理的会话数量 (填 0 或 None 代表处理全部数据)
DEBUG_MAX_ROWS = 3

# --- 2. RAG 数据获取配置 ---
SEARCH_URL = "http://zzai.zhuaninc.com/rag/api/service/retriever/search"
RAG_TOKEN = os.environ.get("RAG_TOKEN", "")
TARGET_ID = "DOC_735569_DATA_LINK" 

# --- 3. 阈值与规则词库配置 ---
MIN_NORMAL_MSGS = 8  # 【普通日常】阈值：至少需要8句话交互
MIN_RISK_MSGS = 3    # 【风控/辱骂】阈值：达到3句话且包含敏感词即抓取

RISK_KEYWORDS = [
    '发货', '不发', '退款', '退货', '骗', '报警', '客服', '维权', 
    '平台', '智障', '转账', '没收到', '假货', '瑕疵', '暗病', '催', '太慢','到手刀','打款',
    '举报','投诉','没有收到'
]
ABUSIVE_KEYWORDS = [
    '骗子', '垃圾', '废物', '脑残', '傻逼', '有病', '坑人', 
    '死骗', '全家', '神经病', '滚', '恶心', '无赖', '不要脸', '特么', '妈的', '草泥马'
]

RISK_PATTERN = re.compile('|'.join(RISK_KEYWORDS))
ABUSIVE_PATTERN = re.compile('|'.join(ABUSIVE_KEYWORDS))

# --- 4. AI 接口配置 ---
AI_API_URL = "http://algoagent.zhuaninc.com/algo/chat/completions"
AI_TOKEN = os.environ.get("AI_TOKEN", "")
TARGET_MODEL = "Doubao-pro-32k"                      # 推荐用于风控批量判断的模型
#TARGET_MODEL = "glm-5.1" 
#TARGET_MODEL = "deepseek-chat"  
#TARGET_MODEL = "MiniMax/MiniMax-M2.7" 
#TARGET_MODEL = "kimi-k2.6" 
#TARGET_MODEL="qwen3.5-flash"

# ====================================================


def process_chat_data(csv_text):
    print(f"⏳ 正在执行双重阈值过滤 (普通≥{MIN_NORMAL_MSGS}句, 风险≥{MIN_RISK_MSGS}句)...")
    lines = csv_text.strip().splitlines()
    if not lines: return pd.DataFrame()

    header_line = lines[0]
    delimiter = '\t' if '\t' in header_line else ','
    
    parsed_data = []
    for line in lines:
        if not line.strip(): continue
        parts = line.split(delimiter, 4)
        if len(parts) == 5: parsed_data.append(parts)

    if len(parsed_data) < 2: return pd.DataFrame()
        
    df = pd.DataFrame(parsed_data[1:], columns=parsed_data[0])
    df = df.sort_values(by=['orig_session_id', 'send_date'])

    results = []
    
    print("🏷️ 开始执行：清洗广告、还原跨天对话、并进行意图打标...")
    for session_id, group in df.groupby('orig_session_id'):
        valid_messages = []
        speakers = set()
        
        for _, row in group.iterrows():
            date = row['send_date']
            raw_context = str(row['full_chat_context'])
            messages = raw_context.split('||')
            
            for msg in messages:
                msg = msg.replace('[图片消息]', '').strip()
                if not msg: continue
                    
                match = re.search(r'\]\s*(.*?):\s*(.*)', msg)
                if match:
                    speaker = match.group(1).strip()
                    content = match.group(2).strip()
                    
                    if not content or len(content) > 150: 
                        continue
                    
                    speakers.add(speaker)
                    valid_messages.append(f"【{date}】{msg}")
        
        # 1. 如果是单向自言自语，直接跳过
        if len(speakers) < 2:
            continue
            
        merged_text = "\n".join(valid_messages)
        msg_count = len(valid_messages)
        
        # 2. 打标逻辑
        tags = []
        if RISK_PATTERN.search(merged_text):
            tags.append("履约风险")
        if ABUSIVE_PATTERN.search(merged_text):
            tags.append("激烈辱骂")
            
        # 3. 阈值判断
        if tags:
            if msg_count < MIN_RISK_MSGS:
                continue # 风控底线没达到，跳过
            final_tag = " | ".join(tags)
        else:
            if msg_count < MIN_NORMAL_MSGS:
                continue # 普通闲聊没达到底线，跳过
            final_tag = "普通日常"
            
        # 4. 结果搜集
        results.append({
            'orig_session_id': session_id,
            'tag': final_tag,
            'msg_count': msg_count,
            'merged_chat_context': merged_text
        })

    final_df = pd.DataFrame(results)
    return final_df

def get_data():
    """获取数据、清洗打标，并返回可供AI处理的 DataFrame"""
    headers = {"Content-Type": "application/json", "token": RAG_TOKEN}
    res = requests.post(SEARCH_URL, headers=headers, json={"query": TARGET_ID}).json()
    if res.get("respCode") != 0 or not res.get("respData"): 
        print("❌ 数据接口请求失败。")
        return None
    
    target_url = None
    for item in res["respData"]:
        content = item.get("content", "")
        match = re.search(r'https?://[^\s"\'<>]+', TARGET_ID in content and content or "")
        if match:
            target_url = match.group(0).replace("xinghe-storage", "xinghe-store")
            break
            
    if not target_url: 
        print("❌ 未能提取到有效的下载链接。")
        return None

    print(f"✅ 获取链接成功: {target_url}")
    resp = requests.get(target_url, timeout=30)
    resp.encoding = resp.apparent_encoding 
    
    final_df = process_chat_data(resp.text.strip())
    
    if final_df.empty:
        print("⚠️ 过滤条件过于严格，数据全被筛掉了，建议调低阈值。")
        return None

    output_filename = "精细化打标后_会话数据.csv"
    final_df = final_df.sort_values(by=['tag', 'msg_count'], ascending=[False, False])
    final_df.to_csv(output_filename, index=False, encoding='utf-8-sig')
    
    print("="*50)
    print("📊 经过双重阈值过滤后的分布统计：")
    print(final_df['tag'].value_counts())
    print("\n💾 中间清洗结果已保存至:", os.path.abspath(output_filename))
    print("="*50)
    
    return final_df


def call_ai_risk_assessment(session_id, chat_context):
    """调用大模型对单条聊天记录进行履约风险评估"""
    
    # 1. 严格按照官方 demo 拼装 Headers
    headers = {
        "Content-Type": "application/json",
        "token": AI_TOKEN,
        # 👇 必须填 scene 字段，否则会报 invalid_request
        #"scene": "risk_assessment" # 你可以把这个改成你们组规定的场景名
    }
    
    system_prompt = """你是一个专业的电商平台风控审核专家，专门基于聊天记录识别交易履约风险。
请严格依据以下规则，分析用户提供的买卖双方完整聊天记录，评估并输出针对 **“本次交易”** 的履约与服务风险判定。

### **一、核心风险特征与具体判定标准**

请仅针对以下明确定义的风险特征进行评估，并注意关联性与组合情况：

1.  **售后争议风险**
    *   **具体表现**：聊天内容中出现明确的投诉、指责、威胁（如“我要投诉你”、“我要找平台客服介入”、“差评”、“举报”）、或要求对方提供超出常规交易范围的举证（如反复索要非必要的资质证明）。
    *   **认定条件**：一方明确提出，且该诉求直接关联本次交易的商品或服务。

2.  **拖延发货/履约风险**
    *   **具体表现**：
        *   买家明确询问或催促发货/提供服务后，卖家**未在24小时内**给出明确的发货时间或解决方案。
        *   卖家以“缺货”、“调试中”、“暂时发不了”等理由推脱，且**未主动提供新的履约时间点或替代方案**。
        *   针对买家连续两次（或以上）的合理催促，卖家回复内容空洞（如“好的”、“再看看”）或无实质进展更新。
    *   **注意**：双方仅就“何时发货”进行一次性常规询问与答复，不视为风险。

3.  **沟通态度风险**
    *   **具体表现**：
        *   **态度恶劣**：使用辱骂性词汇（如带有人身攻击性质的词语）、嘲讽、威胁性语言。
        *   **失联嫌疑**：在交易关键议题（如售后问题、发货延迟争议）提出后，一方在**超过24小时**内未作任何回应，且在此期间对方有主动联系行为。

4.  **拒绝售后风险**
    *   **具体表现**：买方已提供具体证据（如图片、视频）证明商品存在“货不对板”、“功能损坏”等问题，卖方在**承认问题存在或未否认证据**的前提下，明确拒绝退款、换货或维修等售后方案。

### **二、风险评估与输出规则**

**【风险评估逻辑】**
*   若聊天记录中**完全不涉及**以上四条特征中的任何一点，判定为“正常交流”。
*   若涉及**任一特征**，则根据其严重程度与组合情况判定风险等级：
    *   **高风险**：同时涉及2种及以上风险特征；或涉及单一特征但情节严重（如激烈辱骂、明确拒绝已有证据的售后）。
    *   **中风险**：涉及单一风险特征，且情节明确但未激化（如已出现投诉言语但对方仍在沟通，或发货拖延已超48小时但卖家有解释）。
    *   **低风险**：出现风险特征的轻微苗头或孤立语句，但未形成争议焦点（如用户仅一次提及“再不发货就找客服了”，但随后转入正常沟通）。

**【输出格式严格要求】**
1.  你必须且只能输出一个**合法的JSON对象**。
2.  严禁输出任何Markdown标记（如 ```json）或额外的解释说明。

**【JSON输出格式】**
```json
{
  "risk_level": "高风险" | "中风险" | "低风险" | "无风险",
  "risk_type": ["拖延发货", "态度恶劣", "售后争议", "拒绝售后", "正常交流"],
  "reason": "风险判定理由的简述，必须包含从聊天记录中提取的一句最核心、最能直接证明风险的原始对话原文（需用引号标注）。"
}
```
**注意**：`risk_type`字段是一个数组，需列出所有识别到的具体风险类型，注意风险类型无需用引号标注。如无风险，则数组为`[正常交流]`，且风险类型不需要用引号标注。
"""

    # 2. 严格按照官方 demo 拼装 Payload，去掉 temperature 和 stream
    request_data = {
        "model": TARGET_MODEL, # 依然使用你在头部配置的模型
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"会话ID：{session_id}\n聊天内容：\n{chat_context}"}
        ]
    }

    try:
        # 为了绝对安全，像 demo 一样用 json.dumps 转成字符串发 data
        import json
        body = json.dumps(request_data)
        
        response = requests.post(AI_API_URL, headers=headers, data=body, timeout=60)
        response.raise_for_status() 
        
        res_json = response.json()
        
        # 拦截接口返回的业务报错
        if 'choices' not in res_json:
            print(f"⚠️ 拦截到异常！接口实际返回的内容是: {res_json}")
            return {
                "risk_level": "判断失败",
                "risk_type": "接口返回异常",
                "reason": str(res_json)
            }
            
        model_reply = res_json['choices'][0]['message']['content'].strip()
        
        # 兼容处理 Markdown json 块格式
        if model_reply.startswith("```json"):
            model_reply = model_reply[7:]
        if model_reply.endswith("```"):
            model_reply = model_reply[:-3]
            
        risk_result = json.loads(model_reply.strip(),strict=False)
        return risk_result
        
    except Exception as e:
        print(f"❌ 会话 {session_id} 调用大模型失败: {e}")
        return {
            "risk_level": "判断失败",
            "risk_type": "系统异常",
            "reason": str(e)
        }
        


def batch_process_risk(data_input):
    """批量调用 AI 接口进行处理"""
    
    # === 处理数据读取与行数限制 ===
    nrows_limit = DEBUG_MAX_ROWS if (DEBUG_MAX_ROWS and DEBUG_MAX_ROWS > 0) else None
    
    if isinstance(data_input, str):
        if not os.path.exists(data_input):
            print(f"❌ 找不到本地文件: {data_input}")
            return
        print(f"📂 正在从本地文件加载数据: {data_input}")
        
        # 本地读取时直接限制行数，提升效率
        filtered_df = pd.read_csv(data_input, nrows=nrows_limit)
    else:
        filtered_df = data_input
        # DataFrame 传入时，使用 head 进行截断
        if nrows_limit:
            filtered_df = filtered_df.head(nrows_limit)
            
    required_cols = ['orig_session_id', 'merged_chat_context', 'msg_count', 'tag']
    if not all(col in filtered_df.columns for col in required_cols):
        print(f"❌ 数据缺少必要的列！请确保表格包含: {required_cols}")
        return

    if nrows_limit:
        print(f"\n🐛 调试模式开启: 已限制最多处理 {nrows_limit} 条数据。")

    print(f"🚀 开始调用 {TARGET_MODEL} 大模型进行风控评估，共计 {len(filtered_df)} 条数据...")
    
    results = []
    
    for index, row in filtered_df.iterrows():
        session_id = row['orig_session_id']
        chat_context = row['merged_chat_context']
        msg_count = row['msg_count']
        tag = row['tag']
        
        print(f"[{index+1}/{len(filtered_df)}] 正在评估会话: {session_id} (初筛: {tag}, 消息数: {msg_count})")
        
        ai_result = call_ai_risk_assessment(session_id, chat_context)
        
        results.append({
            "会话ID": session_id,
            #"初筛标签": tag,
            "有效消息数": msg_count,
            "AI_风险等级": ai_result.get("risk_level", ""),
            "AI_风险类型": ai_result.get("risk_type", ""),
            "AI_判决理由": ai_result.get("reason", ""),
            "原始聊天记录": chat_context
        })
        
        time.sleep(0.5) 
        
    result_df = pd.DataFrame(results)
    output_filename = "AI_最终风控判决结果.csv"
    
    risk_order = ["高风险", "中风险", "低风险", "无风险", "判断失败"]
    if "AI_风险等级" in result_df.columns:
        result_df['AI_风险等级'] = pd.Categorical(result_df['AI_风险等级'], categories=risk_order, ordered=True)
        result_df = result_df.sort_values(by='AI_风险等级')
    
    result_df.to_csv(output_filename, index=False, encoding='utf-8-sig')
    print("="*50)
    print("🎉 AI 评估全部完成！")
    print(f"💾 最终带判决结果的文件已保存至: {os.path.abspath(output_filename)}")
    print("="*50)


if __name__ == "__main__":
    print("="*50)
    mode_str = "全流程自动运行" if RUN_MODE == 1 else "读取本地CSV运行"
    print(f"🚀 自动化执行启动 (当前配置: {mode_str})")
    print("="*50)
    
    if RUN_MODE == 1:
        df_cleaned = get_data()
        if df_cleaned is not None and not df_cleaned.empty:
            batch_process_risk(df_cleaned)
        else:
            print("⚠️ 流程终止：未能获取有效数据或清洗后无数据。")
            
    elif RUN_MODE == 2:
        batch_process_risk(LOCAL_CSV_PATH)
        
    else:
        print("❌ RUN_MODE 参数配置错误！请在顶部配置区修改为 1 或 2。")

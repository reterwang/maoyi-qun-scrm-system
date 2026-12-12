# 工作台到 Runtime 的原图多模态接口

默认启用 ai_runtime_multimodal_enabled=true。沿用 POST /api/chat 及现有鉴权，不修改 Runtime 源码，也不在工作台指定模型名称。

## 请求结构

```json
{
  "input_format": "multimodal_v1",
  "current_message": {
    "content": "请看这张图",
    "message_ids": ["text-id", "image-id"],
    "images": [{
      "message_id": "image-id",
      "mime_type": "image/png",
      "data_url": "data:image/png;base64,..."
    }]
  },
  "recent_messages": [{
    "message_id": "previous-image-id",
    "direction": "in",
    "message_type": "image",
    "content": "[图片]",
    "images": [{
      "message_id": "previous-image-id",
      "mime_type": "image/jpeg",
      "data_url": "data:image/jpeg;base64,..."
    }]
  }]
}
```

content仍是字符串。图片使用独立images数组；当前图片不在历史里重复附加图片字节。图片来自本会话的图片消息，不发送Windows文件路径、私有文件URL或需要Runtime访问工作台的链接。历史图片按从新到旧顺序占用剩余预算。

## Runtime需要做的调整

1. 请求schema保留顶层input_format以及current_message.images、recent_messages[].images，避免旧schema静默丢弃字段。
2. 将文字和images转换为实际模型接口支持的text/image_url等多模态content块；不能只把模型名称改掉。
3. 验证data URL的MIME、Base64字节大小与张数，不把图片Base64写入日志、trace或知识反馈。
4. 保留原账号鉴权、会话隔离、人工审核和最终动作协议。

旧Runtime未支持此结构时，不能声称模型已看到图片。工作台不会替Runtime判断或强制指定你选用的模型。

## 限制和失败行为

默认ai_runtime_image_max_count=5，ai_runtime_image_max_bytes=8388608，ai_runtime_images_total_max_bytes=20971520，按Base64编码前的实际字节计算；编码后体积约增加三分之一。支持PNG/JPEG/WebP/GIF。当前轮图片优先，缺失、格式不支持或超限时当前任务失败，不悄悄降级为纯文本。历史图片只读取已有本地文件；缺失或超预算时跳过附件。

## 工作台行为与回退

真实入站、合并消息和模拟会话共用处理管线。直传时只取图和保存图片，不自动调用独立视觉识别，不等待OCR，也不将旧图片识别摘要作为图片的替代输入。原来的群范围、AI开关和发送审核规则保留。旧OCR重试在直传模式禁用；多模态状态显示实际传输模式。

把ai_runtime_multimodal_enabled设为false可恢复旧OCR处理，需要原视觉服务配置。无数据库迁移。

## 验证范围

独立测试PNG通过模拟会话HTTP上传、队列、后台处理，到Runtime测试HTTP接收端；data_url解码后与原字节一致，文字和关联ID保留，OCR函数未调用。历史图片、会话隔离、字节限制已检查。没有调用真实模型，也没有验证实际模型供应方接口；需Runtime修改完成后联调。

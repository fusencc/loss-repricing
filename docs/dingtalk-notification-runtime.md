# 核对销售通知回执

在真实档案的 `notices.delivery_evidence` 中按本次通知的 `processQueryKey` 和收件人核对回执。历史联通测试保存在 `runtime/dingtalk-connection-check.json`。收到消息后，还要在对应的提价记录里核对商品和执行结果。

姓名绑定有歧义时，用本项目的 `runtime/dingtalk_users.json` 与 ERP 负责人核对，再检查目标归属。管理员告警的收件人另由 `LR_DING_ALERT_USERID` 指定，通知服务轮询到待发告警即可投递，不等北京时间 08:00。销售业务通知仍在北京时间 08:00 起投递。

[钉钉单聊发送接口](https://open.dingtalk.com/document/development/chatbots-send-one-on-one-chat-messages-in-batches) · [回执状态说明](https://open.dingtalk.com/document/development/chatbot-batch-query-the-read-status-of-messages)

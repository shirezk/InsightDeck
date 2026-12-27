-- LLM 调用费用估算（按配置的每百万 token 单价记录；未配置单价时为空）
ALTER TABLE llm_calls ADD COLUMN cost_estimate REAL;

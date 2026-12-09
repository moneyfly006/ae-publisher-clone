# 线上授权平台日志检查（2026-12-02 ~ 12-09）

> 数据：授权中心生产库 `license.db`，近 7 天上传 79 份日志，3 个客户/机器，均为 v1.0.29。

## 一、主要错误

| 问题 | 次数 | 定性 | 处理 |
|---|---|---|---|
| 营销图上传失败：`image.moneyfly.club`（两种协议都试过） | 93 WARN + 78 ERROR，客户 A/B | 外部图床瞬断 | 增加店小秘相册兜底上传；成功则不再报错 |
| `产品状态 未知，审核中/状态未知不编辑` | 140 ERROR，客户 B | **代码**：列表 `productStatusType` 为空时未按 `dxmOfflineState` 映射 | 修复状态映射 + raw 兜底推导 |
| `发布被拒，仅保存到待发布（必填属性不能为空）` | 72，客户 A | 属性值均校验有效；后续状态变为 auditing，疑似平台重试/临时拒绝 | 修复 invisible 必填属性被跳过；建议失败后重试一次 |
| `AI 标题 HTTP 524` | 22，客户 A | 文本网关超时，未纳入重试状态码 | 文本 API 重试增加 520/521/522/524 |
| Chrome Cookie Permission denied | 20，客户 B | Windows 权限/Chrome 占用 | 已有不可读提示；建议以管理员运行或关闭 Chrome 后重试 |
| 变种映射 7 个问题 | 1，客户 B | 列表缺属性字段（已降级为普通提示） | 不影响保存，继续观察 |
| 相册清理接口不可用 | 39 | 店小秘接口未开放（正常提示） | 无 |

## 二、代码修复

1. **状态映射**（`integrations/dianxiaomi.py`）：`productStatusType` 为空时，按
   `dxmState` + `dxmOfflineState` 映射 draft / waitPublish / publishFail / offline；
   `publisher` 对 raw 产品做同样的兜底推导，避免整批跳过。
2. **隐藏必填属性**（`services/smt_attributes.py`）：`visible=0` 但 `required=1` 的属性
   不再跳过（补全、缺失检测、统计三处），避免平台报「必填属性不能为空」。
3. **营销图兜底**（`services/publisher.py`）：自有图床失败时改用店小秘相册上传；
   相册成功则不再记录上传失败。
4. **文本 AI 重试**（`api.py`）：`RETRY_STATUS` 增加 520/521/522/524，覆盖网关超时。

## 三、验证

- 新增 `tests/test_week_log_fixes.py`：
  - 隐藏必填属性会补进 payload / 缺失检测能报出；
  - offline + waitPublish / publishFail 状态映射；
  - 图床失败时回退店小秘相册。
- 全量离线测试：**1527 项 OK**。
- 本地构建：版本 **1.0.30**，自检退出码 0。

## 四、待观察

- 「发布被拒（必填属性不能为空）」：用客户 cookies 只读核对，4 个必填属性值均有效、
  payload 已包含；这些商品后来状态变为 `auditing`，可能是平台临时拒绝/重试成功。
  建议失败后重试一次，并观察 v1.0.30 是否复现。
- Chrome Cookie 权限问题属于 Windows 运行环境，软件只能提示；需要客户以管理员运行/
  关闭 Chrome 后重试。

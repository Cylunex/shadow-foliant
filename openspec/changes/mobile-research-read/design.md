# 研究页的读取边界

投资设置和身份校验与移动持仓一致。移动中间件在响应写入来源标记并禁止缓存，客户端将其与当前授权的账本来源核对。Web 的会话权限和移动访问令牌各自独立。

| 新增 GET 路径（相对 `/api/mobile/v1/`） | 范围 | 读取内容 |
| --- | --- | --- |
| `decision-loop` | 当前研究看板 | 模拟组合、最早待处理日、缺失依据、汇总订单和实验进度 |
| `selection-review` | `days` 为 30、90、180，`horizon` 为 1、3、5、10、20 | 与 Web 共用已发布的同批比较，以北京时间定日 |
| `weekly-contribution` | `week_of` 可省略或选本周及过去的日期 | 同池对照、价格标签、模拟含费结果及选定的提名证据 |

模拟组合在 Web 精简结果上继续裁剪，周度对照按字段选取。完整研究台含有移动展示用不到的原文和标识，直接转发会扩大数据范围。客户端不从总收益反推缺失的配对收益，也不发起数据刷新任务。

统一登录的反向代理需要在原有只读匹配中加入以下三条精确的路径，保留查询参数、既有 Host、Authorization 和 X-Foliant-Source 转发规则。只允许 GET，其他方法继续拒绝。独立投资登录直接使用移动路径。

```text
/api/life/foliant/v1/decision-loop       -> /api/mobile/v1/decision-loop
/api/life/foliant/v1/selection-review    -> /api/mobile/v1/selection-review
/api/life/foliant/v1/weekly-contribution -> /api/mobile/v1/weekly-contribution
```

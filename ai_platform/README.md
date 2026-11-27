# 企业 AI 接口平台

Flask 管理页，前面接开源网关 [New API](https://github.com/QuantumNous/new-api)（仓库原名 calciumion/new-api）。页面是中文的，数据仍放在 New API 里，这里没有另建数据库。

管理页：http://127.0.0.1:5000  
网关：http://localhost:3000

## 启动

先让 New API 在 3000 端口运行，然后：

```powershell
cd ai_platform
pip install -r requirements.txt
python app.py
```

`python app.py` 仍监听 `0.0.0.0:5000`。本机用 http://127.0.0.1:5000 打开。

业务系统继续把 OpenAI 兼容地址指到网关，不经过这个 Flask 进程：

- Base URL：`http://localhost:3000/v1`
- API Key：在「密钥管理」里创建的 `sk-` 密钥

聊天测试页会把请求转到 `http://localhost:3000/v1/chat/completions`。它不要求登录，但会检查密钥格式、消息长度，以及每个 IP 每分钟 30 次。

## 页面

| 页面 | 谁能用 | 实际调用的 New API |
| --- | --- | --- |
| 测试调用 | 不要求登录 | `POST /v1/chat/completions` |
| 密钥管理 | 已登录用户，只能看到自己的令牌 | `GET/POST /api/token/`、`PUT /api/token/?status_only=true`、`DELETE /api/token/:id`、`POST /api/token/:id/key` |
| 调用记录 | 普通用户看自己的；管理员看全站 | `GET /api/log/self` 或 `GET /api/log/` |
| 用量统计 | 同上，可按今天、近 7 天、近 30 天或自定义范围 | `GET /api/data/self` 或 `GET /api/data/`，加上 `GET /api/log/self/stat` 或 `GET /api/log/stat` |
| 渠道管理 | 管理员、超级管理员 | `GET/POST /api/channel/` |
| 限流设置 | 只有超级管理员能读写 | `GET/PUT /api/option/` |

按钮隐藏只是提示。对应接口在 Flask 里也会检查角色，不够权限时返回 403，正文写明需要的角色和当前角色。

## 角色

数字和比较方式都来自 New API，没有另编一套：

- `common/constants.go`：访客 0，普通用户 1，管理员 10，超级管理员 100
- `middleware/auth.go`：`UserAuth` 要求 role >= 1，`AdminAuth` 要求 role >= 10，`RootAuth` 要求 role >= 100

登录读 `POST /api/user/login` 返回的 `data.user.role`。响应里没有 role 时，再读 `GET /api/user/self`。两处都没有 role 就拒绝登录，不会猜一个角色。

普通用户可以创建、查看、启用、禁用和删除自己的密钥，也可以看自己的调用记录和用量。不能管理渠道，不能改全局限流，不能看全站日志和全站统计。New API 的令牌接口本身就只返回当前用户的令牌，所以管理员在这个页面里同样只管理自己的密钥。

当前 New API 的访问令牌大约 15 分钟过期，刷新凭证在 `new_api_refresh` Cookie 里。Flask 把这对凭证放在进程内存中，浏览器里的会话只留一个随机编号。重启 `python app.py` 之后需要重新登录。

## 密钥

创建、启用、禁用、删除之后，页面都会重新请求 `GET /api/token/`，用返回结果刷新表格。

- 启用、禁用：`PUT /api/token/?status_only=true`，正文是 `{"id": ..., "status": 1 或 2}`。1 是启用，2 是禁用。3 和 4 是 New API 自己标的过期和耗尽，这个页面不能直接写成这两种状态。
- 删除：`DELETE /api/token/:id`
- 查看明文：`POST /api/token/:id/key`。列表里的 key 是掩码。创建接口不返回明文，创建成功后要点「查看」。当前版本的 `GetFullKey()` 返回的是库存字符串，不含 `sk-`。网关鉴权会先去掉一个 `sk-` 前缀，所以页面会在缺前缀时补上，调用时用补过前缀的那一条。

如果令牌已经过期或额度用尽，New API 会拒绝重新启用。页面会显示它的错误，并再次刷新列表。

## 用量统计

时间范围由页面换成 Unix 秒传给后端。最长 30 天，因为 `GET /api/data/self` 不允许更长。

| 页面上的数 | 来源 |
| --- | --- |
| 调用次数 | 消费日志条数（type=2）加错误日志条数（type=5）。条数用日志接口的 `total`，只请求 1 条用来拿总数。 |
| 成功率 | 消费条数 /（消费条数 + 错误条数）。没有日志时留空，不显示成 0% 或 100%。 |
| Token 用量 | `GET /api/data/` 或 `/api/data/self` 里 `token_used` 的合计，并按模型分列。 |
| 额度消耗 | 优先用 `/api/log/stat` 或 `/api/log/self/stat` 的 `quota`。这个数是所选时间范围内消费日志的额度合计。 |
| 近 60 秒 RPM / TPM | 同一个 stat 接口的 `rpm`、`tpm`。它们只覆盖最近 60 秒，不是所选范围的合计。 |

用量汇总是 New API 按导出周期写入的，默认大约每 5 分钟一次，所以最后几分钟可能还没出现在 Token 合计里。额度若能从日志汇总读到，就不用用量汇总代替。某一项接口失败时，该项显示「没有读到」，并在说明里写失败原因。

`/api/status` 若返回 `quota_per_unit`，额度旁边会按它折算金额。读不到就不折算，也不套用默认汇率。

## 告警

告警条在登录后的页面顶部，打开页面时读取，之后每分钟刷新一次。有告警时横幅保持展开。阈值说明收在「警告规则」里，默认折叠，点一下展开或收起。阈值如下：

1. 密钥或账户余额：不是无限额度时，剩余额度不超过（剩余 + 已用）的 20%，或剩余额度低于 50000 个额度单位，或令牌状态为已耗尽（4）。New API 默认 `QuotaPerUnit = 500000` 约合 1 美元，因此 50000 约合 0.1 美元。账户余额用 `GET /api/user/self` 的 `quota` 和 `used_quota`，规则相同。
2. 失败率：最近 60 分钟内，消费日志和错误日志合计至少 10 条，并且错误占比达到 20%。样本不足 10 条时不告警。
3. 限流：最近 60 分钟内，下面任一来源达到 5 次就告警，三类次数分开算，不相加。
   - 本平台聊天接口自己的每分钟 30 次限制被拒绝
   - 聊天接口转发到 New API 时收到 HTTP 429，或响应正文含有限流原文
   - 错误日志正文含有「请求数限制」或 “request limit”。这是 `i18n` 里 `rate_limit.reached` / `rate_limit.total_reached` 的原文。最多核对最近 200 条错误日志

New API 的模型限流在 `middleware/model-rate-limit.go` 里直接返回 429，不一定写入 type=5 错误日志。所以没有经过这个 Flask 聊天接口、也没有写入错误日志的限流，页面不会编造次数。

## 限流设置

以前的表单把 `{group, rpm, tph}` 用 POST 发给 `/api/option/`，这不是 New API 的接口。现在改为超级管理员读取和更新这些系统选项：

- `ModelRequestRateLimitEnabled`
- `ModelRequestRateLimitDurationMinutes`
- `ModelRequestRateLimitCount`：窗口内总请求上限，0 表示不限制总次数
- `ModelRequestRateLimitSuccessCount`：窗口内成功请求上限，0 表示不限制成功次数
- `ModelRequestRateLimitGroup`：`{"分组名": [总请求上限, 成功请求上限]}`

分组里的成功请求上限至少为 1，这是 New API `CheckModelRequestRateLimitGroup` 的要求。保存某一个分组时会先读出现有 JSON，只改这一组，避免清掉其他分组。New API 没有 TPH 这一项，页面不再提交它。

管理员（role=10）可以看到这个页面，但保存和读取都会被 Flask 拒绝，因为 `/api/option/` 在 New API 上是 `RootAuth`。

## 怎样试

1. 用超级管理员登录。页头应显示「超级管理员」，顶部出现告警条和阈值说明。
2. 打开「密钥管理」，创建一个密钥。表格应立刻出现新行。点「查看」拿到 `sk-` 明文，再点「禁用」。状态应变为禁用。点「启用」恢复。点「删除」后这一行消失。
3. 打开「用量统计」，分别点今天、近 7 天、近 30 天。有调用时能看到次数、成功率、Token 和额度；没有调用时次数是 0，成功率显示「没有样本」。
4. 打开「限流设置」，确认能读出当前选项。改一个分组并保存，再点「重新读取」，其他分组还应在。
5. 退出，用普通用户登录。渠道管理和限流设置不再出现。直接请求 `GET /api/channels`、`GET /api/logs?scope=all`、`GET /api/rate-limit` 应得到 403，正文说明当前角色。密钥页只能看到这个用户自己的令牌。
6. 用刚才的密钥在「测试调用」里发一句「你好」。一分钟内连续超过 30 次，或把 New API 的限流调得很低后再调用，顶部应出现限流告警。

本地检查（不需要真的 New API）：

```powershell
cd ai_platform
python -m unittest test_app.py
```

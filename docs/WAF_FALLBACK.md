# WAF 与浏览器兜底：可用性评估和安全接入契约

## 已实现与未承诺的范围

默认仍为轻量 HTTP → Python acw → 隔离 Node 求解。没有安装 Chromium、Playwright、cloakbrowser、camoufox，没有启动浏览器进程，也没有自动破解滑块、Turnstile、reCAPTCHA 或 hCaptcha。

本次提供的是**默认禁用的异步浏览器准备接口**：[浏览器契约](../checkin_app/providers/browser_fallback.py)与[传输入口](../checkin_app/providers/transport.py)。由可信应用代码显式传入 `browser_fallback` 才可使用；环境变量或任意站点返回的脚本不能自行开启它。离线测试证明契约校验和失败关闭，不代表真实上游强 WAF 已可通过。

## 触发与停止条件

1. 仅 `ensure_waf()` 的公开 HTTPS 根页面 GET 准备请求可触发兜底。通用 `/api/user/self` 读取、登录、退出、签到与 OAuth 请求均不隐式启动浏览器。
2. 先执行现有轻量求解；其失败后才调用一次注入适配器。传入的请求仅含当前受信 Origin、根 URL、挑战 Cookie 名称白名单、期限和独立站点代理。没有账号 Cookie、密码、Bearer、API user、数据库、主密钥或来源页面正文。
3. 已提交过任何写操作（包括具有副作用的 GET logout/OAuth）、观察到人机验证码，或同一客户端已尝试过浏览器兜底，均关闭该入口。故障不能导致写请求重放，也不能成为无限浏览器重试。
4. 适配器返回结果必须完全通过类型、Origin、Cookie 名称、同主机 domain、path、TLS secure、host_only、到期时间和大小校验，任一不合格即整批拒绝。账号认证 Cookie 即使误列为站点 WAF Cookie 也不得导入。
5. 验证候选只发送一次当前 Origin 的公开 GET，临时移除账号 Session、Bearer 与 API user。不跟随重定向，不导入响应里的匿名账号 Session。适配器求解与只读验证分别受限时保护；只有成功的非挑战响应才可确认候选，失败恢复原认证上下文并停止。准备期间拒绝同客户端并行账户请求，避免写操作与临时 Cookie 上下文发生竞争。
6. 异常只给出稳定脱敏诊断，适配器异常文本不进入运行消息或 Trace。默认失败仍进入人工处理/暂停边界，不把失败视作“已完成签到”。

示意接入（仅示意，`IsolatedBrowserAdapter` 需要自行实现和验收）：

```python
outcome = await run_checkin(site, credentials,
                            browser_fallback=IsolatedBrowserAdapter(),
                            browser_timeout=20)
```

## 真正启用适配器前的必要条件

Python Protocol 不是安全沙箱。传入适配器是受信程序代码；必须在以下控制真实落地后再启用，不能只靠页面级 `route()` 或函数签名宣称实现了最小权限：

- 独立非 root 浏览器工作进程/容器与一次性临时 profile，不挂载应用数据库、密钥、账号文件或宿主 home；空/受限环境，不读取全局代理变量；不复用持久化登录 profile。
- 保留 Chromium 自身沙箱，不使用 `--no-sandbox`；严格 TLS 校验，不使用 `ignore_https_errors`。
- 网络层受控出口。只允许本次 Origin 的必要公开 GET，拒绝 POST、登录、OAuth、第三方子资源、外部重定向、下载、WebSocket、文件 URL 与内网探测。浏览器发起的请求必须由进程隔离/出口代理共同约束，不能因 JS 动态请求绕过域白名单。
- 指定当前账号/站点的同一个代理出口（代理认证 URL 本身仍属敏感信息），不得影响 Telegram、飞书或其他站点。挑战结果不跨 `(host, proxy)`；不把浏览器 profile、账号 Cookie 或截图缓存为可复用认证材料。
- 墙钟期限、CPU/内存/进程/文件配额、主动终止进程与 profile 清理。处理取消时必须清理其子进程，不能让已超时任务继续访问网络。
- 明确 CAPTCHA、人机同意和登录页面只能人工处理。自动浏览器只能用于普通浏览器指纹/公开挑战的兼容性准备，不应接入打码平台、注入账户密码或 OAuth 第三方凭据。
- 使用自有站点/账号按服务条款验收，检查 IP 与浏览器指纹绑定。浏览器得到的 Cookie 未必适用于 `curl_cffi`，只读验证失败应关闭兜底，不能以“看起来有 Cookie”作为可用证明。

## Cookie 保留与缓存

`clear_cookies(keep_waf=True)` 现在既保留明确站点配置的挑战 Cookie，也识别 acw、cdn_sec、Cloudflare clearance/bm 和常见 JSL clearance/uid；硬拒绝 Session、认证 Token、CSRF 等账号上下文。保留的是原始 scoped Cookie，不放宽 domain/path/secure/host_only。

当前进程缓存仅保存根路径、无显式到期时间的挑战 Cookie 值，因为扁平缓存无法表达 `/api` 限定与原始到期时间。路径受限或即将到期的 Cookie 只保留在当前客户端，不把它们重新解释成无限期根 Cookie。缓存中的非挑战认证字段在读取时再次过滤；缓存不会携带账号登录凭据。

## AgentRouter 核验补充

[离线协议夹具](../tests/test_agentrouter_edges.py)保留已记录的上游签到文案 `每日签到成功，增加额度 ＄25.000000 额度`（可缺少 `quota` 字段），并将 `checked_in` 登录标志与 GET 余额/当日流水证据分开。原始上游参考资料仅为本地研究材料，不随发布包分发；这些样本不是当前生产账户实测保证。

[AgentRouter 协议](../checkin_app/providers/agentrouter.py)据此：

- 有旧 Session 时先读实时余额，仅作为总池变化、消耗和可用余额净变化的参考；过期/读取暂不可用可以重登，身份不匹配立即停止，绝不拿别的账号余额当基线。
- 优先核验站点本地今日 `type=4` 流水。金额缺失不等于零；精确每日签到发奖内容可提供明确金额。AgentRouter 的日奖记录可能使用 `quota=0` 占位而文案写明奖励，此时读取文案金额；非法/负值/非有限 quota 不触发回退，合法正 quota 保持优先。
- 若 `type=4` 未确认，再做**单次、第一页最多 100 条的只读全类型流水回查**，仅匹配上述完整每日签到发奖语义。普通充值、邀请、昨日记录、其他用户记录不能作证。没有匹配仍待核验，不猜测固定每日 $25，不改为自动反复登录。
- `checked_in` 只作为原始登录侧证据，不独立判“今日已签到（零奖励）”。签到流水确认优先于余额接口故障/显示零，已确认业务不因展示问题被丢弃；余额未知仍明确未知，不把额度增长当签到奖励。
- 窗口外记录或新的日志文案/接口结构仍可能无法确认。需要人工核验并补充受限协议适配，而不是扩大到任意“奖励”字符串或无日期记录。

## 离线回归证据

[AgentRouter 边缘测试](../tests/test_agentrouter_edges.py)涵盖旧会话余额、身份错配、未知奖励、变更流水类型、非签到记录、跨日与写请求不重放。

[浏览器契约测试](../tests/test_browser_fallback.py)涵盖默认关闭、人工验证码静默停止、写操作后禁用、无账号凭据注入、候选原子拒绝、超时清理、重定向不跟随、Cookie 范围与缓存隔离。原 Node 进程禁网/资源限制测试仍应继续运行。

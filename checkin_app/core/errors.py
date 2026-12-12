"""Typed business rejections with a fixed, credential-free UI vocabulary.

The legacy diagnostic stays a ValueError for callers/tests. Only the whitelist
below is displayed; exception text and user-supplied values are never echoed.
"""
from __future__ import annotations

PUBLIC_MESSAGES = {
    "account_busy": "账号正在运行，请等待完成后再修改凭据或删除。",
    "account_batch_active": "账号已在受理中的任务内，请等待批次完成后再修改或删除。",
    "site_batch_active": "站点仍有受理中的任务，暂不能修改目的地、协议或代理。",
    "execution_recovery_required": "上次执行中断且结果未明，请先核验运行历史并恢复租约。",
    "revision_conflict": "配置已被其他操作更新，请刷新页面后重新编辑。",
    "incomplete_configuration": "启用渠道前请填写完整凭据和唯一通知目标；也可先停用保存。",
    "notification_incomplete": "启用渠道前请填写完整凭据和唯一通知目标；也可先停用保存。",
    "invalid_proxy": "代理地址无效，请使用合法的 HTTP(S) 或 SOCKS5 地址。",
    "invalid_cron": "定时计划无效，请填写合法的五段式 Cron 表达式。",
    "invalid_cookie_scope": "Cookie 作用域不属于所选站点，请重新导出本站 Cookie。",
    "credentials_encryption_failed": "凭据加密失败，请检查主密钥与存储权限后再保存。",
    "invalid_site_url": "站点地址无效，只允许不带凭据、路径或查询参数的 HTTPS 域名。",
    "invalid_site_configuration": "站点配置无效，请检查时区、协议与配额换算值。",
    "credentials_unreadable": "原凭据密文无法读取，请检查原主密钥和备份，不要重新生成密钥。",
    "credentials_required": "变更认证方式或站点时必须同时提供该身份的新凭据。",
    "batch_capacity": "正在运行的批次已达上限，请等待现有任务完成。",
    "operation_scope_conflict": "该操作编号已用于其他请求，请刷新后重新操作。",
    "invalid_operation_id": "操作编号无效，请刷新页面后重新提交。",
    "invalid_account_labels": "分组不超过 32 个字符；最多 8 个标签，每个不超过 24 个字符，请用逗号分隔。",
    "invalid_label_action": "请选择整理方式并填写对应的分组或标签。移出分组、清空标签无需填写内容。",
    "site_health_disabled": "已停用的站点不会发起检测。",
    "site_health_changed": "检测期间站点配置已变化，未保存旧结果，请刷新后重试。",
    "invalid_selection": "请选择 1 至 100 个不同的账号，不能提交空选择。",
    "selection_changed": "所选账号或站点已变化，本次未执行。请刷新列表并重新选择。",
    "builtin_site_protected": "内置站点不能删除或替换；请使用运行设置调整代理或启停。",
    "site_has_accounts": "站点仍有关联账号，请先迁移或删除账号再删除站点。",
    "site_has_history": "站点仍有历史运行证据，不能删除；请停用以保留奖励和时区归属。",
    "invalid_history_query": "历史查询参数无效，请选择合法状态和分页范围。",
    "invalid_report": "请检查月份、站点和筛选条件。导出日期须按先后顺序填写，含首尾最多 366 天。",
    "report_export_limit": "导出超过 10,000 个账号日，请缩短日期范围或选择单个站点后重试。",
    "report_overflow": "奖励合计超过可显示范围，请缩小查询范围或检查历史奖励数据。",
    "invalid_daily_digest": "请选择有效的日报模式和发送时间（北京时间，24 小时制）。",
}


class SafeUserError(ValueError):
    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)

    @property
    def public_message(self) -> str:
        return PUBLIC_MESSAGES.get(self.code, "配置无效，请检查字段并稍后重试。")

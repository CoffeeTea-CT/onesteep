"""从CLI错误中提取有限故障类型；通知不携带原始日志或凭据。"""
from .util import RunnerError


class ExecutionFailure(RunnerError):
    def __init__(self,category,message,hint):
        super().__init__(message)
        self.category=category
        self.hint=hint


def classify_cli_failure(stderr):
    text=stderr.lower()
    if any(s in text for s in ('operation not permitted','os error 1)','permissionerror')):
        return ExecutionFailure('local_permission','Codex CLI报告本机执行权限不足',
            '在执行Mac按正常工具审批核准该任务的运行环境；先核查本轮结果，再继续。飞书回复不能代替系统授权。')
    if any(s in text for s in ('401 unauthorized','not logged in','authentication token expired','invalid authentication token')):
        return ExecutionFailure('authentication','Codex CLI登录或凭据不可用',
            '在执行Mac恢复既有Codex账号登录后再继续，不从另一台复制凭据。')
    if any(s in text for s in ('model_not_found','unsupported model','model is not available')):
        return ExecutionFailure('model_unavailable','本机账号无法使用任务指定模型',
            '核对该Mac的模型访问能力；保持原模型，不自动切换更贵模型。')
    if any(s in text for s in ('quota exceeded','usage limit','insufficient_quota')):
        return ExecutionFailure('quota','模型额度或用量限制阻止执行',
            '核对既有账号额度，待恢复后继续；不自动换账号或模型。')
    if any(s in text for s in ('error sending request','connection refused','failed to connect')):
        return ExecutionFailure('connection','Codex CLI连接服务失败',
            '在执行Mac检查网络和既有代理连接，再核查本轮记录后继续。')
    return ExecutionFailure('executor','Codex执行未成功，尚需核查本轮日志',
        '在执行Mac核对本轮日志与已有成果，再选择恢复操作；不盲目重复业务动作。')

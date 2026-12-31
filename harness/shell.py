"""Policy and one-use approval for fixed Linux Docker commands."""
from __future__ import annotations
import json
import math
import shlex
from .arithmetic import ArithmeticTools
from .command_policy import classify, verification_command
from .contracts import ToolResult
from .files import FileTools, digest, FileError
from .sandbox import SandboxError, IMAGE
from .workspace import ordinary, relative_name


class ShellTools:
    # run_command 经策略检查和必要的一次性审批后交给容器执行。
    def __init__(self, workspace, config, approve, emit, cancel, core=None, *, sandbox):
        self.workspace, self.config = str(workspace), config
        self.approve, self.emit, self.cancel = approve, emit, cancel
        self.core = core if core is not None else ArithmeticTools()
        self.sandbox = sandbox

    def schemas(self):
        return self.core.schemas() + [FileTools.schema(
            'run_command', 'Run Linux commands in /workspace inside the fixed offline Docker sandbox. '
            'Verified static read-only commands may run automatically. Scripts, writes and complex shell '
            'syntax need one-use user approval; forbidden requests are denied. No host shell is available.',
            {'command': {'type': 'string', 'minLength': 1, 'maxLength': 8000},
             'timeout_seconds': {'type': 'number', 'exclusiveMinimum': 0,
                                 'maximum': self.config.shell_timeout_seconds}},
            ['command', 'timeout_seconds'])]

    def script_versions(self, command):
        # 记录能静态识别的相对脚本路径及其版本，供审批后复核。动态展开的路径不在此范围内。
        versions = {}
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        for word in lexer:
            if not word.endswith(('.py', '.sh')) or any(c in word for c in '$*?[]{};|&\n'):
                continue
            try:
                relative_name(word)
            except FileError:
                # 跳过不符合工作副本相对路径规则的参数。
                continue
            try:
                path = ordinary(self.sandbox.workspace, word)
            except FileError as error:
                if str(error) != 'input_file_missing':
                    raise
                if not any(c.isspace() for c in word):
                    versions[word] = None
                continue
            if not path.is_file() or path.stat().st_size > 1024 * 1024:
                raise ValueError('script must be a bounded regular file')
            versions[word] = digest(path.read_bytes())
        return versions

    async def execute(self, call, *, verification=False):
        if call.name != 'run_command':
            return await self.core.execute(call)
        try:
            args = json.loads(call.arguments)
            if not isinstance(args, dict) or set(args) != {'command', 'timeout_seconds'}:
                raise ValueError
            command, timeout = args['command'], args['timeout_seconds']
            if (not isinstance(command, str) or not command.strip() or len(command) > 8000 or '\0' in command
                    or type(timeout) not in (int, float) or not math.isfinite(timeout)
                    or not 0 < timeout <= self.config.shell_timeout_seconds):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            return ToolResult(False, error='invalid_shell_arguments')
        try:
            policy = classify(command, self.sandbox.workspace)
        except Exception:
            policy = {'decision': 'deny', 'reason': 'policy_error', 'rule_version': '1'}
        self.emit('command_policy', call_id=call.id, command=command, **policy)
        if policy['decision'] == 'deny':
            return ToolResult(False, error='command_policy_denied', data=policy)
        # 只有执行器发起的验收才可挂载冻结脚本。模型提供的命令文本和 ID 均不能授权。
        script = None
        argv = policy.get('argv', ['/bin/sh', '-c', command])
        try:
            if verification:
                script, argv = verification_command(command)
            image = await self.sandbox.preflight()
            if script:
                self.sandbox.verifier_path(script)
                versions = {script: self.sandbox.verifiers[script]['sha256']}
            elif verification or policy['decision'] == 'allow':
                versions = {}
            else:
                versions = self.script_versions(command)
        except (ValueError, OSError, FileError):
            return ToolResult(False, error='script_version_unavailable')
        except SandboxError as error:
            return ToolResult(False, error=str(error))
        spec = {'call_id': call.id, 'command': command, 'shell': '/bin/sh', 'image': IMAGE, 'image_id': image,
                'argv': argv, 'verification_script': script,
                'workspace': self.workspace, 'container_workspace': '/workspace', 'timeout_seconds': timeout,
                'policy': policy, 'script_versions': versions,
                'limits': {'cpus': 1, 'memory_mib': 512, 'pids': 64, 'tmp_mib': 64,
                           'network': 'none', 'root_read_only': True, 'user': '10001:10001',
                           'capabilities': [], 'no_new_privileges': True, 'workspace_disk_quota': None,
                           'output_bytes': self.config.max_output_chars // 2},
                'rules_readonly': '/workspace/AGENTS.md' if self.sandbox.rules else None}
        if policy['decision'] == 'require_approval':
            # 普通命令在审批后复核脚本版本。验收脚本由沙箱在挂载和启动前单独校验。
            decision = await self.approve(spec)
            if decision != 'approve':
                return ToolResult(False, error='approval_' + decision)
            try:
                if not verification and self.script_versions(command) != versions:
                    return ToolResult(False, error='approval_script_changed')
            except (ValueError, OSError, FileError):
                return ToolResult(False, error='approval_script_changed')
        else:
            # 镜像检查期间路径可能失效或变成链接，自动放行前再次核对策略。
            if classify(command, self.sandbox.workspace) != policy:
                return ToolResult(False, error='command_policy_changed')
            self.emit('command_auto_allowed', call_id=call.id, spec=spec)
        if self.cancel.is_set():
            return ToolResult(False, error='approval_cancelled')
        try:
            data = await self.sandbox.execute(spec, self.config.max_output_chars // 2)
        except SandboxError as error:
            if str(error).startswith('verification_script_'):
                return ToolResult(False, error=str(error))
            return ToolResult(False, error='docker_execution_uncertain', data={'cause': str(error)})
        except OSError:
            return ToolResult(False, error='docker_start_or_control_error')
        error = ('shell_timeout' if data['timed_out'] else
                 'shell_oom_killed' if data.get('oom_killed') else
                 'shell_command_failed' if data['exit_code'] != 0 else None)
        result = ToolResult(error is None, data=data, error=error, truncated=data['truncated'])
        while data['output'] and len(json.dumps(result.wire(), ensure_ascii=False)) > self.config.max_output_chars:
            # 按序列化后的整条反馈计算字符数，仅缩短输出正文并保留截断标记。
            data['output'] = data['output'][:len(data['output']) // 2]
            data['truncated'] = True
            result = ToolResult(result.ok, data=data, error=result.error, truncated=True)
        return result
